"""R27: in-process Prometheus text exposition for the external boundary.

A metrics endpoint is usually the one place where an exporter earns its keep, so
this module is deliberately small: counters, one latency histogram and the
retention gauges, rendered in the Prometheus text format with no third-party
client library (``prometheus_client`` is not a dependency of this runtime).

What it measures, and why each one earns a label:

* ``niblit_external_calls_total`` — calls that reached the capability facade,
  by surface (``rest`` or ``mcp``), tool and outcome. Counts are dispatch-level:
  a rejected bearer token never reaches the facade and so is not a call.
* ``niblit_external_call_duration_seconds`` — the governed dispatcher's latency,
  same labels. Because a refused call still takes the facade, refusals are
  observed too; that is what makes "how long do denials take" answerable.
* ``niblit_external_refusals_total`` — governance refusals (denied, rejected,
  unavailable, approval-gated, conflict) by tool and reason code. An execution
  failure is an error, not a refusal.
* ``niblit_external_rate_limit_hits_total`` — ``429`` responses by window and
  principal, counted where the refusal is raised.
* retention counters and gauges — passes, last success, time since the last
  pass, rows removed per table, bytes reclaimed by ``VACUUM`` and vacuum skips
  by reason.

Labels come from configuration (tool names, principal ids) or from a bounded
enumeration; anything else is folded into ``other`` so a caller cannot create
unbounded series by inventing tool names or reason codes. ``surface`` is derived
from the gateway's ``X-Niblit-Client`` header and is advisory only: it labels a
metric, it never authorises anything.
"""

from __future__ import annotations

import threading
import time
from typing import Any

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
CONTRACT = "niblit.external-metrics/1"

# A scrape interval's worth of resolution up to five minutes, which is where
# governed dispatches actually land. Beyond that the tail is better answered by
# the call audit than by a histogram bucket.
BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)

# Distinct values kept per label before the rest fold into "other". Tool names
# and principal ids are configuration-sized; reason codes grow with code
# changes, not with traffic.
MAX_LABEL_VALUES = 200

_LOCK = threading.Lock()
_CALLS: dict[tuple[str, str, str], float] = {}
_DURATIONS: dict[tuple[str, str, str], list[float]] = {}
_REFUSALS: dict[tuple[str, str], float] = {}
_LIMIT_HITS: dict[tuple[str, str], float] = {}
_RETENTION: dict[str, Any] = {
    "runs": 0, "last_at": 0.0, "last_seconds": 0.0, "errors": 0,
}
_ROWS: dict[tuple[str, str], float] = {}
_RECLAIMED: dict[str, float] = {}
_VACUUM_SKIPS: dict[tuple[str, str], float] = {}
_LABEL_VALUES: dict[str, set[str]] = {}


def _bounded(kind: str, value: Any) -> str:
    """A label value that cannot grow the series count without limit."""
    text = str(value or "").strip() or "unknown"
    if len(text) > 64:
        text = text[:64]
    known = _LABEL_VALUES.setdefault(kind, set())
    if text in known:
        return text
    if len(known) >= MAX_LABEL_VALUES:
        return "other"
    known.add(text)
    return text


def _number(value: Any) -> str:
    """A sample value without scientific notation.

    ``%g`` would print a Unix timestamp as ``1.79596e+09``, which parses but
    loses the tens of seconds a staleness alert depends on, and rounds byte
    counters. Integral values print as integers; the rest keep 15 digits.
    """
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.15g}"


def _escape(value: str) -> str:
    return (value.replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n"))


def _labels(**pairs: str) -> str:
    if not pairs:
        return ""
    body = ",".join(f'{name}="{_escape(value)}"' for name, value in pairs.items())
    return "{" + body + "}"


def reset() -> None:
    """Drop every series. Tests use this; a process never needs to."""
    with _LOCK:
        _CALLS.clear()
        _DURATIONS.clear()
        _REFUSALS.clear()
        _LIMIT_HITS.clear()
        _RETENTION.update({"runs": 0, "last_at": 0.0, "last_seconds": 0.0,
                           "errors": 0})
        _ROWS.clear()
        _RECLAIMED.clear()
        _VACUUM_SKIPS.clear()
        _LABEL_VALUES.clear()


def record_call(surface: str, tool: str, status: str, seconds: float) -> None:
    """Count one dispatched call and observe its latency."""
    key = (_bounded("surface", surface), _bounded("tool", tool),
           _bounded("status", status))
    with _LOCK:
        _CALLS[key] = _CALLS.get(key, 0.0) + 1.0
        series = _DURATIONS.setdefault(key, [0.0] * (len(BUCKETS) + 3))
        for index, edge in enumerate(BUCKETS):
            if seconds <= edge:
                series[index] += 1.0  # the exact bucket; render sums them
                break
        else:
            series[len(BUCKETS)] += 1.0  # slower than the last edge
        series[len(BUCKETS) + 1] += seconds  # sum
        series[len(BUCKETS) + 2] += 1.0  # count


def record_refusal(tool: str, code: str) -> None:
    """Count a governance refusal, i.e. a call the facade answered with no."""
    key = (_bounded("tool", tool), _bounded("code", code))
    with _LOCK:
        _REFUSALS[key] = _REFUSALS.get(key, 0.0) + 1.0


def record_limit_hit(window: str, principal: str) -> None:
    """Count a 429 raised by the rate limiter or the quota."""
    key = (_bounded("window", window), _bounded("principal", principal))
    with _LOCK:
        _LIMIT_HITS[key] = _LIMIT_HITS.get(key, 0.0) + 1.0


def record_retention(result: dict[str, Any], seconds: float) -> None:
    """Fold one completed retention pass into the retention series."""
    counts = result.get("counts") or {}
    errors = result.get("errors") or {}
    vacuum = result.get("vacuum") or {}
    with _LOCK:
        _RETENTION["runs"] += 1
        _RETENTION["last_at"] = float(result.get("at") or time.time())
        _RETENTION["last_seconds"] = max(0.0, float(seconds))
        _RETENTION["errors"] += len(errors)
        for store, tables in counts.items():
            for table, removed in (tables or {}).items():
                if int(removed or 0) <= 0:
                    continue
                key = (_bounded("store", store), _bounded("table", table))
                _ROWS[key] = _ROWS.get(key, 0.0) + float(removed)
        for store, info in vacuum.items():
            info = info or {}
            name = _bounded("store", store)
            if info.get("vacuumed"):
                _RECLAIMED[name] = (_RECLAIMED.get(name, 0.0)
                                    + float(info.get("reclaimed_bytes") or 0))
            else:
                reason = _bounded("reason", info.get("reason") or "unknown")
                key = (name, reason)
                _VACUUM_SKIPS[key] = _VACUUM_SKIPS.get(key, 0.0) + 1.0


def _metric(lines: list[str], name: str, kind: str, help_text: str) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {kind}")


def render() -> str:
    """The whole exposition, deterministic in ordering and label sets."""
    with _LOCK:
        calls = dict(_CALLS)
        durations = {key: list(value) for key, value in _DURATIONS.items()}
        refusals = dict(_REFUSALS)
        limit_hits = dict(_LIMIT_HITS)
        retention = dict(_RETENTION)
        rows = dict(_ROWS)
        reclaimed = dict(_RECLAIMED)
        skips = dict(_VACUUM_SKIPS)

    lines: list[str] = []
    _metric(lines, "niblit_external_calls_total", "counter",
            "External calls that reached the capability facade, by surface, tool and outcome.")
    for (surface, tool, status), value in sorted(calls.items()):
        lines.append("niblit_external_calls_total"
                     + _labels(surface=surface, tool=tool, status=status)
                     + f" {_number(value)}")

    _metric(lines, "niblit_external_call_duration_seconds", "histogram",
            "Latency of the governed dispatcher for external calls.")
    for (surface, tool, status), series in sorted(durations.items()):
        labels = _labels(surface=surface, tool=tool, status=status)
        cumulative = 0.0
        for index, edge in enumerate(BUCKETS):
            cumulative += series[index]
            lines.append("niblit_external_call_duration_seconds_bucket"
                         + _labels(surface=surface, tool=tool, status=status,
                                   le=f"{edge:g}")
                         + f" {cumulative:g}")
        cumulative += series[len(BUCKETS)]
        lines.append("niblit_external_call_duration_seconds_bucket"
                     + _labels(surface=surface, tool=tool, status=status, le="+Inf")
                     + f" {cumulative:g}")
        lines.append("niblit_external_call_duration_seconds_sum" + labels
                     + f" {series[len(BUCKETS) + 1]:g}")
        lines.append("niblit_external_call_duration_seconds_count" + labels
                     + f" {series[len(BUCKETS) + 2]:g}")

    _metric(lines, "niblit_external_refusals_total", "counter",
            "Governance refusals before dispatch, by tool and reason code.")
    for (tool, code), value in sorted(refusals.items()):
        lines.append("niblit_external_refusals_total"
                     + _labels(tool=tool, code=code) + f" {_number(value)}")

    _metric(lines, "niblit_external_rate_limit_hits_total", "counter",
            "429 refusals from the minute window or the daily quota.")
    for (window, principal), value in sorted(limit_hits.items()):
        lines.append("niblit_external_rate_limit_hits_total"
                     + _labels(window=window, principal=principal) + f" {_number(value)}")

    _metric(lines, "niblit_external_retention_runs_total", "counter",
            "Completed retention passes since this process started.")
    lines.append(f"niblit_external_retention_runs_total {_number(retention['runs'])}")
    _metric(lines, "niblit_external_retention_errors_total", "counter",
            "Retention stores that failed to prune, summed over passes.")
    lines.append(f"niblit_external_retention_errors_total {_number(retention['errors'])}")
    _metric(lines, "niblit_external_retention_last_run_timestamp_seconds", "gauge",
            "Unix time of the most recent completed retention pass.")
    lines.append("niblit_external_retention_last_run_timestamp_seconds "
                 f"{_number(retention['last_at'])}")
    _metric(lines, "niblit_external_retention_last_duration_seconds", "gauge",
            "Wall-clock duration of the most recent retention pass.")
    lines.append("niblit_external_retention_last_duration_seconds "
                 f"{_number(retention['last_seconds'])}")

    _metric(lines, "niblit_external_retention_rows_deleted_total", "counter",
            "Rows removed by retention, by store and table.")
    for (store, table), value in sorted(rows.items()):
        lines.append("niblit_external_retention_rows_deleted_total"
                     + _labels(store=store, table=table) + f" {_number(value)}")

    _metric(lines, "niblit_external_retention_vacuum_reclaimed_bytes_total",
            "counter", "Bytes returned to the filesystem by VACUUM, by store.")
    for store, value in sorted(reclaimed.items()):
        lines.append("niblit_external_retention_vacuum_reclaimed_bytes_total"
                     + _labels(store=store) + f" {_number(value)}")

    _metric(lines, "niblit_external_retention_vacuum_skipped_total", "counter",
            "Retention passes that skipped VACUUM, by store and reason.")
    for (store, reason), value in sorted(skips.items()):
        lines.append("niblit_external_retention_vacuum_skipped_total"
                     + _labels(store=store, reason=reason) + f" {_number(value)}")

    return "\n".join(lines) + "\n"
