"""A heavier `crash` scenario than the public one, built from the harness's own pieces.

It imports the starter kit's harness, so it needs a virtual environment with the kit installed.
Create the one the README describes, from the repo root, with Python 3.12 or newer:

    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt -r requirements-dev.txt -e starter-kit

Then run it from the repo root with the compose stack up, because it reads takehome.json and
runs `docker compose` in the current directory. The seed defaults to 7.

    .venv/bin/python scripts/crash_stress.py [seed]
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from memkit.sidecar import DEFAULT_CONFIG

from harness_lib.__main__ import load_policy, print_result
from harness_lib.procs import ProcessControl
from harness_lib.scenarios import Context, Run, run_scenario
from harness_lib.service import ServiceClient, SidecarClient
from harness_lib.workload import SOURCES

KILLS = 6
ITEMS_PER_USER = 400


class ComposeControl(ProcessControl):
    """The harness's ProcessControl runs `docker compose up -d` with check=False, so a failed
    restart would surface only when the writes time out. This start() raises at once instead."""

    def start(self) -> None:
        result = subprocess.run(
            ["docker", "compose", "up", "-d"], cwd=self.compose_dir, check=False, capture_output=True, text=True
        )
        if result.returncode != 0:
            raise RuntimeError(f"`docker compose up -d` exited with {result.returncode}: {result.stderr.strip()}")


def crash_stress(run: Run) -> None:
    users = run.users(6)
    pools = {u: run.workload.fact_pool(4, 6) for u in users}
    items = run.items(users, ITEMS_PER_USER, pools)
    sends = []
    for key in items:
        for version in range(1, run.rng.randint(1, 3) + 1):
            event = run.workload.upsert(key, version, run.workload.pick_facts(pools[key[0]]))
            sends.extend([event] * run.rng.randint(1, 2))
    run.rng.shuffle(sends)
    to_delete = run.rng.sample(sorted(items), len(items) // 5)
    disconnected = (users[0], run.rng.choice(SOURCES))

    kills = 0
    killer_errors: list[Exception] = []
    write_errors: list[BaseException] = []
    # Set when the writes end, or as soon as the kill thread fails: a failed restart can leave the
    # app down, and every write would then retry until its 180 s deadline.
    settled = threading.Event()

    def killer() -> None:
        nonlocal kills
        try:
            for _ in range(KILLS):
                time.sleep(run.rng.uniform(1.0, 3.0))
                run.ctx.procs.kill()
                kills += 1
                time.sleep(0.3)
                run.ctx.procs.start()
        except Exception as exc:
            killer_errors.append(exc)
            settled.set()

    def writes() -> None:
        try:
            run.send(sends, concurrency=16)
            run.service.disconnect(*disconnected)
            run.reference.disconnect(*disconnected)

            def forget(key) -> None:
                run.service.user_delete(key)
                run.reference.user_delete(key)

            with ThreadPoolExecutor(8) as pool:
                list(pool.map(forget, to_delete))
            run.service.connect(*disconnected)
            run.reference.connect(*disconnected)
        except BaseException as exc:
            write_errors.append(exc)
        finally:
            settled.set()

    killer_thread = threading.Thread(target=killer)
    killer_thread.start()
    threading.Thread(target=writes, daemon=True).start()
    settled.wait()
    killer_thread.join()
    for exc in killer_errors:
        run.problem(f"the kill thread failed after {kills} of {KILLS} kills: {exc!r}")
    if write_errors:
        raise write_errors[0]
    run.metrics["kills"] = str(kills)
    if killer_errors:
        return
    if not run.service.wait_healthy(120):
        run.problem("the service did not become healthy within 120s of the last restart")
        return
    run.converge(users, "after crashes", minimum_s=20.0)


def main() -> int:
    seed = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    procs = ComposeControl(".")
    reason = procs.unavailable_reason()
    if reason:
        print(f"error: cannot kill and restart the app: {reason}", file=sys.stderr)
        return 2
    ctx = Context(
        service=ServiceClient("http://localhost:8080"),
        sidecar=SidecarClient("http://localhost:7070"),
        procs=procs,
        policy=load_policy("takehome.json"),
        seed=seed,
        sidecar_defaults=dict(DEFAULT_CONFIG),
        log=print,
    )
    print(f"seed {seed}, redelete_policy {ctx.policy}")
    result = run_scenario(ctx, "crash-stress", crash_stress)
    print_result(result)
    return 0 if result.passed else 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # A normal exit would first finish every write still queued on the harness's pool threads,
    # each retrying for up to 180 s once a failed restart has left the app down.
    os._exit(code)
