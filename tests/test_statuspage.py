"""the status page's defences (MAJOR 3): loopback binding is not an
access control. a request must claim a loopback Host, and a
state-changing POST must carry the per-run token the page hands out —
otherwise any web page the owner opens could lift their pause.
"""

import http.client
import re
import urllib.parse

import pytest

from processync import config as config_mod, statuspage
from processync.identity import load_or_create_identity
from processync.runner import WorkerState


@pytest.fixture()
def page(tmp_path):
    home = tmp_path / "home"
    identity = load_or_create_identity(home)
    server = statuspage.serve(home, WorkerState(), identity,
                               "http://127.0.0.1:5000", 0)
    yield server, home, server.server_address[1]
    server.shutdown()


def _request(port, method, path, *, host=None, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    all_headers = dict(headers or {})
    if host is not None:
        all_headers["Host"] = host
    conn.request(method, path, body=body, headers=all_headers)
    res = conn.getresponse()
    data = res.read()
    conn.close()
    return res.status, data


def _form(**fields):
    return urllib.parse.urlencode(fields)


def _page_token(port):
    status, body = _request(port, "GET", "/")
    assert status == 200
    match = re.search(rb'name="token" value="([^"]+)"', body)
    assert match, "the page must hand out its form token"
    return match.group(1).decode()


def test_page_serves_on_loopback_and_hands_out_a_token(page):
    _, _, port = page
    status, body = _request(port, "GET", "/")
    assert status == 200
    assert b"Processync" in body


def test_foreign_host_header_is_refused(page):
    _, _, port = page
    status, _ = _request(port, "GET", "/", host="evil.example")
    assert status == 403


def test_post_without_the_token_changes_nothing(page):
    _, home, port = page
    config_mod.set_pause(home, indefinite=True)
    status, _ = _request(port, "POST", "/resume", body="")
    assert status == 403
    assert config_mod.is_paused(home)     # the pause survived the poke


def test_cross_site_origin_is_refused_even_with_the_token(page):
    server, home, port = page
    config_mod.set_pause(home, indefinite=True)
    status, _ = _request(
        port, "POST", "/resume",
        headers={"Origin": "https://evil.example"},
        body=_form(token=server.status_token))
    assert status == 403
    assert config_mod.is_paused(home)


def test_pause_hours_from_the_page_are_bounded(page):
    server, home, port = page
    status, _ = _request(
        port, "POST", "/pause",
        body=_form(token=server.status_token, hours="999999"))
    assert status == 400
    assert not config_mod.is_paused(home)  # not paused until the year 2141


def test_the_pages_own_forms_work(page):
    server, home, port = page
    token = _page_token(port)
    assert token == server.status_token
    status, _ = _request(port, "POST", "/pause",
                         body=_form(token=token, hours="2"))
    assert status == 303
    assert config_mod.is_paused(home)
    status, _ = _request(port, "POST", "/resume", body=_form(token=token))
    assert status == 303
    assert not config_mod.is_paused(home)
