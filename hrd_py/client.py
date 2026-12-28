from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime
from functools import partial
from typing import Any, TypeVar

from .api import HRDApi
from .exceptions import HRDCommunicationError, HRDError, HRDIncompleteListError, HRDUncertainResultError
from .models import Balance, Domain, DomainDetails, HistoryEntry, Owner

T = TypeVar("T", int, str)
R = TypeVar("R")

# After this many domains in a row fail because of the connection, stop asking for the others.
MAX_CONSECUTIVE_FAILURES = 3

# Special results of HRDClient.renew_all_expiring() (real action IDs are never negative).
RENEWAL_FAILED = -1
RENEWAL_UNCERTAIN = -2
RENEWAL_UNCHECKED = -3


class HRDClient:
    def __init__(self, api_login: str, api_pass: str, api_hash: str, **kwargs):
        self.api = HRDApi(api_login, api_pass, api_hash, **kwargs)
        self._session_lost = False

    def login(self) -> str:
        token = self.api.login()
        self._session_lost = False
        return token

    def _read(self, request: Callable[[], R]) -> R:
        """Run a read-only request; if the connection breaks, log in and try once more.
        Never use it for requests that change anything: they must not be repeated."""
        try:
            return self._read_once(request)
        except HRDCommunicationError:
            return self._read_once(request)

    def _read_once(self, request: Callable[[], R]) -> R:
        if self._session_lost:
            try:
                self.login()
            except HRDCommunicationError:
                raise
            except HRDError as e:
                # Not an answer to the request itself, so don't let it look like one.
                raise HRDCommunicationError(f"Could not log in again: {e}") from e
        try:
            return request()
        except HRDCommunicationError:
            self._session_lost = True
            raise

    @staticmethod
    def _paginate(fetch: Callable[[T | None], list[T]]) -> Iterator[T]:
        """Yield every item once. The page size is unspecified, so a short page doesn't mean
        the end; a page that brings nothing new does (it's empty, or the pages repeat)."""
        seen: set[T] = set()
        cursor: T | None = None
        while True:
            batch = fetch(cursor)
            new = [item for item in dict.fromkeys(batch) if item not in seen]
            if not new:
                return
            seen.update(new)
            yield from new
            cursor = batch[-1]

    def get_balance(self) -> Balance:
        data = self.api.partner_get_balance()
        return Balance(balance=data["balance"], restricted_balance=data["restricted_balance"])

    def list_domains(self) -> list[Domain]:
        """List every domain with its details.

        A domain whose details can't be read has status "unknown". If the list itself breaks
        off, HRDIncompleteListError carries the domains found until then."""
        names: list[str] = []
        list_error: HRDError | None = None
        try:
            for name in self._paginate(lambda cursor: self._read(lambda: self.api.domain_list(last_name=cursor))):
                names.append(name)
        except HRDError as e:
            if not names:
                raise
            list_error = e

        domains = []
        failures = 0
        for name in names:
            domain = Domain(name=name, status="unknown")
            if failures < MAX_CONSECUTIVE_FAILURES:
                try:
                    domain = self._parse_domain_info(name, self._read(partial(self.api.domain_info, name)))
                    failures = 0
                except HRDCommunicationError:
                    failures += 1
                except HRDError:
                    failures = 0
            domains.append(domain)

        if list_error:
            raise HRDIncompleteListError(f"Domain list is incomplete: {list_error}", domains) from list_error
        return domains

    def _parse_domain_info(self, name: str, info: dict[str, Any]) -> Domain:
        expiry_date = None
        if info.get("exDate"):
            expiry_date = self._parse_date(info["exDate"])

        create_date = None
        if info.get("crDate"):
            create_date = self._parse_date(info["crDate"])

        owner_id = int(info["user"]) if info.get("user") else None

        return Domain(
            name=name,
            status=info.get("status", "unknown"),
            expiry_date=expiry_date,
            create_date=create_date,
            owner_id=owner_id,
        )

    def _parse_date(self, date_str: str) -> datetime | None:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                # HRD API returns dates with no timezone information (see
                # docs_api/PROTOCOL.md), so a naive datetime is intentional here,
                # matching the naive `Domain`/`HistoryEntry` model fields.
                return datetime.strptime(date_str, fmt)  # noqa: DTZ007
            except ValueError:
                continue
        return None

    def renew_domain(self, domain_name: str, period: int = 1) -> int:
        info = self._read(partial(self.api.domain_info, domain_name))
        if not info.get("exDate"):
            raise HRDError(f"Cannot renew domain {domain_name}: expiry date unknown")

        expiry_date = self._parse_date(info["exDate"])
        if not expiry_date:
            raise HRDError(f"Cannot renew domain {domain_name}: unparseable expiry date '{info['exDate']}'")

        # API requires currentExpirationDate as a plain YYYY-MM-DD date (no time component)
        try:
            return self.api.domain_renew(domain_name, expiry_date.strftime("%Y-%m-%d"), period)
        except HRDCommunicationError:
            self._session_lost = True  # never repeat the renewal, only log in before the next request
            raise

    def get_history(self, limit: int = 20) -> list[HistoryEntry]:
        action_ids = list(self._paginate(lambda cursor: self.api.action_list(last_id=cursor)))

        # Actions are listed oldest-first; only fetch details for the most recent `limit`
        # entries, since action_info is one request per id.
        recent_ids = action_ids[-limit:] if limit else action_ids
        recent_ids.reverse()

        entries = []
        for action_id in recent_ids:
            try:
                info = self.api.action_info(action_id)
                entries.append(self._parse_history_entry(action_id, info))
            except HRDCommunicationError:
                raise
            except HRDError:
                continue

        return entries

    def _parse_history_entry(self, action_id: int, info: dict[str, Any]) -> HistoryEntry:
        date = None
        if info.get("added"):
            date = self._parse_date(info["added"])

        amount = None
        if info.get("amount"):
            amount = float(info["amount"])

        return HistoryEntry(
            id=action_id,
            type=info.get("type", "unknown"),
            object=info.get("object", "unknown"),
            object_name=info.get("objectName"),
            status=info.get("status", "unknown"),
            amount=amount,
            date=date,
        )

    def get_domain_details(self, domain_name: str) -> DomainDetails:
        info = self.api.domain_info(domain_name)

        owner_id = int(info["user"]) if info.get("user") else None
        owner = None
        if owner_id is not None:
            try:
                owner = self.get_owner(owner_id)
            except HRDError:
                owner = None

        return DomainDetails(
            name=domain_name,
            status=info.get("status", "unknown"),
            create_date=self._parse_date(info["crDate"]) if info.get("crDate") else None,
            expiry_date=self._parse_date(info["exDate"]) if info.get("exDate") else None,
            privacy=info.get("privacy") == "true",
            privacy_protection_date=self._parse_date(info["ppDate"]) if info.get("ppDate") else None,
            nameservers=info.get("ns", []),
            hosts=info.get("host", []),
            dnssec_records=info.get("dnssec", []),
            action_ids=info.get("actions", []),
            owner_id=owner_id,
            owner=owner,
        )

    def get_owner(self, owner_id: int) -> Owner:
        data = self.api.user_info(owner_id)
        return self._parse_owner(data, owner_id)

    def _parse_owner(self, data: dict[str, Any], owner_id: int | None = None) -> Owner:
        return Owner(
            name=data.get("name", "unknown"),
            id=owner_id,
            type=data.get("type"),
            email=data.get("email"),
            street=data.get("street"),
            city=data.get("city"),
            postcode=data.get("postcode"),
            country=data.get("country"),
            id_number=data.get("idNumber"),
            landline_phone=data.get("landlinePhone"),
            mobile_phone=data.get("mobilePhone"),
        )

    def update_nameservers(self, domain_name: str, nameservers: list[str]) -> int | None:
        return self.api.domain_update(domain_name, nameservers)

    def list_hosts(self) -> list[str]:
        return list(self._paginate(lambda cursor: self.api.domain_host_list(last_name=cursor)))

    def get_host(self, name: str) -> dict[str, Any]:
        return self.api.domain_host_info(name)

    def create_host(self, name: str, ipv4: list[str] | None = None, ipv6: list[str] | None = None) -> int | None:
        return self.api.domain_host_create(name, ipv4, ipv6)

    def update_host(self, name: str, ipv4: list[str] | None = None, ipv6: list[str] | None = None) -> int | None:
        return self.api.domain_host_update(name, ipv4, ipv6)

    def delete_host(self, name: str) -> int | None:
        return self.api.domain_host_delete(name)

    def get_next_notification(self) -> dict[str, Any] | None:
        return self.api.poll_get()

    def ack_notification(self, notification_id: int) -> None:
        self.api.poll_ack(notification_id)

    def list_owner_ids(self) -> list[int]:
        return list(self._paginate(lambda cursor: self.api.user_list(last_id=cursor)))

    def renew_all_expiring(self, days: int = 30) -> dict[str, int]:
        """Renew every domain expiring within `days` days and return {name: action ID}.

        Domains that were not (or may not have been) renewed get a negative value instead:
        RENEWAL_FAILED, RENEWAL_UNCERTAIN (sent, but the result is unknown: check before trying
        again) or RENEWAL_UNCHECKED (the expiry date could not be read). If the domain list was
        incomplete, HRDIncompleteListError is raised at the end, with these results in `renewals`.
        """
        list_error: HRDIncompleteListError | None = None
        try:
            domains = self.list_domains()
        except HRDIncompleteListError as e:
            list_error = e
            domains = e.domains

        results = {}
        for domain in domains:
            if domain.expiry_unknown:
                results[domain.name] = RENEWAL_UNCHECKED
            elif domain.is_expiring_soon(days):
                try:
                    results[domain.name] = self.renew_domain(domain.name)
                except HRDUncertainResultError:
                    results[domain.name] = RENEWAL_UNCERTAIN
                except HRDError:
                    results[domain.name] = RENEWAL_FAILED

        if list_error:
            raise HRDIncompleteListError(str(list_error), domains, results) from list_error
        return results
