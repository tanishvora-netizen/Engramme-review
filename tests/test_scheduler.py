from app.scheduler import ConsolidateJob, ExtractJob, Scheduler


def test_live_item_overtakes_backfill():
    s = Scheduler()
    for i in range(500): s.add_item(("u1", "gdrive", f"b{i}"))
    picks = [s.next_job(0.0) for _ in range(2)]
    assert picks == [ExtractJob(("u1", "gdrive", "b0")), ExtractJob(("u1", "gdrive", "b1"))]
    s.add_item(("u2", "gmail", "live"))
    assert ExtractJob(("u2", "gmail", "live")) in [s.next_job(0.0) for _ in range(4)]


def test_bulk_and_consolidation_never_starve():
    s = Scheduler()
    for i in range(1000): s.add_item(("u1", "gdrive", f"b{i}"))
    s.mark_topic("u9", "project:atlas", 0.0)
    jobs = []
    for i in range(60):
        s.add_item(("u2", f"src{i % 20}", f"l{i}"))     # live work keeps arriving
        jobs.append(s.next_job(10.0))
    assert sum(isinstance(j, ExtractJob) and j.key[1] == "gdrive" for j in jobs) >= 15
    assert ConsolidateJob("u9", "project:atlas") in jobs[:6]


def test_empty_lanes_are_skipped():
    s = Scheduler()
    for i in range(100): s.add_item(("u1", "gdrive", f"b{i}"))
    assert [s.next_job(0.0) for _ in range(12)] == [ExtractJob(("u1", "gdrive", f"b{i}")) for i in range(12)]

    s = Scheduler()
    s.mark_topic("u1", "t1", 0.0)
    s.mark_topic("u2", "t2", 0.0)
    assert {s.next_job(1.0), s.next_job(1.0)} == {ConsolidateJob("u1", "t1"), ConsolidateJob("u2", "t2")}
    assert s.next_job(1.0) is None


def _lanes_of(s: Scheduler, jobs: list) -> list[str]:
    """The lane each job came from: 'consolidate', or 'live'/'bulk' by its item's source."""
    return ["consolidate" if isinstance(j, ConsolidateJob) else j.key[1] for j in jobs]


def test_summaries_get_one_call_in_six_while_only_a_backfill_waits():
    # No live queue: an empty live turn goes to bulk, not to the consolidate lane (R26).
    s = Scheduler()
    for i in range(1000): s.add_item(("u1", "bulk", f"b{i}"))
    for i in range(200): s.mark_topic("u9", f"t{i}", 0.0)
    lanes = _lanes_of(s, [s.next_job(10.0) for _ in range(600)])
    assert lanes.count("consolidate") == 100 and lanes.count("bulk") == 500


def test_live_keeps_three_calls_in_six_beside_a_backfill():
    # No topic is ready, so the consolidate slot falls back to live before bulk: live gets its
    # three slots plus that one.
    s = Scheduler()
    for i in range(1000): s.add_item(("u1", "bulk", f"b{i}"))
    for q in range(50):
        for i in range(20): s.add_item(("u2", f"live{q}", f"l{q}-{i}"))
    lanes = _lanes_of(s, [s.next_job(0.0) for _ in range(600)])
    live = sum(lane.startswith("live") for lane in lanes)
    assert live == 400 and lanes.count("bulk") == 200


def test_summaries_get_one_call_in_six_beside_live_work():
    # No bulk queue: an empty bulk slot falls back to live before consolidate.
    s = Scheduler()
    for q in range(50):
        for i in range(20): s.add_item(("u2", f"live{q}", f"l{q}-{i}"))
    for i in range(200): s.mark_topic("u9", f"t{i}", 0.0)
    lanes = _lanes_of(s, [s.next_job(10.0) for _ in range(600)])
    assert lanes.count("consolidate") == 100 and sum(lane.startswith("live") for lane in lanes) == 500


def test_only_topics_ready_every_call_consolidates():
    s = Scheduler()
    for i in range(30): s.mark_topic(f"u{i % 3}", f"t{i}", 0.0)
    jobs = [s.next_job(1.0) for _ in range(30)]
    assert all(isinstance(j, ConsolidateJob) for j in jobs) and len(set(jobs)) == 30
    assert s.next_job(1.0) is None


def test_only_live_work_every_call_is_live():
    s = Scheduler()
    for q in range(10):
        for i in range(10): s.add_item(("u", f"src{q}", f"i{q}-{i}"))
    jobs = [s.next_job(0.0) for _ in range(100)]
    assert all(isinstance(j, ExtractJob) for j in jobs) and len(set(jobs)) == 100
    assert s.next_job(0.0) is None


def test_round_robin_and_fifo():
    s = Scheduler()
    for i in range(100):
        s.add_item(("u1", "gdrive", f"a{i}"))
        s.add_item(("u2", "gmail", f"b{i}"))
    jobs = [s.next_job(0.0) for _ in range(20)]
    expected = []
    for i in range(10):
        expected += [ExtractJob(("u1", "gdrive", f"a{i}")), ExtractJob(("u2", "gmail", f"b{i}"))]
    assert jobs == expected


def test_topics_take_turns_across_users():
    s = Scheduler()
    for i, topic in enumerate(["a1", "a2", "a3"]):
        s.mark_topic("ua", topic, i * 0.125)
    s.mark_topic("ub", "b1", 0.375)
    jobs = [s.next_job(1.0) for _ in range(4)]
    assert jobs == [ConsolidateJob("ua", "a1"), ConsolidateJob("ub", "b1"),
                    ConsolidateJob("ua", "a2"), ConsolidateJob("ua", "a3")]


def test_queue_changes_lane_at_threshold():
    s = Scheduler()
    for i in range(32): s.add_item(("u1", "small", f"s{i}"))   # exactly the threshold: live
    for i in range(33): s.add_item(("u2", "big", f"b{i}"))     # one more: bulk
    small = [ExtractJob(("u1", "small", f"s{i}")) for i in range(5)]
    big = [ExtractJob(("u2", "big", f"b{i}")) for i in range(3)]
    jobs = [s.next_job(0.0) for _ in range(8)]
    # Three live turns, then bulk. "big" drops to 32 and joins the live lane, so it then
    # alternates with "small" there instead of taking the bulk turns.
    assert jobs == [small[0], small[1], small[2], big[0], small[3], big[1], small[4], big[2]]


def test_add_item_is_a_no_op_when_queued():
    s = Scheduler()
    s.add_item(("u", "s", "i"))
    s.add_item(("u", "s", "i"))
    assert s.size() == 1
    assert s.next_job(0.0) == ExtractJob(("u", "s", "i"))
    assert s.next_job(0.0) is None


def test_add_while_running_requeues_after_done():
    s = Scheduler()
    key = ("u", "s", "i")
    s.add_item(key)
    assert s.next_job(0.0) == ExtractJob(key)
    s.add_item(key)                     # edited while its extraction runs
    s.add_item(key)
    assert s.next_job(0.0) is None      # never two extractions of one item at once
    s.done(ExtractJob(key))
    assert s.next_job(0.0) == ExtractJob(key)
    s.done(ExtractJob(key))
    assert s.next_job(0.0) is None and s.size() == 0


def test_debounce_quiet_and_max_wait():
    s = Scheduler(); s.mark_topic("u", "t", 0.0)
    assert s.next_job(0.4) is None and s.next_job(0.5) == ConsolidateJob("u", "t")
    s.done(ConsolidateJob("u", "t"))
    t = 10.0
    while t < 14.9:
        s.mark_topic("u", "t", t); assert s.next_job(t) is None; t += 0.1
    s.mark_topic("u", "t", 15.0); assert s.next_job(15.0) == ConsolidateJob("u", "t")


def test_mark_after_ready_restarts_quiet_period():
    s = Scheduler()
    s.mark_topic("u", "t", 0.0)
    s.add_item(("u", "s", "i"))
    assert s.next_job(0.5) == ExtractJob(("u", "s", "i"))   # t is ready but has to wait its turn
    s.mark_topic("u", "t", 0.75)
    assert s.next_job(1.0) is None
    assert s.next_job(1.25) == ConsolidateJob("u", "t")


def test_running_topic_is_not_dispatched_twice():
    s = Scheduler()
    s.mark_topic("u", "t", 0.0)
    assert s.next_job(1.0) == ConsolidateJob("u", "t")
    s.mark_topic("u", "t", 1.0)         # its facts changed while the consolidation runs
    assert s.next_job(10.0) is None     # debounce is long over, but it is still running
    assert s.size() == 1                # and it stays dirty
    s.done(ConsolidateJob("u", "t"))
    assert s.next_job(10.0) == ConsolidateJob("u", "t")
    s.done(ConsolidateJob("u", "t"))
    assert s.next_job(20.0) is None and s.size() == 0


def test_requeue_front_item():
    s = Scheduler()
    for i in range(3): s.add_item(("u", "s", f"i{i}"))
    assert s.next_job(0.0) == ExtractJob(("u", "s", "i0"))
    s.add_item(("u", "s", "i0"))        # also edited during the failed call: still queued once
    s.requeue_front(ExtractJob(("u", "s", "i0")), 0.0)
    assert s.size() == 3
    assert [s.next_job(0.0) for _ in range(3)] == [ExtractJob(("u", "s", f"i{i}")) for i in range(3)]
    for i in range(3): s.done(ExtractJob(("u", "s", f"i{i}")))
    assert s.next_job(0.0) is None


def test_requeue_front_does_not_double_queue_an_item():
    s = Scheduler()
    key = ("u", "s", "i")
    s.add_item(key)
    job = s.next_job(0.0)
    s.done(job)
    s.add_item(key)                     # queued again
    s.requeue_front(job, 0.0)           # a stray requeue of the run that already ended
    assert s.size() == 1
    assert s.next_job(0.0) == job
    assert s.next_job(0.0) is None


def test_requeue_front_topic_is_ready_at_once():
    s = Scheduler()
    s.mark_topic("u", "a", 0.0)
    s.mark_topic("u", "b", 0.0)
    assert s.next_job(1.0) == ConsolidateJob("u", "a")
    s.mark_topic("u", "a", 2.0)         # would normally need to stay quiet until 2.5
    s.requeue_front(ConsolidateJob("u", "a"), 2.0)
    assert s.next_job(2.0) == ConsolidateJob("u", "a")
    assert s.next_job(2.0) == ConsolidateJob("u", "b")


def test_next_ready_at():
    s = Scheduler()
    assert s.next_ready_at(0.0) is None
    s.mark_topic("u", "a", 0.0)
    s.mark_topic("u", "b", 0.25)
    assert s.next_ready_at(0.25) == 0.5
    s.mark_topic("u", "a", 0.5)         # a's quiet period starts over, so b is first now
    assert s.next_ready_at(0.5) == 0.75
    assert s.next_ready_at(0.75) == 0.75                 # b is ready already
    assert s.next_job(0.75) == ConsolidateJob("u", "b")
    assert s.next_ready_at(0.75) == 1.0
    s.mark_topic("u", "a", 4.75)        # marks keep coming, but a's first mark was at 0.0
    assert s.next_ready_at(4.75) == 5.0
    assert s.next_job(5.0) == ConsolidateJob("u", "a")
    s.mark_topic("u", "a", 5.0)
    assert s.next_ready_at(5.0) is None                  # running, so it cannot become ready
    s.done(ConsolidateJob("u", "a"))
    assert s.next_ready_at(5.0) == 5.5


def test_size_counts_queued_items_and_dirty_topics():
    s = Scheduler()
    s.add_item(("u", "s", "i1"))
    s.add_item(("u", "s", "i2"))
    s.mark_topic("u", "t", 0.0)
    s.mark_topic("u", "t", 0.25)
    assert s.size() == 3
    assert isinstance(s.next_job(0.0), ExtractJob)
    assert s.size() == 2                # the running extraction is the engine's to count
