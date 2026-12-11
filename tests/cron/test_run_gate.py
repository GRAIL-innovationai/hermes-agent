"""Tests for the optional cron run gate (HERMES_CRON_GATE_URL)."""

import json
from unittest.mock import MagicMock, patch

import pytest

from cron import run_gate
from cron.jobs import create_job, load_jobs, get_job
from tools.cronjob_tools import cronjob


class _Resp:
    def __init__(self, body, status=200):
        self._body = json.dumps(body).encode()
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture(autouse=True)
def _cron_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")
    monkeypatch.delenv("HERMES_CRON_GATE_URL", raising=False)


@pytest.fixture
def gate_env(monkeypatch):
    monkeypatch.setenv("HERMES_CRON_GATE_URL", "http://gate.test/cron")
    monkeypatch.setenv("HERMES_CRON_GATE_BEARER_ENV", "GATE_TOKEN")
    monkeypatch.setenv("GATE_TOKEN", "s3cret")
    monkeypatch.setenv("HERMES_CRON_GATE_HEADERS", '{"X-Extra": "1"}')


def _tick(job_run=(True, "out", "hello", None), deliver=None, real_due=False):
    """Run tick() against the real jobs file with run/deliver stubbed.

    ``real_due=True`` uses the real due-job selection (enabled + next_run_at passed) instead of every job.
    """
    from cron import scheduler
    from cron.jobs import get_due_jobs

    run = MagicMock(return_value=job_run)
    dlv = deliver or MagicMock(return_value=None)
    with patch("cron.scheduler.get_due_jobs", side_effect=get_due_jobs if real_due else (lambda: load_jobs())), \
         patch("cron.scheduler.run_job", run), \
         patch("cron.scheduler._deliver_result", dlv), \
         patch("cron.scheduler.save_job_output", return_value="/tmp/o.md"):
        scheduler.tick(verbose=False)
    return run, dlv


def test_disabled_without_env():
    assert run_gate.enabled() is False


def test_disabled_runs_job_without_gate_calls():
    job = create_job(prompt="p", schedule="every 1h")
    from cron.jobs import update_job
    update_job(job["id"], {"next_run_at": "2020-01-01T00:00:00+00:00"})
    with patch("cron.run_gate.before_run") as before, patch("cron.run_gate.after_run") as after:
        run, _ = _tick()
    assert run.call_count == 1
    before.assert_not_called()
    after.assert_not_called()
    assert get_job(job["id"])["last_status"] == "ok"


def test_create_tags_returns_router_tags(gate_env):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["body"] = json.loads(req.data)
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        return _Resp({"ok": True, "data": {"tags": {"account": "sandbox:123"}}})

    with patch("urllib.request.urlopen", fake_urlopen):
        assert run_gate.create_tags() == {"account": "sandbox:123"}
    assert seen["body"] == {"phase": "create"}
    assert seen["headers"]["authorization"] == "Bearer s3cret"
    assert seen["headers"]["x-extra"] == "1"


def test_create_fails_closed(gate_env):
    with patch("urllib.request.urlopen", side_effect=OSError("down")):
        with pytest.raises(run_gate.GateError):
            run_gate.create_tags()
        out = json.loads(cronjob(action="create", prompt="p", schedule="every 1h"))
    assert out["success"] is False
    assert "wasn't created" in out["error"]
    assert out["error"] == "Couldn't check which account this channel is on, so the job wasn't created."
    assert load_jobs() == []


def test_create_job_stores_gate_tags(gate_env):
    resp = _Resp({"ok": True, "data": {"tags": {"account": "sandbox:123"}}})
    with patch("urllib.request.urlopen", return_value=resp):
        out = json.loads(cronjob(action="create", prompt="p", schedule="every 1h"))
    assert out["success"] is True
    assert get_job(out["job_id"])["tags"] == {"account": "sandbox:123"}


def test_ok_false_is_failure(gate_env):
    with patch("urllib.request.urlopen", return_value=_Resp({"ok": False, "error": "x"})):
        with pytest.raises(run_gate.GateError):
            run_gate.create_tags()
        assert run_gate.before_run({"id": "j"}).run is False


def _due_job(**kw):
    from cron.jobs import update_job
    job = create_job(prompt="p", **kw)
    update_job(job["id"], {"next_run_at": "2020-01-01T00:00:00+00:00"})
    return job["id"]


def test_skip_delivers_note_and_keeps_schedule(gate_env):
    jid = _due_job(schedule="every 1h", repeat=5)
    before = get_job(jid)
    note = "Skipped: sandbox is active."
    resp = _Resp({"ok": True, "data": {"run": False, "note": note}})
    with patch("urllib.request.urlopen", return_value=resp):
        run, dlv = _tick()
    run.assert_not_called()
    assert dlv.call_args[0][1] == note
    after = get_job(jid)
    assert after["last_status"] == "skipped"
    assert after["repeat"]["completed"] == before["repeat"]["completed"] == 0
    assert after["next_run_at"] > "2021"
    assert after["enabled"] is True


def _gate(run, note="Skipped: x"):
    """A urlopen stand-in: answers the start phase with ``run``/``note``, any other phase ok."""
    def fake(req, timeout=None):
        if json.loads(req.data).get("phase") == "start":
            return _Resp({"ok": True, "data": {"run": run, "note": note}})
        return _Resp({"ok": True, "data": {}})
    return fake


def test_skipped_one_shot_stays_due_notes_once_then_runs_once(gate_env):
    jid = _due_job(schedule="30m")
    due_at = get_job(jid)["next_run_at"]
    with patch("urllib.request.urlopen", _gate(False)):
        run, dlv = _tick(real_due=True)
        assert dlv.call_count == 1 and dlv.call_args[0][1] == "Skipped: x"
        job = get_job(jid)
        assert job["enabled"] is True and job["state"] != "paused"
        assert job["next_run_at"] == due_at and job["last_status"] == "skipped"
        run2, dlv2 = _tick(real_due=True)  # same skip again: nothing new is posted
        assert dlv2.call_count == 0
        assert get_job(jid)["enabled"] is True and get_job(jid)["next_run_at"] == due_at
    run.assert_not_called()
    run2.assert_not_called()
    with patch("urllib.request.urlopen", _gate(True)):
        run3, _ = _tick(real_due=True)
        assert run3.call_count == 1
        assert get_job(jid) is None  # a normal finished one-shot is consumed
        run4, _ = _tick(real_due=True)  # a normal finished one-shot: never runs again
        run4.assert_not_called()


def test_one_shot_survives_the_gate_being_unreachable(gate_env):
    jid = _due_job(schedule="30m")
    with patch("urllib.request.urlopen", side_effect=OSError("down")):
        run, dlv = _tick(real_due=True)
        assert dlv.call_count == 1
        run_b, dlv_b = _tick(real_due=True)
        assert dlv_b.call_count == 0
    run.assert_not_called()
    run_b.assert_not_called()
    assert get_job(jid)["enabled"] is True
    with patch("urllib.request.urlopen", _gate(True)):
        run_c, _ = _tick(real_due=True)
    assert run_c.call_count == 1
    assert get_job(jid) is None


def test_note_gate_skip_reports_change_only():
    from cron.jobs import note_gate_skip
    jid = _due_job(schedule="30m")
    assert note_gate_skip(jid, "a") is True
    assert note_gate_skip(jid, "a") is False
    assert note_gate_skip(jid, "b") is True
    assert note_gate_skip("missing", "a") is False
    job = get_job(jid)
    assert job["last_status"] == "skipped" and job["gate_skip_note"] == "b" and job["enabled"] is True


def test_gate_unreachable_at_start_skips_with_note(gate_env):
    jid = _due_job(schedule="every 1h")
    with patch("urllib.request.urlopen", side_effect=OSError("down")):
        run, dlv = _tick()
    run.assert_not_called()
    assert dlv.call_args[0][1] == "Skipped: couldn't check whether this job may run right now, so it didn't run."
    assert get_job(jid)["last_status"] == "skipped"


def test_run_true_runs_and_calls_end(gate_env):
    jid = _due_job(schedule="every 1h")
    calls = []

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data)
        calls.append(body)
        if body["phase"] == "start":
            return _Resp({"ok": True, "data": {"run": True, "note": ""}})
        return _Resp({"ok": True, "data": {}})

    with patch("urllib.request.urlopen", fake_urlopen):
        run, _ = _tick()
    run.assert_called_once()
    assert [c["phase"] for c in calls] == ["start", "end"]
    assert calls[0]["job_id"] == jid and calls[0]["tags"] == {}
    assert calls[1] == {"phase": "end", "job_id": jid}


def test_after_run_called_in_finally(gate_env):
    _due_job(schedule="every 1h")
    from cron import scheduler
    with patch("cron.run_gate.before_run", return_value=run_gate.GateDecision(True, "")), \
         patch("cron.run_gate.after_run") as after, \
         patch("cron.scheduler.get_due_jobs", side_effect=lambda: load_jobs()), \
         patch("cron.scheduler.run_job", side_effect=RuntimeError("boom")):
        scheduler.tick(verbose=False)
    after.assert_called_once()


def test_after_run_swallows_errors(gate_env):
    with patch("urllib.request.urlopen", side_effect=OSError("down")):
        run_gate.after_run({"id": "j"})  # must not raise
