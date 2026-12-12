"""system/notify.py: when an ntfy alert is sent, retried and followed by a recovery."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import app as appmod
from system import notify

CARD = {'key': 'readsb', 'kind': 'service', 'label': 'readsb'}
CARD2 = {'key': 'piaware', 'kind': 'service', 'label': 'FlightAware'}


@pytest.fixture
def station(tmp_path, monkeypatch):
    """Two healthy cards, alerts on, sends captured. Change .status / .flow per key."""
    class S:
        status = {}
        flow = {}
        sent = []
        fail = False
        cards = [CARD, CARD2]
    s = S()
    s.status, s.flow, s.sent = {}, {}, []

    def send(_settings, title, message, *, problem):
        if s.fail:
            return 'nope'
        s.sent.append((problem, title, message))
        return None
    monkeypatch.setattr(appmod, 'NTFY_FILE', str(tmp_path / 'ntfy.json'))
    monkeypatch.setattr(appmod, 'NTFY_STATE_FILE', str(tmp_path / 'ntfy_state.json'))
    (tmp_path / 'ntfy.json').write_text(json.dumps(
        {'url': 'https://ntfy.example/t', 'also_watch': ['lighttpd', 'bad name;']}))
    monkeypatch.setattr(notify, 'load_config', lambda: s.cards)
    monkeypatch.setattr(notify, 'feeder_status', lambda f: s.status.get(f['key'], ('ok', 'active')))
    monkeypatch.setattr(notify.dataflow, 'current', lambda f: {
        'state': s.flow.get(f['key'], 'ok'), 'detail': 'no messages'})
    monkeypatch.setattr(notify, 'send', send)
    monkeypatch.setattr(notify.time, 'monotonic', lambda: 10_000.0)
    monkeypatch.setattr(notify.socket, 'gethostname', lambda: 'pi')
    notify.reset()
    yield s
    notify.reset()


def polls(n):
    for _ in range(n):
        notify.notify_step()


def test_down_is_announced_once_after_three_polls_then_recovery(station):
    station.status['readsb'] = ('error', 'failed')
    polls(2)
    assert station.sent == []
    polls(5)
    assert station.sent == [(True, 'pi: readsb problem', 'readsb: down (failed)')]
    station.status.clear()
    polls(1)
    assert len(station.sent) == 1
    polls(3)
    assert station.sent[1:] == [(False, 'pi: readsb recovered', 'readsb: running again')]


def test_short_restart_is_silent(station):
    station.status['readsb'] = ('error', 'activating')
    polls(2)
    station.status.clear()
    polls(5)
    assert station.sent == []


def test_stale_feeder_alerts_at_once_and_unknown_does_not_end_it(station):
    station.flow['readsb'] = 'stale'
    polls(1)
    assert station.sent == [(True, 'pi: readsb problem', 'readsb: running but no data: no messages')]
    station.flow['readsb'] = 'unknown'
    polls(5)
    assert len(station.sent) == 1
    station.flow['readsb'] = 'ok'
    polls(2)
    assert station.sent[1][2] == 'readsb: sending data again'


def test_simultaneous_problems_share_one_message(station):
    station.status.update(readsb=('error', 'failed'), piaware=('error', 'inactive'))
    polls(3)
    assert station.sent == [(True, 'pi: 2 services have problems',
                             'readsb: down (failed)\nFlightAware: down (inactive)')]


def test_extra_units_are_watched_and_invalid_names_dropped(station):
    station.status.update({'lighttpd': ('error', 'failed'), 'bad name;': ('error', 'x')})
    polls(3)
    assert [m for _, _, m in station.sent] == ['lighttpd: down (failed)']


def test_failed_send_is_retried(station):
    station.status['readsb'] = ('error', 'failed')
    station.fail = True
    polls(4)
    station.fail = False
    polls(2)
    assert len(station.sent) == 1


def test_monitor_restart_neither_repeats_nor_loses_the_recovery(station):
    station.status['readsb'] = ('error', 'failed')
    polls(3)
    notify.reset()
    polls(4)
    assert len(station.sent) == 1
    station.status.clear()
    notify.reset()
    polls(2)
    assert [p for p, _, _ in station.sent] == [True, False]


def test_quiet_after_boot_and_when_not_set_up(station, monkeypatch):
    station.status['readsb'] = ('error', 'failed')
    monkeypatch.setattr(notify.time, 'monotonic', lambda: 60.0)
    polls(5)
    monkeypatch.setattr(notify.time, 'monotonic', lambda: 10_000.0)
    os.remove(appmod.NTFY_FILE)
    polls(5)
    assert station.sent == []


@pytest.mark.parametrize('url,expected', [
    ('https://ntfy.example/alerts', ('https://ntfy.example/', 'alerts')),
    ('https://h.example:8443/sub/alerts/', ('https://h.example:8443/sub/', 'alerts')),
])
def test_split_url(url, expected):
    assert notify.split_url(url) == expected


@pytest.mark.parametrize('url', ['', 'alerts', 'https://ntfy.example', 'https://ntfy.example/', 'ftp://h/t',
                                 'https://user:pw@h/t', 'https://h:bad/t', 'https://h/t?x=1', 'https://h/bad topic'])
def test_split_url_rejects(url):
    with pytest.raises(ValueError):
        notify.split_url(url)


# ── the real HTTP send, against a local server ───────────────────────────────
@pytest.fixture
def server():
    got = []

    class H(BaseHTTPRequestHandler):
        code = 200
        def do_POST(self):
            body = self.rfile.read(int(self.headers['Content-Length']))
            got.append((self.path, dict(self.headers), json.loads(body)))
            self.send_response(H.code)
            self.send_header('Location', '/')
            self.send_header('Content-Length', '0')
            self.end_headers()
        def do_GET(self):
            self.send_response(200); self.end_headers()
        def log_message(self, *_a):
            pass
    srv = HTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{srv.server_port}/secret-topic', H, got
    srv.shutdown(); srv.server_close()


def test_send_publishes_json_with_the_token(server):
    url, _, got = server
    assert notify.send({'url': url, 'token': 'tk_x'}, 'Title ✓', 'body', problem=True) is None
    path, headers, body = got[0]
    assert path == '/' and headers['Authorization'] == 'Bearer tk_x'
    assert body == {'topic': 'secret-topic', 'title': 'Title ✓', 'message': 'body',
                    'priority': 4, 'tags': ['rotating_light']}


@pytest.mark.parametrize('code', [301, 401, 403, 500])
def test_send_failure_is_reported_without_topic_or_token(server, code):
    url, handler, _ = server
    handler.code = code
    err = notify.send({'url': url, 'token': 'tk_x'}, 't', 'm', problem=False)
    assert str(code) in err and 'secret-topic' not in err and 'tk_x' not in err


def test_send_to_a_dead_server_is_an_error_not_a_crash():
    assert notify.send({'url': 'http://127.0.0.1:1/t'}, 't', 'm', problem=False) == 'could not reach the ntfy server'


# ── switched off, and changing the settings ──────────────────────────────────
def saved():
    with open(appmod.NTFY_FILE, encoding='utf-8') as f:
        return json.load(f)


def test_switched_off_sends_nothing_and_forgets_open_problems(station):
    station.status['readsb'] = ('error', 'failed')
    polls(3)
    assert notify.update_settings({'url': 'https://ntfy.example/t', 'enabled': False}) == (None, False)
    station.status.clear()
    polls(5)
    assert len(station.sent) == 1
    assert notify.update_settings({'url': 'https://ntfy.example/t', 'enabled': True}) == (None, True)
    polls(5)
    assert [t for _, t, _ in station.sent[1:]] == ['pi: test alert']   # no old "recovered"


def test_existing_file_without_enabled_key_counts_as_on(station):
    assert 'enabled' not in saved()
    assert notify.public_settings()['enabled'] is True


def test_only_address_or_token_changes_send_a_test(station):
    base = {'url': 'https://ntfy.example/t', 'enabled': True}
    assert notify.update_settings({**base, 'also_watch': ['collectd']}) == (None, False)
    assert saved()['also_watch'] == ['collectd']
    assert notify.update_settings({**base, 'token': 'tk_1'}) == (None, True)
    assert notify.update_settings(base) == (None, False)
    assert saved()['token'] == 'tk_1' and saved()['also_watch'] == ['collectd']
    assert os.stat(appmod.NTFY_FILE).st_mode & 0o777 == 0o600


def test_saved_token_follows_the_topic_but_not_the_server(station):
    notify.update_settings({'url': 'https://ntfy.example/t', 'token': 'tk_1'})
    assert notify.update_settings({'url': 'https://ntfy.example/other'}) == (None, True)
    assert saved()['token'] == 'tk_1'
    before = len(station.sent)
    for url in ('https://evil.example/t', 'http://ntfy.example/t'):
        err, _ = notify.update_settings({'url': url})
        assert 'server changed' in err
    assert len(station.sent) == before and saved()['url'] == 'https://ntfy.example/other'
    assert notify.update_settings({'url': 'https://new.example/t', 'clear_token': True}) == (None, True)
    assert saved()['token'] == ''


def test_failed_test_message_leaves_the_file_alone(station):
    before = saved()
    station.fail = True
    assert notify.update_settings({'url': 'https://ntfy.example/new'}) == ('nope', False)
    assert saved() == before


@pytest.mark.parametrize('bad', [
    {'url': None}, {'url': 'nope'}, {'url': 'https://h/t', 'enabled': 'yes'},
    {'url': 'https://h/t', 'token': 'a\r\nX: y'}, {'url': 'https://h/t', 'also_watch': ['ssh']},
    {'url': 'https://h/t', 'also_watch': 'lighttpd'},
])
def test_invalid_settings_are_refused(station, bad):
    before = saved()
    assert notify.update_settings(bad)[0]
    assert saved() == before and station.sent == []


# ── routes ───────────────────────────────────────────────────────────────────
@pytest.fixture
def client():
    appmod.app.config['TESTING'] = True
    return appmod.app.test_client()


def test_routes_save_test_and_never_return_the_token(station, client):
    r = client.post('/api/settings/ntfy', json={'url': 'https://ntfy.example/t', 'token': 'tk_secret',
                                                'enabled': True, 'also_watch': []})
    assert r.get_json()['tested'] is True and 'tk_secret' not in r.text
    r = client.get('/api/settings/ntfy')
    assert r.get_json()['settings']['has_token'] is True and 'tk_secret' not in r.text
    assert client.post('/api/settings/ntfy/test').get_json() == {'ok': True}
    station.fail = True
    assert client.post('/api/settings/ntfy/test').get_json() == {'ok': False, 'error': 'nope'}


def test_route_test_needs_saved_settings(station, client):
    os.remove(appmod.NTFY_FILE)
    assert client.post('/api/settings/ntfy/test').status_code == 400


def test_routes_are_admin_only(station, client):
    appmod._request_port.port = appmod.READONLY_PORT
    try:
        assert client.get('/api/settings/ntfy').status_code == 403
        assert client.post('/api/settings/ntfy', json={}).status_code == 403
        assert client.post('/api/settings/ntfy/test').status_code == 403
    finally:
        appmod._request_port.port = appmod.ADMIN_PORT
    assert station.sent == []
