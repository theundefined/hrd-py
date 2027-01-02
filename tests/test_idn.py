"""Non-ASCII domain names are sent to HRD as punycode (docs_api/PROTOCOL.md)."""

import struct
import xml.etree.ElementTree as ET

import pytest

from hrd_py.api import HRDApi
from hrd_py.exceptions import HRDError

NS = "{http://api.hrd.pl/api/}"


@pytest.fixture
def ssl_sock(mocker):
    mocker.patch("socket.create_connection")
    mock_context = mocker.patch("ssl.create_default_context")
    return mock_context.return_value.wrap_socket.return_value


def _call(ssl_sock, method, *args):
    """Call an API method and return the names (and lastName) found in the request it sent."""
    tag = {
        "domain_info": "info",
        "domain_renew": "renew",
        "domain_update": "update",
        "domain_host_create": "hostCreate",
        "domain_host_update": "hostUpdate",
        "domain_host_delete": "hostDelete",
        "domain_host_info": "hostInfo",
        "domain_list": "list",
        "domain_host_list": "hostList",
    }[method]
    response = f'<api xmlns="http://api.hrd.pl/api/"><domain><{tag}><actionId>1</actionId></{tag}></domain></api>'
    ssl_sock.recv.side_effect = [struct.pack(">I", len(response.encode())), response.encode()]

    getattr(HRDApi("login", "pass", "deadbeef"), method)(*args)

    sent = ET.fromstring(ssl_sock.sendall.call_args[0][0][68:].decode())
    return [e.text for e in sent.iter() if e.tag in (f"{NS}name", f"{NS}lastName")]


@pytest.mark.parametrize(
    "method, args",
    [
        ("domain_info", ("żółw.pl",)),
        ("domain_renew", ("żółw.pl", "2027-01-31")),
        ("domain_host_create", ("żółw.pl", ["192.0.2.1"])),
        ("domain_host_update", ("żółw.pl", ["192.0.2.1"])),
        ("domain_host_delete", ("żółw.pl",)),
        ("domain_host_info", ("żółw.pl",)),
        ("domain_list", ("żółw.pl",)),
        ("domain_host_list", ("żółw.pl",)),
    ],
)
def test_non_ascii_name_is_sent_as_punycode(ssl_sock, method, args):
    assert _call(ssl_sock, method, *args) == ["xn--w-uga1v8h.pl"]


def test_nameservers_are_sent_as_punycode(ssl_sock):
    names = _call(ssl_sock, "domain_update", "Żółw.PL", ["ns1.żółw.pl", "ns2.example.com"])
    assert names == ["xn--w-uga1v8h.pl", "ns1.xn--w-uga1v8h.pl", "ns2.example.com"]


def test_sharp_s_is_not_turned_into_another_domain(ssl_sock):
    # IDNA2003 (Python's "idna" codec) would give "strasse.pl", which someone else may own.
    assert _call(ssl_sock, "domain_renew", "straße.pl", "2027-01-31") == ["xn--strae-oqa.pl"]


@pytest.mark.parametrize("name", ["Example.PL", "xn--w-uga1v8h.pl", "_dmarc.example.pl"])
def test_ascii_name_is_sent_unchanged(ssl_sock, name):
    assert _call(ssl_sock, "domain_info", name) == [name]


def test_invalid_name_fails_before_anything_is_sent(ssl_sock):
    ssl_sock.recv.return_value = b""  # a request sent anyway fails instead of reading a mock forever
    with pytest.raises(HRDError, match="Invalid domain name"):
        HRDApi("login", "pass", "deadbeef").domain_renew("ż_ó.pl", "2027-01-31")
    ssl_sock.sendall.assert_not_called()
