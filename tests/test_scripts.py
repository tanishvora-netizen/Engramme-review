import subprocess
import threading

import pytest
from harness_lib.scenarios import Context, Run

from app.model import PERMANENT
from scripts import crash_stress as crash_stress_module
from scripts.crash_stress import ComposeControl, crash_stress
from scripts.loadtest import verdict


def load_results(windows: dict[str, int], backfill: bool = True) -> dict:
    out = {
        "main": {"events": 1000, "seconds": 1.0, "converged": True, "converged_s": 1.0, "deadline_s": 20.0},
        "recall_sampler": {"phases": {name: {"n": n, "p95_ms": 50.0} for name, n in windows.items()}, "errors": 0},
        "writes": {"n_errors": 0},
    }
    if backfill:
        out["backfill"] = {"events": 1000, "seconds": 1.0, "live_p95_s": 1.0, "converged": True, "converged_s": 1.0,
                           "deadline_s": 20.0}
    return out


def floor_line(out: str, text: str) -> str:
    [line] = [line for line in out.splitlines() if text in line]
    return line


def test_load_verdict_names_the_windows_it_does_not_gate(capsys):
    windows = {"main ingest": 500, "main drain": 5, "backfill": 500, "whole run": 1005}
    assert verdict(load_results(windows))
    line = floor_line(capsys.readouterr().out, "main drain (not gated, n=5)")
    assert "FAIL" not in line and "PASS" not in line


@pytest.mark.parametrize("window", ["main ingest", "backfill"])
def test_load_verdict_fails_when_a_send_window_is_not_gated(capsys, window):
    windows = {"main ingest": 500, "main drain": 500, "backfill": 500, "whole run": 1500} | {window: 5}
    assert not verdict(load_results(windows))
    assert "FAIL" in floor_line(capsys.readouterr().out, f"{window} (not gated, n=5)")


def test_load_verdict_fails_when_main_ingest_has_no_recall_samples(capsys):
    assert not verdict(load_results({"main drain": 500, "whole run": 500}, backfill=False))
    assert "FAIL" in floor_line(capsys.readouterr().out, "main ingest (not gated, n=0)")


@pytest.mark.parametrize("p95_s,passed", [(4.9, True), (5.1, False)])
def test_load_verdict_gates_live_probes_sent_during_the_main_ingest(capsys, p95_s, passed):
    results = load_results({"main ingest": 500, "backfill": 500, "whole run": 1000})
    results["main"]["live_probes"] = {"p95_s": p95_s}
    assert verdict(results) is passed
    line = floor_line(capsys.readouterr().out, "live events recallable during the main ingest")
    assert ("PASS" if passed else "FAIL") in line


@pytest.mark.parametrize("rate,mark,passed", [(None, "FAIL", False), (200.0, "SKIP", True)])
def test_load_verdict_gates_ingest_only_when_the_run_is_not_paced(capsys, rate, mark, passed):
    results = load_results({"main ingest": 500, "backfill": 500, "whole run": 1000})
    results["main"]["seconds"] = 10.0
    results["args"] = {"rate": rate}
    assert verdict(results) is passed
    line = floor_line(capsys.readouterr().out, "events/s acknowledged")
    assert line.startswith(f"[floor] {mark}  ingest 182 events/s acknowledged")
    assert ("paced at 200/s" in line) is (rate is not None)


class AppNeverRestarted:
    def __init__(self):
        self.released = threading.Event()

    def send_event(self, event):
        self.released.wait()

    def user_delete(self, key):
        self.released.wait()

    def disconnect(self, user_id, source_id):
        self.released.wait()

    def connect(self, user_id, source_id):
        self.released.wait()


class RestartFails:
    def kill(self):
        pass

    def start(self):
        raise RuntimeError("docker compose up failed")


def test_crash_stress_stops_when_a_restart_fails():
    service = AppNeverRestarted()
    ctx = Context(service=service, sidecar=None, procs=RestartFails(), policy=PERMANENT, seed=7,
                  sidecar_defaults={}, log=print)
    run = Run(ctx, "crash-stress")
    stress = threading.Thread(target=crash_stress, args=(run,), daemon=True)
    try:
        stress.start()
        stress.join(15)
        assert not stress.is_alive(), "crash_stress kept waiting on writes to an app that was never restarted"
    finally:
        service.released.set()
    assert run.problems == ["the kill thread failed after 1 of 6 kills: RuntimeError('docker compose up failed')"]


@pytest.mark.parametrize("returncode", [0, 1])
def test_crash_stress_restart_raises_when_compose_up_fails(monkeypatch, returncode):
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs["cwd"]))
        return subprocess.CompletedProcess(args, returncode, stdout="", stderr="no such service: app")

    monkeypatch.setattr(crash_stress_module.subprocess, "run", run)
    procs = ComposeControl("/compose-dir")
    if returncode:
        with pytest.raises(RuntimeError, match="exited with 1: no such service: app"):
            procs.start()
    else:
        procs.start()
    assert calls == [(["docker", "compose", "up", "-d"], "/compose-dir")]
