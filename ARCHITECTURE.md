# ADS-B Stack Monitor — Code Architecture

Physical, file-by-file layout of the program. For *what* the domain terms
mean (Feeder, Uptime, Host, Config store, ...), see [CONTEXT.md](CONTEXT.md).
For the history of how this got split out of a single 1,841-line `app.py`,
see [docs/route-module-split.md](docs/route-module-split.md).

## The shape

```
run.py            Process entry point. `import app` + init_db() + start
                  background_poll/refresh_versions threads + run_server(port).
                  The ONLY thing that may execute this codebase as __main__.

app.py            Flask() instance, ProxyFix, true global config (CONFIG_FILE,
                  DB_FILE, HOST, INIT, port config, per-request port tagging),
                  register_blueprints(app), make_tagged_app/run_server.
                  Re-exports ~100 names moved into system/*.py so the existing
                  test suite (`import app as appmod; appmod.X(...)`) keeps
                  working unchanged — see "Why app.py re-exports everything"
                  below.

system/           Business logic. No Flask imports — every function here is
                  plain Python, testable without a request context.

routes/           Flask Blueprints — thin HTTP glue. Parse the request, call
                  into system/*.py, shape the JSON response. No business logic.
```

Two-layer shape: `system/` holds logic, `routes/` holds HTTP glue — same
pattern used elsewhere (see `fugginnas`).

## Request flow

```
systemd  →  run.py  →  app.py (Flask instance)  →  routes/*.py (Blueprint)
                                                          │
                                                          ▼
                                                    system/*.py (logic)
                                                          │
                                                          ▼
                                              system/init_adapter.py's HOST
                                              (subprocess / file IO seam)
```

## `system/` — business logic (no Flask imports)

| Module | Responsibility | Key names |
|---|---|---|
| `init_adapter.py` | Host + init-system adapters — the seam to the OS | `Result`, `LinuxHost`, `InitAdapter`, `SystemdAdapter`, `OpenRCAdapter`, `NullAdapter`, `detect_init` |
| `auth.py` | Read-only vs admin port enforcement, cross-site write guard, admin login guard + session signing | `is_readonly`, `admin_required`, `csrf_guard`, `login_guard`, `AdminSessionInterface` |
| `netguard.py` | Admin-port client allow-list (checked in `app.make_tagged_app` before Flask) | `parse_allow_nets`, `client_allowed`, `PRIVATE_NETS` |
| `admin_login.py` | Admin password hash + session key in `admin_auth.json`, failed-login throttle | `set_password`, `verify`, `secret_key`, `too_many_failures` |
| `db.py` | Uptime ledger + SQLite history (service_events, metrics, gain_changes, dataflow_events) | `record_gain_change`, `get_gain_changes`, `fold_uptime`, `_query_events`, `init_db`, `record_service_event`, `record_metrics`, `get_uptime_bars`, `get_service_uptime_pct`, `get_metrics_history`, `get_service_uptime_str`, `get_docker_uptime_str` |
| `config_io.py` | Feeder config table + per-format read/write adapters | `FEEDER_CONFIGS`, `read_flat_ini`/`write_flat_ini`, `read_shell_vars`/`write_shell_vars`, `read_piaware_config`, `read_docker_env`, `CONFIG_ADAPTERS`, `get_feeder_settings`, `set_feeder_settings`, `load_config`, `get_config_map`, `save_feeders` |
| `services.py` | Thin status/action wrappers over `INIT`/docker | `systemd_status`, `docker_status`, `service_action` |
| `feeders.py` | Feeder health composition | `FeederHealth`, `feeder_status`, `probe`, `readsb_metrics`, `_dispatch_by_kind` |
| `dataflow.py` | Is each feeder actually sending data? Per-feeder status sources, the 5-min no-data timer, `dataflow_events` | `observe`, `update` (poller), `current` (routes), `last_seen`, `STALE_AFTER_S` |
| `apply_guard.py` | Verify-or-rollback for manual config saves; one-click revert from `.adsb-monitor.bak` | `snapshot`, `restart_and_verify`, `run_check`, `managed_configs`, `list_backups`, `revert` |
| `changes.py` | The "what changed" feed's own events: restarts (start marker moved), config check outcomes, finished stack updates | `detect_restarts`, `record_stack_updates`, `record` |
| `privileged.py` | The one gateway for root actions: validated verbs (systemctl, write, rm, mkdir, piaware-config, docker-inspect/recreate/logs, stack-update, restore-graphs); in-process as root, via `sudo helper.py` as the service user | `dispatch`, `validate_content`, `writable_paths`, `main` |
| `sdr_detect.py` | Airspy model detection — no dependency on settings or the presence guard | `MINI_IDS`, `R2_IDS`, `detect_airspy_model` |
| `sdr_settings.py` | Airspy/receiver/per-band SDR settings parse+write, live hint | `parse_airspy_options` (effective values: G/M flags honoured)/`write_airspy_options` (validates; `-m` R2-only), `set_airspy_gain`, `airspy_live_stats`, `parse_receiver_options`/`write_receiver_options`, `parse_sdr1090`/`write_sdr1090`, `parse_sdr978`/`write_sdr978`, `airspy_live_hint` (imports `sdr_detect`) |
| `sdr_presence.py` | SDR presence guard — stop/resume decoders on stick un/replug | `enforce_sdr_presence`, `_enforce_sdr`, `_rtl_present`, `_airspy_present` (imports `sdr_settings` for `_opt_in_receiver`, `sdr_detect` for `detect_airspy_model`) |
| `stats.py` | Airspy signal analysis, system metrics, readsb/band stats | `get_airspy_stats`, `gain_recommendation`, `get_system_metrics`, `get_readsb_deep_stats`, `get_band_stats` |
| `versions.py` | Installed-vs-latest version checking, self-contained cache | `VERSION_SOURCES`, `refresh_versions`, `get_versions`, `invalidate_cache` |
| `logstream.py` | SSE log-follow framing (journalctl / docker logs) | `_sse`, `_journalctl`, `_log_command`, `stream_logs` |
| `autotune.py` | Airspy gain auto-tune — strong-signal % from `rssi_buckets`, dead band, verify + rollback; state persisted to `autotune_state.json` | `autotune_step`, `decide`, `strong_pct`, `load_config`/`save_config`, `snapshot` (imports `sdr_settings`, `db`, `services`) |
| `notify.py` | ntfy phone alerts for down / no-data / recovered services; announced problems kept in `ntfy_state.json` | `notify_step`, `update_settings`, `public_settings`, `send_test` |
| `stack_update.py` | Dashboard-triggered stack updates — upstream installer in a transient systemd unit, one at a time | `COMPONENTS`, `start_update`, `status`, `component_state`, `unit_name` |
| `poll.py` | Background poller — records status + metrics every 30s, runs auto-tune | `background_poll` |

## `routes/` — Flask Blueprints (thin HTTP glue)

`routes/__init__.py:register_blueprints(app)` registers all eight; `app.py`
calls it once at import time. `GET /` (serves `static/index.html`) stays in
`app.py` since it isn't part of the JSON API.

| Blueprint | Routes |
|---|---|
| `dashboard.py` | `GET /api/alerts` (service down + `data_alerts`), `/api/dataflow/events`, `/api/mode`, `/api/ui-config`, `/api/status` |
| `stats.py` | `GET /api/stats/airspy`, `/readsb`, `/bands`, `/aircraft_types`, `/system`, `/history`, `/uptime/history`, `/uptime/<service>`, `GET /api/timeline` (both ports) |
| `versions.py` | `POST /api/versions/refresh` |
| `settings.py` | `GET`+`POST /api/settings/airspy`, `/receiver`, `/sdr/<band>`, `/feeders`, `/feeder/<key>`; `GET`+`POST /api/settings/ntfy`, `POST /api/settings/ntfy/test`; `GET`+`POST /api/autotune` (GET works on both ports), `GET /api/settings/check/<id>`, `GET /api/config/backups`, `POST /api/config/revert` |
| `services.py` | `POST /api/service/<name>/restart` |
| `stack.py` | `GET /api/stack/updates`; `POST /api/stack/update/<component>`; `GET /api/stack/update/<component>/logs` (all admin-only) |
| `logs.py` | `GET /api/logs/<key>`, `/api/syslog` |
| `backup.py` | `GET /api/backup`, `/backup/graphs`; `POST /api/restore`, `/restore/graphs` |

Read routes work on both ports; write routes carry `@admin_required` and
403 on the read-only port (see **Two ports** in [README.md](README.md)).

## Why `app.py` re-exports everything

The existing test suite (unchanged by the original route-module-split) does
`import app as appmod` and calls `appmod.probe(...)`,
`appmod.Result`, etc. — one file, one flat namespace. Rather than touch
15+ test files, `app.py` re-imports moved names from `system/*.py`
(`from system.db import fold_uptime, ...`), so `appmod.X` still resolves
for anything tests reference. `ruff.toml` carries a scoped
`per-file-ignores` F401 exemption for `app.py` for exactly this reason —
those "unused" imports are the point.

**The shim re-exports only what's still referenced, not everything ever
moved.** The original route-module-split pass re-exported the full contents
of every `system/*.py` module (~100 names) regardless of whether anything
still used them through `app`. A later pass (see docs/route-module-split.md §8)
audited every name against actual `appmod.X`/`app.X` references in
tests/*.py, routes/*.py, and run.py, and deleted the 24 that had gone
dead — e.g. once `routes/settings.py` imports `parse_airspy_options`
straight from `system.sdr_settings`, `app.py` re-exporting it too serves no
one. **A grouped/namespaced shim (e.g. `app.db.fold_uptime` instead of flat
`app.fold_uptime`) was considered and rejected** — since the flat names
can't be removed (tests need them), a namespace layer could only be
*additive*, widening the interface rather than shrinking it. Deleting dead
names is a real deepening; adding a parallel access path is not.

**The one sharp edge:** `HOST`, `INIT`, and `DB_FILE` are monkeypatched by
*reassignment* in `tests/conftest.py` (`appmod.HOST = fake`). They're
defined in `app.py` and stay there — never moved into `system/init_adapter.py`
or `system/db.py` — because a plain `from system.x import HOST` would give
each importing module its own independent binding that the monkeypatch
can't reach. Instead, every `system/*.py`/`routes/*.py` module that needs
them does `import app` (the module, not the names) and dereferences
`app.HOST` / `app.INIT` / `app.DB_FILE` at the call site, so a test
reassigning `appmod.HOST` is immediately visible everywhere.

## Why `run.py` exists instead of `python app.py`

`system/*.py` modules do `import app` (see above), which requires `app.py`
to always be imported as the module `app` — never executed directly as
`__main__`. Running `app.py` directly makes Python execute it twice, once
as `__main__` and again as `app` when those imports fire mid-script,
colliding with itself (`ImportError: cannot import name 'X' from partially
initialized module`). `run.py` is the only file systemd/CLI should ever
invoke: it does a normal `import app`, then calls `app.init_db()`,
`app.background_poll`, `app.refresh_versions`, and `app.run_server(port)`.
`app.py` itself has no `if __name__ == '__main__':` block.

## Two-port tagging

`app.py` defines `_request_port` (a `threading.local()`), mutated per
request by `make_tagged_app(port)` (a WSGI wrapper), and reads it back via
`system/auth.py:is_readonly()`. Two `ThreadedWSGIServer`s run the same
Flask app — one per port — so a single process serves both the full-access
admin port and the read-only port.

On the admin port, `login_guard` (a `before_request` hook, after `csrf_guard`)
requires a session with `admin: True` for everything except `/login`,
`/api/login`, `/api/login/status`, `/static/js/login.js` and `/static/vendor/`; API calls get a 401,
pages a redirect to `/login`. The session cookie is signed with the key stored
in `admin_auth.json` (`AdminSessionInterface`), so with no password set there
is no key, no session can exist, and the port stays locked. Routes:
`routes/login.py`. The read-only port skips the login entirely.

## Feeder data flow

A unit can be `active` while its upload is stalled, so `system/dataflow.py`
asks each feeder's own status source whether data is moving: the readsb feed
clients' upload connector in `/run/<key>/stats.prom`, FR24's `monitor.json`,
piaware's `/run/piaware/status.json`, the newest connect/disconnect/stats line in
an mlat-client's journal, readsb's decoded-message count, and Docker health
checks. The poller calls `update()` every 30 s, which keeps one in-memory
timer per feeder: `pending` while data has been missing for less than
`STALE_AFTER_S` (5 min), then `stale`, which `/api/alerts` returns as a
`data_alert` and the card shows as an amber "no data" badge. A reading that
can't be taken (`unknown`) neither starts nor clears the timer. ok <-> stale
changes are stored in `dataflow_events` (10-year retention). Routes read the
poller's latest result through `current()`. `observe_mlat()` adds an MLAT tag
(display only) to feeders whose MLAT client has no card: piaware's built-in
MLAT, and `adsbfi-mlat` next to `adsbfi-feed`.

## Front end

`static/index.html` is markup only. Styles are in `static/app.css`; scripts are
classic (non-module) files in `static/js/`, loaded in order and sharing one
global scope: `core.js` (fetch wrapper, `esc()`, theme, sidebar, sparklines),
`status.js` (status cards and metrics), `settings.js` (settings view),
`logs.js` (log modal), `timeline.js` (Timeline view: small-multiple SVG chart,
crosshair, table view, changes feed), `init.js` (event wiring and startup).

There are no inline scripts or `on*=` handlers. An element names its action with
`data-click="name"` / `data-change="name"` plus `data-*` arguments, and
`init.js` dispatches from one document-level listener through the
`CLICK_ACTIONS` / `CHANGE_ACTIONS` tables; markup built from templates uses the
same attributes. Server-provided strings go through `esc()` before they reach
`innerHTML`. HTML responses carry a Content-Security-Policy
(`app.CONTENT_SECURITY_POLICY`) with `script-src 'self'`, so injected markup
can't run script. `tests/test_frontend_static.py` fails if an inline handler
comes back or an action has no handler.

## Deployment

`install.sh`/`update.sh` (monitor-only) and `installer/install-stack.sh`/
`installer/update-stack.sh` (full SDR stack) all copy `app.py`, `run.py`,
`system/`, and `routes/` into `/opt/adsb-monitor`, and point the generated
systemd unit's `ExecStart` at `run.py`. All `.sh` scripts in this repo are
tracked as executable in git (`100755`) — no manual `chmod +x` needed after
a fresh clone.

## Testing

The original test suite is untouched by the route-module-split (Option A in
[docs/route-module-split.md](docs/route-module-split.md) §5): every one of those tests
does `import app as appmod` and exercises functions through that flat
namespace, using `tests/fakes.py`'s `FakeHost` swapped in via the
`fake_host`/`ledger_db` fixtures in `conftest.py`. New test files added while
deepening individual modules (e.g. `test_poll.py`) import directly from the
owning `system/*.py` module instead — there's no need to keep growing
`app.py`'s re-export shim for code that never needs `appmod`-style
compatibility in the first place. Run with:

```bash
pytest -q       # tests/ has both styles; see above
ruff check .    # lint
```

There is currently no test that subprocesses `run.py` itself (i.e. nothing
catches an entry-point-level regression like the `__main__`/`import app`
circular import bug found during the first real deploy of this refactor —
see docs/route-module-split.md §10). Worth adding if this class of bug recurs.
