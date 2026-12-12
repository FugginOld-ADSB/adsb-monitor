"""Background poller.

A daemon thread (started in run.py) that runs forever: every 30s it records
each service's status into the events ledger, checks each feeder's data flow
(system/dataflow.py), samples readsb metrics and the Airspy's signal into the
metrics table, records restarts and finished stack updates (system/changes.py), and runs the Airspy gain auto-tune (system/autotune.py,
a no-op unless enabled), and sends ntfy alerts (system/notify.py). This is what populates the uptime history and
sparklines over time, independent of whether anyone has the dashboard open.

Deepened into three parts so the orchestration itself is testable, not just
each step in isolation (see ARCHITECTURE.md's background-poller candidate):
  - the three real steps (SDR presence, feeder status recording, metrics
    sampling) are plain zero-arg callables — no class hierarchy, since
    nothing ever swaps in a different *kind* of step, only a different HOST
    underneath one (which FakeHost already covers);
  - `_poll_once(steps)` runs a list of steps once, isolating each step's
    failure from the others, and reports how many failed;
  - `background_poll(steps, sleep_fn)` is the thin infinite driver — steps
    and the sleep function are both injectable, so a test can hand it a
    `sleep_fn` that raises after N calls to end the loop on command and
    assert the exact backoff sequence it was called with.

All three steps are treated uniformly for backoff purposes: previously SDR
presence and per-feeder failures were silently swallowed and never affected
backoff (only `load_config()`/metrics failures did) — that was an inconsistency,
not a deliberate design, so this now backs off on any step failing.
"""
from __future__ import annotations

import time
from typing import Callable, NoReturn

from system.autotune import autotune_step, signal_sample
from system import changes, dataflow
from system.config_io import load_config
from system.db import record_metrics, record_service_event
from system.feeders import feeder_status, readsb_metrics
from system.notify import notify_step
from system.sdr_presence import enforce_sdr_presence

Step = Callable[[], None]


def _enforce_sdr_presence_step() -> None:
    enforce_sdr_presence()

def _record_feeder_statuses_step() -> None:
    """Record every feeder's status. One feeder failing doesn't stop the
    others from being recorded, but is still surfaced once so the poller
    backs off like any other step failure."""
    any_failed = False
    for f in load_config():
        try:
            status, _ = feeder_status(f)
            record_service_event(f['key'], status)
        except Exception:
            any_failed = True
    if any_failed:
        raise RuntimeError('one or more feeders failed to record status')

def _check_dataflow_step() -> None:
    """Advance each feeder's data-flow timer (system/dataflow.py); one feeder's
    failure doesn't stop the others."""
    any_failed = False
    feeders = load_config()
    configured = {f['key'] for f in feeders}
    for f in feeders:
        try:
            dataflow.update(f, configured=configured)
        except Exception:
            any_failed = True
    if any_failed:
        raise RuntimeError('one or more feeders failed the data-flow check')

def _sample_metrics_step() -> None:
    m = readsb_metrics()
    record_metrics(m['aircraft'], m['msg_rate'], m['max_range_nm'], signal_sample())

def _record_changes_step() -> None:
    """Restarts and finished stack updates for the "what changed" feed (system/changes.py)."""
    changes.detect_restarts(load_config())
    changes.record_stack_updates()

def _notify_step() -> None:
    """Phone alerts (system/notify.py); a no-op until `run.py set-ntfy` is used."""
    notify_step()

def _autotune_step() -> None:
    autotune_step()

def _default_steps() -> list[Step]:
    return [_enforce_sdr_presence_step, _record_feeder_statuses_step, _check_dataflow_step,
            _sample_metrics_step, _record_changes_step, _autotune_step, _notify_step]

def _poll_once(steps: list[Step]) -> int:
    """Run each step once, isolating failures from each other.

    Returns how many steps raised.
    """
    error_count = 0
    for step in steps:
        try:
            step()
        except Exception:
            error_count += 1
    return error_count

def _backoff_seconds(error_count: int) -> int:
    """30s normal, doubling per consecutive bad cycle, capped at 5min."""
    return int(min(30 * (2 ** min(error_count, 4)), 300))

def background_poll(steps: list[Step] | None = None,
                     sleep_fn: Callable[[float], None] = time.sleep) -> NoReturn:
    """Record service states and metrics to SQLite every 30s (real steps by default)."""
    if steps is None:
        steps = _default_steps()
    consecutive_errors = 0
    while True:
        consecutive_errors = consecutive_errors + 1 if _poll_once(steps) else 0
        sleep_fn(_backoff_seconds(consecutive_errors))
