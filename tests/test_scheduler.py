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
        s.add_item(("u2", f"src{i % 20}", f"l{i}"))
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


def _source_or_consolidate(jobs: list) -> list[str]:
    return ["consolidate" if isinstance(j, ConsolidateJob) else j.key[1] for j in jobs]


def test_summaries_get_one_call_in_six_while_only_a_backfill_waits():
    s = Scheduler()
    for i in range(1000): s.add_item(("u1", "bulk", f"b{i}"))
    for i in range(200): s.mark_topic("u9", f"t{i}", 0.0)
    picks = _source_or_consolidate([s.next_job(10.0) for _ in range(600)])
    assert picks.count("consolidate") == 100 and picks.count("bulk") == 500


def test_live_keeps_three_calls_in_six_beside_a_backfill():
    s = Scheduler()
    for i in range(1000): s.add_item(("u1", "bulk", f"b{i}"))
    s.next_job(0.0)  # The backfill's first turn moves it to bulk.
    for q in range(500): s.add_item(("u2", f"live{q}", f"l{q}"))
    picks = _source_or_consolidate([s.next_job(0.0) for _ in range(600)])
    live = sum(source.startswith("live") for source in picks)
    assert live == 400 and picks.count("bulk") == 200


def test_summaries_get_one_call_in_six_beside_live_work():
    s = Scheduler()
    for q in range(50):
        for i in range(20): s.add_item(("u2", f"live{q}", f"l{q}-{i}"))
    for i in range(200): s.mark_topic("u9", f"t{i}", 0.0)
    picks = _source_or_consolidate([s.next_job(10.0) for _ in range(600)])
    assert picks.count("consolidate") == 100 and sum(source.startswith("live") for source in picks) == 500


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


def test_queue_still_holding_items_after_its_first_turn_waits_in_bulk():
    s = Scheduler()
    for i in range(2): s.add_item(("u1", "gdrive", f"a{i}"))
    assert s.next_job(0.0) == ExtractJob(("u1", "gdrive", "a0"))
    for q in range(3): s.add_item(("u2", f"src{q}", "new"))
    new = [ExtractJob(("u2", f"src{q}", "new")) for q in range(3)]
    jobs = [s.next_job(0.0) for _ in range(4)]
    assert jobs == [new[0], new[1], ExtractJob(("u1", "gdrive", "a1")), new[2]]


def _gmail_emptied_in_bulk_beside_a_backfill() -> Scheduler:
    """The next call is a consolidate slot with no topic, which tries live before bulk."""
    s = Scheduler()
    for i in range(100): s.add_item(("u1", "gdrive", f"b{i}"))
    for i in range(2): s.add_item(("u2", "gmail", f"m{i}"))
    jobs = [s.next_job(0.0) for _ in range(5)]
    assert [j.key[2] for j in jobs] == ["b0", "m0", "b1", "m1", "b2"]
    return s


def test_queue_that_empties_and_gets_an_item_is_back_in_live():
    s = _gmail_emptied_in_bulk_beside_a_backfill()
    s.add_item(("u2", "gmail", "m2"))
    assert s.next_job(0.0) == ExtractJob(("u2", "gmail", "m2"))


def test_requeue_front_on_an_emptied_queue_puts_it_in_live():
    s = _gmail_emptied_in_bulk_beside_a_backfill()
    s.requeue_front(ExtractJob(("u2", "gmail", "m1")), 0.0)
    assert s.next_job(0.0) == ExtractJob(("u2", "gmail", "m1"))


def test_new_item_for_a_queue_in_bulk_waits_in_bulk():
    s = Scheduler()
    for i in range(2): s.add_item(("u1", "gdrive", f"a{i}"))
    assert s.next_job(0.0) == ExtractJob(("u1", "gdrive", "a0"))
    s.add_item(("u1", "gdrive", "a2"))
    for q in range(3): s.add_item(("u2", f"src{q}", "new"))
    new = [ExtractJob(("u2", f"src{q}", "new")) for q in range(3)]
    gdrive = [ExtractJob(("u1", "gdrive", f"a{i}")) for i in (1, 2)]
    assert [s.next_job(0.0) for _ in range(5)] == [new[0], new[1], gdrive[0], gdrive[1], new[2]]


def test_requeue_front_keeps_a_queue_in_bulk():
    s = Scheduler()
    for i in range(3): s.add_item(("u1", "gdrive", f"a{i}"))
    gdrive = [ExtractJob(("u1", "gdrive", f"a{i}")) for i in range(3)]
    assert [s.next_job(0.0) for _ in range(2)] == gdrive[:2]
    s.requeue_front(gdrive[1], 0.0)
    for q in range(2): s.add_item(("u2", f"src{q}", "new"))
    new = [ExtractJob(("u2", f"src{q}", "new")) for q in range(2)]
    assert [s.next_job(0.0) for _ in range(4)] == [new[0], gdrive[1], gdrive[2], new[1]]


def test_live_event_overtakes_a_wide_backlog_as_it_drains():
    s = Scheduler()
    for q in range(1000):
        for i in range(40): s.add_item((f"u{q}", "gdrive", f"i{i}"))
    left = [40] * 1000
    above_ten = 1000
    while above_ten:
        job = s.next_job(0.0)
        q = int(job.key[0][1:])
        left[q] -= 1
        above_ten -= left[q] == 10
        s.done(job)
    probe = ExtractJob(("probe", "gmail", "p"))
    s.add_item(probe.key)
    assert probe in [s.next_job(0.0) for _ in range(6)]


def test_live_event_waits_one_live_turn_per_queue_that_became_active_before_it():
    s = Scheduler()
    for i in range(1000): s.add_item(("u0", "gdrive", f"b{i}"))
    s.next_job(0.0)  # The backfill's first turn moves it to bulk.
    for q in range(1, 101): s.add_item((f"u{q}", "gmail", "e"))
    probe = ExtractJob(("probe", "gmail", "p"))
    s.add_item(probe.key)
    jobs = [s.next_job(0.0) for _ in range(300)]
    new = [ExtractJob((f"u{q}", "gmail", "e")) for q in range(1, 101)]
    assert [j for j in jobs if j.key[0] != "u0"] == new + [probe]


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
    s.add_item(key)
    s.add_item(key)
    assert s.next_job(0.0) is None
    s.done(ExtractJob(key))
    assert s.next_job(0.0) == ExtractJob(key)
    s.done(ExtractJob(key))
    assert s.next_job(0.0) is None and s.size() == 0


def test_debounce_quiet_and_max_wait():
    s = Scheduler()
    s.mark_topic("u", "t", 0.0)
    assert s.next_job(0.4) is None and s.next_job(0.5) == ConsolidateJob("u", "t")
    s.done(ConsolidateJob("u", "t"))
    t = 10.0
    while t < 14.9:
        s.mark_topic("u", "t", t)
        assert s.next_job(t) is None
        t += 0.1
    s.mark_topic("u", "t", 15.0)
    assert s.next_job(15.0) == ConsolidateJob("u", "t")


def test_mark_after_ready_restarts_quiet_period():
    s = Scheduler()
    s.mark_topic("u", "t", 0.0)
    s.add_item(("u", "s", "i"))
    assert s.next_job(0.5) == ExtractJob(("u", "s", "i"))
    s.mark_topic("u", "t", 0.75)
    assert s.next_job(1.0) is None
    assert s.next_job(1.25) == ConsolidateJob("u", "t")


def test_running_topic_is_not_dispatched_twice():
    s = Scheduler()
    s.mark_topic("u", "t", 0.0)
    assert s.next_job(1.0) == ConsolidateJob("u", "t")
    s.mark_topic("u", "t", 1.0)
    assert s.next_job(10.0) is None
    assert s.size() == 1
    s.done(ConsolidateJob("u", "t"))
    assert s.next_job(10.0) == ConsolidateJob("u", "t")
    s.done(ConsolidateJob("u", "t"))
    assert s.next_job(20.0) is None and s.size() == 0


def test_requeue_front_item():
    s = Scheduler()
    for i in range(3): s.add_item(("u", "s", f"i{i}"))
    assert s.next_job(0.0) == ExtractJob(("u", "s", "i0"))
    s.add_item(("u", "s", "i0"))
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
    s.add_item(key)
    s.requeue_front(job, 0.0)
    assert s.size() == 1
    assert s.next_job(0.0) == job
    assert s.next_job(0.0) is None


def test_requeue_front_topic_is_ready_at_once():
    s = Scheduler()
    s.mark_topic("u", "a", 0.0)
    s.mark_topic("u", "b", 0.0)
    assert s.next_job(1.0) == ConsolidateJob("u", "a")
    s.mark_topic("u", "a", 2.0)
    s.requeue_front(ConsolidateJob("u", "a"), 2.0)
    assert s.next_job(2.0) == ConsolidateJob("u", "a")
    assert s.next_job(2.0) == ConsolidateJob("u", "b")


def test_next_ready_at():
    s = Scheduler()
    assert s.next_ready_at(0.0) is None
    s.mark_topic("u", "a", 0.0)
    s.mark_topic("u", "b", 0.25)
    assert s.next_ready_at(0.25) == 0.5
    s.mark_topic("u", "a", 0.5)
    assert s.next_ready_at(0.5) == 0.75
    assert s.next_ready_at(0.75) == 0.75
    assert s.next_job(0.75) == ConsolidateJob("u", "b")
    assert s.next_ready_at(0.75) == 1.0
    s.mark_topic("u", "a", 4.75)
    assert s.next_ready_at(4.75) == 5.0
    assert s.next_job(5.0) == ConsolidateJob("u", "a")
    s.mark_topic("u", "a", 5.0)
    assert s.next_ready_at(5.0) is None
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
    assert s.size() == 2
