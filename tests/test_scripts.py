import pytest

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

