"""Phone alerts through ntfy: a message when a service goes down or stops sending
data, and another when it recovers.

Off until set up in Settings or with `run.py set-ntfy`, which write
`app.NTFY_FILE` (JSON, mode 0600):
    {"enabled": true, "url": "https://<server>/<topic>", "token": "<optional>",
     "also_watch": ["lighttpd", ...]}
`also_watch` is systemd units with no dashboard card; only up/down is checked for
those. The file is read on every poll, so a change needs no restart.

notify_step() is run by the poller after the status and data-flow steps. It reuses
their results (feeder_status, dataflow.current), so an alert means the same thing
as the dashboard banner. What has been announced is kept in `app.NTFY_STATE_FILE`,
so a monitor restart neither repeats an alert nor loses the recovery message; a
failed send leaves that state alone and is retried on the next poll.

This runs on the station itself: it can't report the Pi losing power or network.
"""
from __future__ import annotations

import http.client
import json
import logging
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

import app
from system import dataflow
from system.config_io import load_config, valid_unit_name, write_private_json
from system.feeders import feeder_status

logger = logging.getLogger(__name__)

DOWN_POLLS = 3         # consecutive bad polls (30 s apart) before "down" is announced
RECOVER_POLLS = 2      # consecutive good polls before "recovered" is announced
BOOT_GRACE_S = 300     # nothing is announced this soon after boot (services still starting)
TIMEOUT_S = 10
# Stack units that may have no card of their own; first setup picks the ones that are running.
CANDIDATES = ('lighttpd', 'graphs1090', 'collectd', 'docker', 'adsbfi-mlat',
              'adsbexchange-mlat', 'adsbexchange-stats')

URL_ERROR = 'Expected a full topic address, like https://ntfy.example.com/my-topic'
_TOPIC_RE = re.compile(r'[A-Za-z0-9_-]{1,64}')   # ntfy's own rule
_TOKEN_RE = re.compile(r'[!-~]{1,256}')          # visible ASCII: safe in a header

_counts: dict[str, dict[str, int]] = {}   # key -> {'bad': n, 'good': n}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib would re-send a redirected POST as a GET: "200 OK", nothing published.
    def redirect_request(self, *_a: Any, **_k: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def split_url(url: str) -> tuple[str, str]:
    """'https://host/topic' -> ('https://host/', 'topic'). ValueError if it isn't one."""
    parts = urlsplit(url.strip())
    base, _, topic = parts.path.rstrip('/').rpartition('/')
    _ = parts.port   # ValueError when it isn't a valid port
    if (parts.scheme not in ('http', 'https') or not parts.hostname or '@' in parts.netloc
            or parts.query or parts.fragment or not _TOPIC_RE.fullmatch(topic)):
        raise ValueError(URL_ERROR)
    return f'{parts.scheme}://{parts.netloc}{base}/', topic


def load_settings() -> dict[str, Any] | None:
    """The saved settings (alerts may still be switched off), or None if never set up."""
    data = _read(app.NTFY_FILE)
    return data if isinstance(data.get('url'), str) and data['url'] else None


def is_enabled(settings: dict[str, Any]) -> bool:
    return settings.get('enabled', True) is True


def _read(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def running_candidates() -> list[str]:
    """CANDIDATES that are up now and have no dashboard card."""
    cards = {f['key'] for f in load_config()}
    return [u for u in CANDIDATES if u not in cards and app.INIT.status(u)[0] == 'ok']


def _also_watch(settings: dict[str, Any] | None) -> list[str]:
    also = (settings or {}).get('also_watch')
    return [u for u in also if isinstance(u, str) and valid_unit_name(u)] if isinstance(also, list) else []


def send(settings: dict[str, Any], title: str, message: str, *, problem: bool) -> str | None:
    """Publish one message. None if the server accepted it, else what went wrong
    (text that is safe to show: never the topic or token)."""
    try:
        base, topic = split_url(settings['url'])
    except ValueError:
        return URL_ERROR
    body = {'topic': topic, 'title': title, 'message': message,
            'priority': 4 if problem else 3,
            'tags': ['rotating_light' if problem else 'white_check_mark']}
    headers = {'Content-Type': 'application/json', 'User-Agent': 'adsb-monitor'}
    if settings.get('token'):
        headers['Authorization'] = f'Bearer {settings["token"]}'
    req = urllib.request.Request(base, data=json.dumps(body).encode(), headers=headers, method='POST')
    try:
        with _opener.open(req, timeout=TIMEOUT_S):
            return None
    except urllib.error.HTTPError as e:
        code = int(e.code)
        e.close()
    except (OSError, ValueError, http.client.HTTPException) as e:
        logger.warning('ntfy server not reachable: %s', type(e).__name__)
        return 'could not reach the ntfy server'
    hint = {401: ' (token missing or wrong)', 403: ' (no permission to publish to this topic)'}.get(code, '')
    if 300 <= code < 400:
        hint = ' (redirect: use the final address, probably https://)'
    return f'the ntfy server answered HTTP {code}{hint}'


def send_test(settings: dict[str, Any]) -> str | None:
    return send(settings, f'{socket.gethostname()}: test alert', 'ADS-B alerts are set up.', problem=False)


def public_settings() -> dict[str, Any]:
    """What the Settings page shows. The token itself is never included."""
    s = load_settings()
    running = running_candidates()
    saved = _also_watch(s)
    return {'configured': s is not None, 'enabled': s is not None and is_enabled(s),
            'url': s['url'] if s else '', 'has_token': bool(s and s.get('token')),
            'also_watch': saved if s else running,
            'candidates': running + [u for u in saved if u not in running]}


def update_settings(d: dict[str, Any]) -> tuple[str | None, bool]:
    """Apply a change from the Settings page or set-ntfy: (error or None, test sent?).

    `d`: url, enabled, also_watch, token ('' or missing = keep the saved one) and
    clear_token. Turning alerts on, or changing the address or token while they are
    on, sends a test message and saves only if the server accepts it."""
    old = load_settings()
    url, token, also = d.get('url'), d.get('token', ''), d.get('also_watch')
    enabled, clear = d.get('enabled', True), d.get('clear_token', False)
    if not isinstance(url, str) or not isinstance(token, str) \
            or not isinstance(enabled, bool) or not isinstance(clear, bool):
        return 'invalid settings', False
    url, token = url.strip(), token.strip()
    try:
        server = split_url(url)[0]
    except ValueError:
        return URL_ERROR, False
    if token and not _TOKEN_RE.fullmatch(token):
        return 'That access token has characters a token cannot contain', False
    if not token and not clear and old and old.get('token'):
        # a saved token must not be sent to a server it wasn't entered for
        if _server_of(old['url']) != server:
            return 'The server changed: enter its access token, or remove the saved one', False
        token = old['token']
    if also is None:
        also = _also_watch(old) if old else running_candidates()
    allowed = {*CANDIDATES, *_also_watch(old)}
    if not isinstance(also, list) or not all(isinstance(u, str) and u in allowed for u in also):
        return 'unknown service in "also watch"', False
    new = {'enabled': enabled, 'url': url, 'token': token, 'also_watch': list(dict.fromkeys(also))}
    test = enabled and (old is None or not is_enabled(old)
                        or url != old['url'] or token != (old.get('token') or ''))
    if test:
        err = send_test(new)
        if err:
            return err, False
    write_private_json(app.NTFY_FILE, new)
    return None, test


def _server_of(url: str) -> str | None:
    """The server part of a saved address, or None if it isn't a valid address."""
    try:
        return split_url(url)[0]
    except ValueError:
        return None


def _targets(settings: dict[str, Any]) -> list[dict[str, Any]]:
    cards = load_config()
    keys = {f['key'] for f in cards}
    extra = [{'key': u, 'kind': 'service', 'label': u, 'status_only': True}
             for u in _also_watch(settings) if u not in keys]
    return cards + extra


def _check(f: dict[str, Any], announced: str | None) -> tuple[str, str]:
    """(state, detail); state is 'ok', 'down', 'stale' or 'hold' (no verdict this poll)."""
    status, detail = feeder_status(f)
    if status != 'ok':
        return 'down', detail
    if f.get('status_only'):
        return 'ok', ''
    flow = dataflow.current(f)
    if flow['state'] == 'stale':
        return 'stale', flow['detail']
    # running, but not (yet) known to be sending: that doesn't end a no-data alert
    if flow['state'] == 'pending' or (flow['state'] == 'unknown' and announced == 'stale'):
        return 'hold', ''
    return 'ok', ''


def _send_batch(settings: dict[str, Any], rows: list[tuple[str, str]], *, problem: bool) -> bool:
    """One message for everything that changed in this poll. rows: (label, text)."""
    host = socket.gethostname()
    if len(rows) == 1:
        title = f'{host}: {rows[0][0]} {"problem" if problem else "recovered"}'
    else:
        title = f'{host}: {len(rows)} services {"have problems" if problem else "recovered"}'
    err = send(settings, title, '\n'.join(f'{label}: {text}' for label, text in rows), problem=problem)
    if err:
        logger.warning('ntfy alert not sent, will retry: %s', err)
    return err is None


def notify_step() -> None:
    settings = load_settings()
    if settings is None:
        return
    if not is_enabled(settings):
        # forget open problems, so switching back on doesn't announce old recoveries
        _counts.clear()
        if _read(app.NTFY_STATE_FILE):
            write_private_json(app.NTFY_STATE_FILE, {})
        return
    # time.monotonic() counts from boot on Linux; the wall clock can jump at boot
    if time.monotonic() < BOOT_GRACE_S:
        return
    saved = _read(app.NTFY_STATE_FILE)
    targets = _targets(settings)
    keys = {f['key'] for f in targets}
    announced = {k: v for k, v in saved.items() if k in keys and isinstance(v, str)}
    problems: dict[str, tuple[str, str, str]] = {}   # key -> (state, label, text)
    recovered: dict[str, tuple[str, str]] = {}
    for f in targets:
        key, label = f['key'], f['label']
        try:
            state, detail = _check(f, announced.get(key))
        except Exception:
            continue   # the status step already reports this as a failed poll
        n = _counts.setdefault(key, {'bad': 0, 'good': 0})
        if state == 'hold':
            n.update(bad=0, good=0)
            continue
        if state == 'ok':
            n.update(bad=0, good=n['good'] + 1)
            if key in announced and n['good'] >= RECOVER_POLLS:
                recovered[key] = (label, 'running again' if announced[key] == 'down' else 'sending data again')
            continue
        n.update(bad=n['bad'] + 1, good=0)
        # 'stale' has already waited dataflow.STALE_AFTER_S
        if key not in announced and (state == 'stale' or n['bad'] >= DOWN_POLLS):
            text = f'down ({detail})' if state == 'down' else f'running but no data: {detail}'
            problems[key] = (state, label, text)
    if problems and _send_batch(settings, [(p[1], p[2]) for p in problems.values()], problem=True):
        announced.update({k: p[0] for k, p in problems.items()})
    if recovered and _send_batch(settings, list(recovered.values()), problem=False):
        for k in recovered:
            del announced[k]
    if announced != saved:
        write_private_json(app.NTFY_STATE_FILE, announced)


def reset() -> None:
    """Forget the poll counters (tests)."""
    _counts.clear()
