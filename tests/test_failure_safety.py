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


def test_list_domains_does_not_hide_a_broken_connection(mocker):
    client = HRDClient("login", "pass", "deadbeef")
    api = mocker.patch.object(client, "api")
    api.domain_list.side_effect = [["a.pl", "b.pl"], []]
    api.domain_info.side_effect = [HRDAPIError("no access"), HRDCommunicationError("timed out")]
    with pytest.raises(HRDCommunicationError):
        client.list_domains()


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


def _expiring(name):
    return Domain(name=name, status="registered", expiry_date=datetime.now() + timedelta(days=3))  # noqa: DTZ005


@pytest.mark.parametrize("args", [["auto-renew", "--no-ask"], ["domains"]])
def test_unchecked_domains_are_reported(runner, cli_clients, args):
    cli_clients["alpha"].list_domains.return_value = [Domain(name="hidden.pl", status="unknown")]
    cli_clients["beta"].list_domains.return_value = []

    result = runner.invoke(cli, args)

    assert result.exit_code == 1
    assert "could not check 1 domain(s): hidden.pl" in result.output


def test_auto_renew_logs_in_again_after_a_broken_connection(runner, cli_clients):
    alpha = cli_clients["alpha"]
    alpha.list_domains.return_value = [_expiring("a.pl"), _expiring("b.pl"), _expiring("c.pl")]
    alpha.renew_domain.side_effect = [HRDUncertainResultError("timed out"), HRDCommunicationError("refused"), 5]
    cli_clients["beta"].list_domains.return_value = []

    result = runner.invoke(cli, ["auto-renew", "--no-ask"])

    assert result.exit_code == 1
    assert "Result unknown, check before trying again: timed out" in result.output
    assert "Failed: refused" in result.output
    assert "Success: 5" in result.output
    assert [c.args[0] for c in alpha.renew_domain.call_args_list] == ["a.pl", "b.pl", "c.pl"]
    assert alpha.login.call_count == 3
