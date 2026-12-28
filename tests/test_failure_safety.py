"""Failures around requests that cost money must be visible and must not invite a repeat."""

import os
import stat
import struct
from datetime import datetime, timedelta

import pytest

from hrd_py.api import HRDApi, _redact_pass
from hrd_py.cli import cli
from hrd_py.client import HRDClient
from hrd_py.config import ConfigManager
from hrd_py.exceptions import (
    HRDAPIError,
    HRDCommunicationError,
    HRDError,
    HRDIncompleteListError,
    HRDUncertainResultError,
)
from hrd_py.models import Domain

LOGIN_OK = '<api xmlns="http://api.hrd.pl/api/"><status>ok</status><token>t0k3n</token></api>'
RENEW_OK = '<api xmlns="http://api.hrd.pl/api/"><domain><renew><actionId>7</actionId></renew></domain></api>'


class FakeSocket:
    """A TLS socket returning a scripted byte stream, at most `chunk` bytes per recv()."""

    def __init__(self, stream=b"", chunk=65536, send_error=None):
        self.stream = stream
        self.chunk = chunk
        self.send_error = send_error
        self.sent = []

    def sendall(self, data):
        if self.send_error:
            raise self.send_error
        self.sent.append(data)

    def recv(self, size):
        size = min(size, self.chunk)
        data, self.stream = self.stream[:size], self.stream[size:]
        return data

    def close(self):
        pass


def frame(xml):
    data = xml.encode()
    return struct.pack(">I", len(data)) + data


@pytest.fixture
def api_with(mocker):
    def make(sock, **kwargs):
        mocker.patch("socket.create_connection")
        mocker.patch("ssl.create_default_context").return_value.wrap_socket.return_value = sock
        return HRDApi("login", "pass", "deadbeef", **kwargs)

    return make


@pytest.mark.parametrize("chunk", [1, 3])
def test_response_split_into_small_chunks_is_read_completely(api_with, chunk):
    # recv(4) may return fewer than 4 bytes; a successful renewal must not look like a failure.
    api = api_with(FakeSocket(frame(RENEW_OK), chunk=chunk))
    assert api.domain_renew("example.com", "2026-12-31") == 7


@pytest.mark.parametrize(
    "sock",
    [
        FakeSocket(b""),
        FakeSocket(frame(RENEW_OK)[:20]),
        FakeSocket(frame("<api><domain>")),
        FakeSocket(frame("<api><domain><renew/></domain></api>")),
        FakeSocket(send_error=TimeoutError("timed out")),
    ],
    ids=["closed", "truncated", "malformed", "no-action-id", "send-timeout"],
)
def test_renewal_without_a_readable_answer_is_uncertain(api_with, sock):
    with pytest.raises(HRDUncertainResultError):
        api_with(sock).domain_renew("example.com", "2026-12-31")


def test_api_error_is_not_uncertain(api_with):
    api = api_with(FakeSocket(frame("<api><message>no funds</message></api>")))
    with pytest.raises(HRDAPIError, match="no funds"):
        api.domain_renew("example.com", "2026-12-31")


def test_failed_connection_is_not_uncertain(mocker):
    mocker.patch("socket.create_connection", side_effect=ConnectionRefusedError("refused"))
    with pytest.raises(HRDCommunicationError) as exc_info:
        HRDApi("login", "pass", "deadbeef").domain_renew("example.com", "2026-12-31")
    assert not isinstance(exc_info.value, HRDUncertainResultError)


def test_broken_read_only_request_is_not_uncertain(api_with):
    with pytest.raises(HRDCommunicationError) as exc_info:
        api_with(FakeSocket(b"")).domain_info("example.com")
    assert not isinstance(exc_info.value, HRDUncertainResultError)


def test_debug_output_masks_session_token(api_with, capsys):
    api_with(FakeSocket(frame(LOGIN_OK)), debug=True).login()
    out = capsys.readouterr().out
    assert "<token>********</token>" in out
    assert "t0k3n" not in out
    assert _redact_pass("<tokens>x</tokens>") == "<tokens>x</tokens>"


@pytest.mark.parametrize("existing", [False, True])
def test_config_is_never_readable_by_others_while_being_written(tmp_path, monkeypatch, existing):
    path = tmp_path / "hrd.yaml"
    if existing:
        path.write_text("{}")
        path.chmod(0o644)

    modes = []

    def dump(config, stream):
        modes.append(stat.S_IMODE(os.fstat(stream.fileno()).st_mode))

    monkeypatch.setattr("hrd_py.config.yaml.safe_dump", dump)
    old_umask = os.umask(0o022)
    try:
        ConfigManager(str(path)).add_profile("p", "login", "password", "aabb")
    finally:
        os.umask(old_umask)
    assert modes == [0o600]


@pytest.mark.parametrize(
    ("method", "list_name"),
    [
        ("domain_list", "list_domains"),
        ("domain_host_list", "list_hosts"),
        ("user_list", "list_owner_ids"),
        ("action_list", "get_history"),
    ],
)
def test_pagination_continues_after_a_one_item_page(mocker, method, list_name):
    client = HRDClient("login", "pass", "deadbeef")
    api = mocker.patch.object(client, "api")
    pages = {None: [1], 1: [2, 3], 3: []}
    getattr(api, method).side_effect = lambda **kwargs: pages[next(iter(kwargs.values()))]
    api.domain_info.return_value = {"status": "registered"}
    api.action_info.return_value = {}
    assert len(getattr(client, list_name)()) == 3


def test_pagination_stops_when_the_cursor_does_not_move(mocker):
    client = HRDClient("login", "pass", "deadbeef")
    api = mocker.patch.object(client, "api")
    api.user_list.return_value = [1, 2]
    assert client.list_owner_ids() == [1, 2]


def test_get_history_does_not_hide_a_broken_connection(mocker):
    client = HRDClient("login", "pass", "deadbeef")
    api = mocker.patch.object(client, "api")
    api.action_list.side_effect = [[1], []]
    api.action_info.side_effect = HRDCommunicationError("timed out")
    with pytest.raises(HRDCommunicationError):
        client.get_history()


@pytest.fixture
def cli_clients(mocker):
    """Two configured profiles, each with its own mocked client."""
    clients = {}
    for name in ("alpha", "beta"):
        ConfigManager().add_profile(name, name, "pass", "aabb")
        clients[name] = mocker.MagicMock()
    mocker.patch("hrd_py.cli.HRDClient", side_effect=lambda login, *args, **kwargs: clients[login])
    return clients


@pytest.mark.parametrize(
    ("args", "method"),
    [
        (["renew", "example.com"], "renew_domain"),
        (["nameservers", "example.com", "ns1.example.net", "ns2.example.net"], "update_nameservers"),
        (["host", "create", "ns1.example.com", "--ipv4", "192.0.2.1"], "create_host"),
        (["host", "update", "ns1.example.com", "--ipv4", "192.0.2.1"], "update_host"),
        (["host", "delete", "ns1.example.com"], "delete_host"),
    ],
)
def test_uncertain_result_stops_the_profile_search(runner, cli_clients, args, method):
    getattr(cli_clients["alpha"], method).side_effect = HRDUncertainResultError("timed out")
    getattr(cli_clients["beta"], method).side_effect = HRDError("not found")

    result = runner.invoke(cli, args)

    assert result.exit_code == 1
    assert "timed out" in result.output
    assert "before trying again" in result.output
    assert "not found" not in result.output
    getattr(cli_clients["beta"], method).assert_not_called()


@pytest.mark.parametrize("args", [["auto-renew", "--no-ask"], ["domains"]])
def test_unchecked_domains_are_reported(runner, cli_clients, args):
    cli_clients["alpha"].list_domains.return_value = [Domain(name="hidden.pl", status="unknown")]
    cli_clients["beta"].list_domains.return_value = []

    result = runner.invoke(cli, args)

    assert result.exit_code == 1
    assert "could not check the expiry of 1 domain(s): hidden.pl" in result.output


class FakeApi:
    """Stands in for HRDApi: a server with sessions, whose failures are scripted per request."""

    def __init__(self, pages, infos=None, failures=None):
        self.pages = pages  # {cursor: page}
        self.infos = infos or {}
        self.failures = failures or {}  # {request: [exception or None, ...]}
        self.logged_in = False
        self.calls = []

    def _call(self, *request):
        self.calls.append(request)
        errors = self.failures.get(request) or [None]
        error = errors.pop(0) if len(errors) > 1 else errors[0]
        if isinstance(error, HRDCommunicationError):
            self.logged_in = False
        if error:
            raise error
        if request != ("login",) and not self.logged_in:
            raise HRDAPIError("not logged in")

    def count(self, *request):
        return self.calls.count(request)

    def login(self):
        self._call("login")
        self.logged_in = True
        return "token"

    def domain_list(self, last_name=None):
        self._call("list", last_name)
        return self.pages.get(last_name, [])

    def domain_info(self, name):
        self._call("info", name)
        return self.infos.get(name, {"status": "registered", "exDate": SOON, "user": "5"})

    def domain_renew(self, name, current_expiry_date, period=1):
        self._call("renew", name)
        return 100

    def user_info(self, user_id):
        return {"name": "Example"}


SOON = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")  # noqa: DTZ005
TIMEOUT = HRDCommunicationError("timed out")


@pytest.fixture
def run_with(runner, mocker):
    """Run the CLI with the real HRDClient on top of a FakeApi."""

    def run(api, *args):
        ConfigManager().add_profile("default", "login", "pass", "aabb")
        mocker.patch("hrd_py.client.HRDApi", return_value=api)
        return runner.invoke(cli, list(args))

    return run


def test_auto_renew_retries_a_read_after_logging_in_again(run_with):
    api = FakeApi({None: ["a.pl", "b.pl"]}, failures={("info", "a.pl"): [TIMEOUT, None]})
    result = run_with(api, "auto-renew", "--no-ask")
    assert result.exit_code == 0
    assert api.count("renew", "a.pl") == api.count("renew", "b.pl") == 1


def test_auto_renew_goes_on_when_one_domain_hangs(run_with):
    api = FakeApi({None: ["a.pl", "hangs.pl", "c.pl"]}, failures={("info", "hangs.pl"): [TIMEOUT]})
    result = run_with(api, "auto-renew", "--no-ask")
    assert result.exit_code == 1
    assert "1 domain(s): hangs.pl (unknown)" in result.output
    assert api.count("info", "hangs.pl") == 2
    assert api.count("renew", "hangs.pl") == 0
    assert api.count("renew", "a.pl") == api.count("renew", "c.pl") == 1


def test_listing_gives_up_after_three_failures_in_a_row(run_with):
    names = ["ok.pl", "f1.pl", "f2.pl", "f3.pl", "rest1.pl", "rest2.pl"]
    api = FakeApi({None: names}, failures={("info", f"f{i}.pl"): [TIMEOUT] for i in (1, 2, 3)})
    result = run_with(api, "auto-renew", "--no-ask")
    assert result.exit_code == 1
    assert "5 domain(s)" in result.output
    assert api.count("info", "rest1.pl") == api.count("info", "rest2.pl") == 0
    assert api.count("renew", "ok.pl") == 1


def test_failures_that_are_not_in_a_row_do_not_stop_listing(run_with):
    names = ["f1.pl", "f2.pl", "ok1.pl", "f3.pl", "f4.pl", "ok2.pl"]
    api = FakeApi({None: names}, failures={("info", f"f{i}.pl"): [TIMEOUT] for i in (1, 2, 3, 4)})
    run_with(api, "auto-renew", "--no-ask")
    assert api.count("renew", "ok1.pl") == api.count("renew", "ok2.pl") == 1


@pytest.mark.parametrize("command", [["auto-renew", "--no-ask"], ["domains"], ["owner-info", "5"]])
def test_incomplete_domain_list_is_used_and_reported(run_with, command):
    api = FakeApi({None: ["a.pl", "b.pl"], "b.pl": ["c.pl"]}, failures={("list", "b.pl"): [TIMEOUT]})
    result = run_with(api, *command)
    assert result.exit_code == 1
    assert "Domain list is incomplete: timed out" in result.output
    assert api.count("list", "b.pl") == 2
    if command[0] == "auto-renew":
        assert api.count("renew", "a.pl") == api.count("renew", "b.pl") == 1
    else:
        assert "a.pl" in result.output


def test_owner_info_reports_domains_it_could_not_check(run_with):
    api = FakeApi({None: ["a.pl", "hangs.pl"]}, failures={("info", "hangs.pl"): [TIMEOUT]})
    result = run_with(api, "owner-info", "5")
    assert result.exit_code == 1
    assert "could not check the owner of 1 domain(s): hangs.pl" in result.output


@pytest.mark.parametrize("error", [HRDUncertainResultError("timed out"), TIMEOUT])
def test_renewal_is_never_repeated(run_with, error):
    for command in (["renew", "a.pl"], ["auto-renew", "--no-ask"]):
        api = FakeApi({None: ["a.pl"]}, failures={("renew", "a.pl"): [error, None]})
        result = run_with(api, *command)
        assert result.exit_code == 1
        assert api.count("renew", "a.pl") == 1


def test_failed_login_after_a_renewal_does_not_abandon_other_domains(run_with):
    api = FakeApi(
        {None: ["a.pl", "b.pl", "c.pl"]},
        failures={
            ("renew", "a.pl"): [HRDUncertainResultError("timed out")],
            ("login",): [None, TIMEOUT, TIMEOUT, None],
        },
    )
    result = run_with(api, "auto-renew", "--no-ask")
    assert result.exit_code == 1
    assert "Result unknown, check before trying again: timed out" in result.output
    assert api.count("renew", "b.pl") == 0  # both login attempts failed
    assert api.count("renew", "c.pl") == 1


def test_refused_login_is_reported_as_a_connection_problem(run_with):
    api = FakeApi(
        {None: ["a.pl", "b.pl"]},
        failures={("info", "a.pl"): [TIMEOUT], ("login",): [None, HRDAPIError("busy"), None]},
    )
    result = run_with(api, "auto-renew", "--no-ask")
    assert "a.pl (unknown)" in result.output
    assert api.count("renew", "b.pl") == 1


@pytest.mark.parametrize(
    "pages",
    [
        {None: ["a.pl", "a.pl", "b.pl"]},
        {None: ["a.pl", "b.pl"], "b.pl": ["b.pl"]},
        {None: ["a.pl", "b.pl"], "b.pl": ["b.pl", "c.pl"], "c.pl": ["c.pl"]},
        {None: ["a.pl"], "a.pl": ["b.pl"], "b.pl": ["a.pl"]},
    ],
    ids=["within-page", "cursor", "cursor-first", "cycle"],
)
def test_repeated_names_are_renewed_once(run_with, pages):
    api = FakeApi(pages)
    # An endless loop would otherwise hang the test run.
    api.failures = {("list", "b.pl"): [None] * 5 + [AssertionError("endless pagination")]}
    result = run_with(api, "auto-renew", "--no-ask")
    assert result.exit_code == 0
    renewed = [call[1] for call in api.calls if call[0] == "renew"]
    assert renewed == sorted({name for page in pages.values() for name in page})


@pytest.mark.parametrize("info", [{"status": "registered"}, {"status": "registered", "exDate": "31.12.2026"}])
@pytest.mark.parametrize("command", [["auto-renew", "--no-ask"], ["domains"], ["domains", "--all"]])
def test_domain_without_a_readable_expiry_date_is_reported(run_with, info, command):
    result = run_with(FakeApi({None: ["a.pl"]}, infos={"a.pl": info}), *command)
    assert result.exit_code == 1
    assert "could not check the expiry of 1 domain(s): a.pl (registered)" in result.output


def test_renew_all_expiring_tells_failures_apart(mocker):
    api = FakeApi(
        {None: ["ok.pl", "failed.pl", "uncertain.pl", "hangs.pl", "nodate.pl"]},
        infos={"nodate.pl": {"status": "registered"}},
        failures={
            ("renew", "failed.pl"): [HRDAPIError("no funds")],
            ("renew", "uncertain.pl"): [HRDUncertainResultError("timed out")],
            ("info", "hangs.pl"): [TIMEOUT],
        },
    )
    mocker.patch("hrd_py.client.HRDApi", return_value=api)
    client = HRDClient("login", "pass", "aabb")
    client.login()
    expected = {"ok.pl": 100, "failed.pl": -1, "uncertain.pl": -2, "hangs.pl": -3, "nodate.pl": -3}
    assert client.renew_all_expiring() == expected

    api.failures[("list", "nodate.pl")] = [TIMEOUT]
    with pytest.raises(HRDIncompleteListError) as exc_info:
        client.renew_all_expiring()
    assert exc_info.value.renewals == expected
    assert [d.name for d in exc_info.value.domains] == list(expected)
