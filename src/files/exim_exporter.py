#!/usr/bin/env python3
# Copyright 2026 Tony Meyer
# See LICENSE file for licensing details.

"""Tiny Prometheus exporter for Exim queue and health metrics.

Deliberately dependency-free (Python standard library only) so it can
be dropped onto any machine the charm manages. Listens on localhost
only; the grafana-agent subordinate on the same machine scrapes it.

Exposed metrics:
  exim_up                        1 if the exim4 systemd unit is active
  exim_queue_length              messages in the queue
  exim_queue_frozen              frozen messages in the queue
  exim_queue_oldest_age_seconds  age of the oldest queued message
  exim_paniclog_bytes            size of the paniclog (should be 0!)
"""

import os
import re
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

LISTEN = ("127.0.0.1", 9636)
EXIM = "/usr/sbin/exim4"
PANICLOG = "/var/log/exim4/paniclog"
CACHE_TTL = 30  # seconds; avoids hammering exim -bp on scrape storms

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
# exim -bp first lines look like: " 25m  1.2K 1a2B3c-D4e5F6-7g <from@example.com>"
_QUEUE_LINE = re.compile(r"^\s*(\d+[smhdw])\s+\S+\s+\S+")

_cache = {"at": 0.0, "text": ""}


def _queue_metrics() -> tuple[int, int, int]:
    """Return (length, frozen, oldest age in seconds) from exim -bp."""
    out = subprocess.run([EXIM, "-bp"], capture_output=True, text=True, timeout=120).stdout
    length = frozen = oldest = 0
    for line in out.splitlines():
        if "*** frozen ***" in line:
            frozen += 1
        match = _QUEUE_LINE.match(line)
        if match:
            length += 1
            age_text = match.group(1)
            age = int(age_text[:-1]) * _UNITS[age_text[-1]]
            oldest = max(oldest, age)
    return length, frozen, oldest


def _exim_up() -> int:
    result = subprocess.run(["systemctl", "is-active", "--quiet", "exim4"], timeout=30)
    return 1 if result.returncode == 0 else 0


def _paniclog_bytes() -> int:
    try:
        return os.path.getsize(PANICLOG)
    except OSError:
        return 0


def collect() -> str:
    """Collect all metrics in Prometheus text exposition format."""
    now = time.monotonic()
    if now - _cache["at"] < CACHE_TTL and _cache["text"]:
        return _cache["text"]
    lines = []

    def metric(name: str, mtype: str, help_text: str, value: float) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {mtype}")
        lines.append(f"{name} {value}")

    try:
        length, frozen, oldest = _queue_metrics()
        metric("exim_queue_length", "gauge", "Messages in the Exim queue.", length)
        metric("exim_queue_frozen", "gauge", "Frozen messages in the Exim queue.", frozen)
        metric(
            "exim_queue_oldest_age_seconds",
            "gauge",
            "Age of the oldest message in the queue.",
            oldest,
        )
    except Exception:  # noqa: BLE001 - never let one metric kill the scrape
        pass
    metric("exim_up", "gauge", "Whether the exim4 service is active.", _exim_up())
    metric("exim_paniclog_bytes", "gauge", "Size of the Exim paniclog.", _paniclog_bytes())
    text = "\n".join(lines) + "\n"
    _cache.update(at=now, text=text)
    return text


class Handler(BaseHTTPRequestHandler):
    """Serve /metrics."""

    def do_GET(self):  # noqa: N802 - http.server API
        """Handle a scrape."""
        if self.path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return
        body = collect().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib API
        """Silence per-request stderr noise."""


if __name__ == "__main__":
    HTTPServer(LISTEN, Handler).serve_forever()
