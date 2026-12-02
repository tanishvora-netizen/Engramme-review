"""A heavier `crash` scenario than the public one, built from the harness's own pieces.

The public `crash` scenario sends about 500 events, which the service finishes before the first
kill, so its restarts find little work to recover. This one sends about 7,000 events (2,400
items, up to 3 versions each, duplicates), then deletes and a disconnect and reconnect, while
it SIGKILLs the app six times, so each restart finds over a thousand items still pending. Then
it checks convergence against the harness's reference model, exactly as `crash` does.

It imports the starter kit's harness, so it needs a virtual environment with the kit installed.
Create the one the README describes, from the repo root, with Python 3.12 or newer:

    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt -r requirements-dev.txt -e starter-kit

Then run it from the repo root with the compose stack up, because it reads takehome.json and
runs `docker compose` in the current directory. The seed defaults to 7.

    .venv/bin/python scripts/crash_stress.py [seed]
"""

from __future__ import annotations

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

    kills = [0]
    killer_errors: list[Exception] = []

    def killer() -> None:
        try:
            for _ in range(KILLS):
                time.sleep(run.rng.uniform(1.0, 3.0))
                run.ctx.procs.kill()
                kills[0] += 1
                time.sleep(0.3)
                run.ctx.procs.start()
        except Exception as exc:  # reported as a problem once the thread is joined
            killer_errors.append(exc)

    killer_thread = threading.Thread(target=killer)
    killer_thread.start()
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
    finally:
        killer_thread.join()
        for exc in killer_errors:
            run.problem(f"the kill thread failed after {kills[0]} of {KILLS} kills: {exc!r}")
    run.metrics["kills"] = str(kills[0])
    if killer_errors:
        return  # the app may be down, and the run did not do what it claims
    if not run.service.wait_healthy(120):
        run.problem("the service did not become healthy within 120s of the last restart")
        return
    run.converge(users, "after crashes", minimum_s=20.0)


def main() -> int:
    seed = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    procs = ProcessControl(".")
    if procs.unavailable_reason():  # without kill and start commands, the one reason is no docker
        print("error: docker was not found; this script kills and restarts the app with docker compose", file=sys.stderr)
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
    sys.exit(main())
