from io import BytesIO
from unittest.mock import MagicMock

import pytest
from urllib3 import HTTPResponse
from urllib3.exceptions import SSLError

from collectors import contact_web as web
from collectors.company_contacts import _Pages


def response(status=200, body=b"", content_type="text/html", **headers):
    return HTTPResponse(status=status, body=BytesIO(body), preload_content=False,
                        headers={"Content-Type": content_type, **headers})


@pytest.fixture
def network(monkeypatch):
    dns = MagicMock(return_value=[(None, None, None, None, ("8.8.8.8", 443))])
    monkeypatch.setattr(web.socket, "getaddrinfo", dns)
    pool = MagicMock()
    monkeypatch.setattr(web.urllib3, "HTTPSConnectionPool", pool)
    return dns, pool, pool.return_value.__enter__.return_value.urlopen


@pytest.mark.parametrize("value", [
    "http://company.ru", "https://company.ru:444", "https://user@company.ru", "https://@company.ru",
    "https://company.ru\\@elsewhere.ru", "https://company.ru/\nHost: elsewhere.ru", "localhost", "a.local",
    "10.1.2.3", "https://[::1]/", "8.8.8.8", "0177.1", "0x7f.0x1", "123456789", "file:///etc/hosts",
])
def test_unsafe_urls_never_reach_dns(value, network):
    with pytest.raises(ValueError):
        web.fetch_page(value)
    network[0].assert_not_called()


@pytest.mark.parametrize("address", [
    "127.0.0.1", "169.254.169.254", "168.63.129.16", "100.64.0.1", "192.168.1.1", "10.0.0.9", "0.0.0.0",
    "224.0.0.1", "::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::",
])
def test_one_unsafe_dns_result_blocks_the_entire_request(address, network):
    dns, pool, _ = network
    dns.return_value.append((None, None, None, None, (address, 443)))
    with pytest.raises(ValueError):
        web.fetch_page("company.ru")
    pool.assert_not_called()


def test_pins_ip_and_checks_hostname_on_every_hop(network):
    dns, pool, get = network
    get.side_effect = [response(301, Location="https://www.company.ru/news?a=1#intro"),
                       response(body="Почта".encode("cp1251"), content_type="text/html; charset=windows-1251")]
    assert web.fetch_page("COMPANY.ru:443") == ("https://www.company.ru/news?a=1", "Почта")
    assert [call.args[0] for call in dns.call_args_list] == ["company.ru", "www.company.ru"]
    for call, host in zip(pool.call_args_list, ("company.ru", "www.company.ru"), strict=True):
        assert call.args == ("8.8.8.8",)
        assert call.kwargs == dict(server_hostname=host, assert_hostname=host, cert_reqs="CERT_REQUIRED")
    assert get.call_args.args == ("GET", "/news?a=1")
    kwargs = get.call_args.kwargs
    assert kwargs["headers"] == {"Host": "www.company.ru", "User-Agent": "FactScope/1.0"}
    assert kwargs["redirect"] is kwargs["retries"] is kwargs["preload_content"] is False


def test_idn_and_utf8_without_charset(network):
    network[2].return_value = response(body="Почта".encode())
    assert web.fetch_page("пример.рф") == ("https://xn--e1afmkfd.xn--p1ai/", "Почта")


@pytest.mark.parametrize("location", ["//other.ru", "https://company.ru.evil.org", "http://company.ru"])
def test_unsafe_redirect_is_not_followed(location, network):
    network[2].return_value = response(302, Location=location)
    with pytest.raises(ValueError):
        web.fetch_page("company.ru")
    assert network[0].call_count == 1


def test_redirect_rechecks_dns(network):
    dns, _, get = network
    dns.side_effect = [dns.return_value, [(None, None, None, None, ("127.0.0.1", 443))]]
    get.return_value = response(302, Location="/contacts")
    with pytest.raises(ValueError):
        web.fetch_page("company.ru")
    assert get.call_count == 1


@pytest.mark.parametrize("target_host", ["company.ru", "www.company.ru"])
def test_redirect_checks_robots_before_fetching_target(network, target_host):
    deny = response(content_type="text/plain", body=b"User-agent: *\nDisallow: /private")
    moved = response(302, Location=f"https://{target_host}/private")
    get = network[2]
    same_origin = target_host == "company.ru"
    get.side_effect = [deny, moved] if same_origin else [response(content_type="text/plain"), moved, deny]

    with pytest.raises(OSError, match="Страница закрыта для сбора"):
        _Pages().read("https://company.ru/contacts")

    requests = [call.args[1] for call in get.call_args_list]
    assert requests == (["/robots.txt", "/contacts"] if same_origin else ["/robots.txt", "/contacts", "/robots.txt"])


def test_robots_is_plain_text_and_only_missing_files_are_empty(network):
    get = network[2]
    get.side_effect = [response(404), response(content_type="text/plain", body=b"User-agent: *"), response(403)]
    assert web.fetch_robots("company.ru/path?q") == ""
    assert get.call_args.args == ("GET", "/robots.txt")
    assert web.fetch_robots("company.ru") == "User-agent: *"
    with pytest.raises(OSError):
        web.fetch_robots("company.ru")


def test_failure_modes(network, monkeypatch):
    monkeypatch.setattr(web, "_MAX_BYTES", 4)
    get = network[2]
    get.side_effect = [response(body=b"12345"), response(content_type="image/png"), response(503), SSLError()]
    for _ in range(4):
        with pytest.raises(OSError):
            web.fetch_page("company.ru")
    with pytest.raises(TimeoutError):
        web.fetch_page("company.ru", timeout=0)
    assert get.call_count == 4
