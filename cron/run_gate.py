"""Optional external gate for cron jobs.

Disabled unless ``HERMES_CRON_GATE_URL`` is set.  When enabled, an external
service (a) supplies opaque ``tags`` stored on each job at creation, (b) is
asked before each run whether the job may run (a skipped run delivers a note
instead), and (c) is told after each run finishes.

Wire protocol: POST JSON to the gate URL; responses are
``{"ok": true, "data": {...}}``.  Any transport, HTTP, JSON, or ``ok: false``
failure counts as a gate failure.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 10
_UNREACHABLE_NOTE = "Skipped: couldn't check whether this job may run right now, so it didn't run."


class GateError(Exception):
    """The gate could not be reached or rejected the request."""


@dataclass
class GateDecision:
    run: bool
    note: str = ""


def enabled() -> bool:
    return bool(os.getenv("HERMES_CRON_GATE_URL", "").strip())


def _post(payload: Dict[str, Any]) -> Dict[str, Any]:
    """POST ``payload`` to the gate and return ``data``; raise GateError on any failure."""
    url = os.getenv("HERMES_CRON_GATE_URL", "").strip()
    try:
        headers = {"Content-Type": "application/json"}
        bearer_env = os.getenv("HERMES_CRON_GATE_BEARER_ENV", "").strip()
        if bearer_env:
            headers["Authorization"] = f"Bearer {os.getenv(bearer_env, '')}"
        headers.update(json.loads(os.getenv("HERMES_CRON_GATE_HEADERS") or "{}"))
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as resp:
            if getattr(resp, "status", 200) != 200:
                raise GateError(f"gate returned HTTP {resp.status}")
            body = json.loads(resp.read().decode("utf-8"))
        if not isinstance(body, dict) or body.get("ok") is not True:
            raise GateError("gate returned ok=false")
        data = body.get("data")
        return data if isinstance(data, dict) else {}
    except GateError:
        raise
    except Exception as exc:
        raise GateError(f"gate request failed: {exc}") from exc


def create_tags() -> Dict[str, Any]:
    tags = _post({"phase": "create"}).get("tags")
    if not isinstance(tags, dict):
        raise GateError("gate returned no tags")
    return tags


def before_run(job: Dict[str, Any]) -> GateDecision:
    try:
        data = _post({
            "phase": "start",
            "job_id": job.get("id"),
            "job_name": job.get("name"),
            "tags": job.get("tags", {}),
        })
        return GateDecision(bool(data.get("run")), str(data.get("note") or ""))
    except GateError as exc:
        logger.warning("Cron gate start failed for job %s: %s", job.get("id"), exc)
        return GateDecision(False, _UNREACHABLE_NOTE)


def after_run(job: Dict[str, Any]) -> None:
    try:
        _post({"phase": "end", "job_id": job.get("id")})
    except GateError as exc:
        logger.warning("Cron gate end failed for job %s: %s", job.get("id"), exc)
