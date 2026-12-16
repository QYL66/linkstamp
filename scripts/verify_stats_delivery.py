"""Redis reply faults and consumer restart checks for the isolated LinkStamp runner."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import re
import secrets
import time
from urllib.error import HTTPError
from urllib.request import build_opener, urlopen

from verify_local_http import NoRedirect, http_json


STREAM = "short-link:stats-stream"
GROUP = STREAM + ":only-group"
DEAD = STREAM + ":dead-letter"


def stats_checks(proxy, redis, inspect, sql, gateway_port, app_port, restart, parallel_app, wait_until, diagnose_stats):
    api = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    metrics_url = f"http://127.0.0.1:{app_port}/actuator/metrics/"
    username = "stats" + secrets.token_hex(4)
    password = "Review-" + secrets.token_hex(8)
    http_json(api + "/user", {"username": username, "password": password, "realName": "Local test",
                              "phone": "136" + str(secrets.randbelow(10 ** 8)).zfill(8),
                              "mail": username + "@example.test"})
    token = http_json(api + "/user/login", {"username": username, "password": password})["token"]
    headers = {"username": username, "token": token}
    gid = http_json(api + "/group", headers=headers)[0]["gid"]
    destination = "https://example.test/stats"

    def create():
        return http_json(api + "/create", {"gid": gid, "originUrl": destination, "createdType": 1,
                         "validDateType": 0, "describe": "delivery fixture"}, headers)["fullShortUrl"]

    def browse(url):
        try:
            with build_opener(NoRedirect()).open(url, timeout=22) as response:
                raise AssertionError(f"Expected redirect, received {response.status}")
        except HTTPError as response:
            with response:
                assert response.code == 302 and response.headers["Location"] == destination
                return response.code

    def metric(name, outcome=None, label="outcome"):
        suffix = "" if outcome is None else "?tag=" + label + ":" + outcome
        with urlopen(metrics_url + name + suffix, timeout=5) as response:
            return json.load(response)["measurements"][0]["value"]

    def backlog():
        metrics = next(item for item in inspect("XINFO", "GROUPS", STREAM) if item["name"] == GROUP)
        return (metrics["lag"] or 0) + metrics["pending"]

    def entries_added():
        return inspect("XINFO", "STREAM", STREAM)["entries-added"]

    def pending_sample():
        group = next(item for item in inspect("XINFO", "GROUPS", STREAM) if item["name"] == GROUP)
        head = inspect("XPENDING", STREAM, GROUP, "-", "+", "1000")
        return {"sampled_at": datetime.now(timezone.utc).isoformat(), "lag": group["lag"],
                "pending": group["pending"], "oldest_sampled_pending_idle_ms": max((x[2] for x in head), default=None),
                "sampled_pending": len(head)}

    def totals(full):
        pv = " + ".join(f"(SELECT COALESCE(SUM(total_pv),0) FROM t_link_{n} "
                        f"WHERE full_short_url='{full}' AND del_flag=0)" for n in range(16))
        return list(map(int, sql(f"SELECT (SELECT COUNT(*) FROM t_link_access_logs WHERE full_short_url='{full}'),"
                                  f"(SELECT COALESCE(SUM(today_pv),0) FROM t_link_stats_today "
                                  f"WHERE full_short_url='{full}'), {pv}").split()))

    wait_until(lambda: backlog() == 0, 15, "prior visit drain")
    idle_diagnosis = diagnose_stats()
    assert idle_diagnosis["state"] == "empty", idle_diagnosis
    rejected = create()
    before = entries_added()
    failure_before = metric("linkstamp.stats.delivery", "unconfirmed")
    error = proxy.arm((b"XADD",), STREAM.encode(), "reject")
    assert browse(rejected) == 302
    error.wait()
    assert entries_added() == before
    assert metric("linkstamp.stats.delivery", "unconfirmed") - failure_before == 1
    assert totals(rejected.removeprefix("http://")) == [0, 0, 0]
    rejected_result = {"status": 302, "actual_stream_delta": 0, "unconfirmed_delta": 1,
                       "access_daily_total": [0, 0, 0]}

    uncertain = create()
    before = entries_added()
    failure_before = metric("linkstamp.stats.delivery", "unconfirmed")
    gate = proxy.arm((b"XADD",), STREAM.encode(), "hold-reply")
    with ThreadPoolExecutor(max_workers=1) as executor:
        request = executor.submit(browse, uncertain)
        try:
            gate.wait()
            # XADD has executed on Redis. Hold only its reply beyond the client's timeout.
            assert entries_added() == before + 1
            wait_until(lambda: metric("linkstamp.stats.delivery", "unconfirmed") > failure_before,
                       19, "producer's unconfirmed reply metric")
        finally:
            gate.release.set()
        assert request.result(8) == 302
    assert entries_added() == before + 1
    assert metric("linkstamp.stats.delivery", "unconfirmed") - failure_before == 1
    wait_until(lambda: backlog() == 0 and totals(uncertain.removeprefix("http://")) == [1, 1, 1],
               20, "write-accepted visit drain")
    assert browse(uncertain) == 302
    wait_until(lambda: backlog() == 0 and totals(uncertain.removeprefix("http://")) == [2, 2, 2],
               20, "second independent request")

    replay = create()
    full = replay.removeprefix("http://")
    gate = proxy.arm((b"EVAL", b"EVALSHA"), GROUP.encode(), "hold-command")
    try:
        assert browse(replay) == 302
        gate.wait()
        rows = inspect("XPENDING", STREAM, GROUP, "-", "+", "10")
        assert len(rows) == 1, rows
        record_id, original_consumer = rows[0][:2]
        assert totals(full) == [1, 1, 1]
        assert sql(f"SELECT COUNT(*) FROM t_link_stats_event WHERE stream_id='{record_id}'") == "1"
        pending_before = pending_sample()
        blocked_diagnosis = diagnose_stats()
        assert blocked_diagnosis["state"] == "backlog_without_observed_progress", blocked_diagnosis
        assert blocked_diagnosis["second"]["pending"] == 1 and blocked_diagnosis["sample_count"] >= 3
        restart(gate)
    finally:
        gate.discard = True
        gate.release.set()
    wait_until(lambda: backlog() == 0, 20, "claim by replacement consumer")
    assert totals(full) == [1, 1, 1]
    assert sql(f"SELECT COUNT(*) FROM t_link_stats_event WHERE stream_id='{record_id}'") == "1"
    consumers = {consumer["name"] for consumer in inspect("XINFO", "CONSUMERS", STREAM, GROUP)}
    assert original_consumer in consumers and len(consumers) >= 2
    assert metric("linkstamp.stats.reclaimed") >= 1 and metric("linkstamp.stats.deduplicated") >= 1
    drained_diagnosis = diagnose_stats()
    assert drained_diagnosis["state"] == "empty", drained_diagnosis
    recovery_samples = {"http_status": 302, "pending_before": pending_before,
                        "pending_after": pending_sample(), "consumer_names_observed": len(consumers),
                        "access_daily_total": [1, 1, 1], "dedupe_records": 1}

    day = datetime.now(timezone(timedelta(hours=8))).replace(hour=0, minute=0, second=0, microsecond=0)
    def payload(url, timestamp):
        return json.dumps({"fullShortUrl": url, "uv": "LegacyVisitorA", "remoteAddr": "192.0.2.15",
                           "currentDate": int(timestamp.timestamp() * 1000)})

    def add(payloads):
        expr = "local ids = {}; for i,p in ipairs(ARGV) do ids[i] = redis.call('XADD',KEYS[1],'*','statsRecord',p) end; return ids"
        return redis("EVAL", expr, "1", STREAM, *payloads).splitlines()

    def verify_retention_replays():
        if sql("SELECT DATABASE()") != "linkstamp_regression" or backlog() != 0:
            raise RuntimeError("Replay fixture requires the idle, isolated statistics schema")
        url = create().removeprefix("http://")
        visit = payload(url, day)
        snapshot = "verification:stream-backup:" + secrets.token_hex(8)
        gate = proxy.arm((b"EVAL", b"EVALSHA"), GROUP.encode(), "hold-command")
        try:
            original_id = add([visit])[0]
            if not re.fullmatch(r"\d+-\d+", original_id):
                raise RuntimeError("Expected a synthetic Stream ID")
            gate.wait()
            assert totals(url) == [1, 1, 1]
            assert inspect("XPENDING", STREAM, GROUP, original_id, original_id, "1")
            saved = redis("EVAL", "return redis.call('SET',KEYS[2],redis.call('DUMP',KEYS[1]))",
                          "2", STREAM, snapshot)
            assert saved == "OK"
        finally:
            gate.release.set()

        def drain():
            wait_until(lambda: not redis("XRANGE", STREAM, original_id, original_id) and backlog() == 0,
                       20, "replay fixture acknowledgement")
            return totals(url)

        def restore_pending():
            restore = ("redis.call('RESTORE',KEYS[1],0,redis.call('GET',KEYS[2]),'REPLACE'); "
                       "return #redis.call('XPENDING',KEYS[1],ARGV[1],ARGV[2],ARGV[2],1)")
            restored = redis("EVAL", restore, "2", STREAM, snapshot, GROUP, original_id)
            assert restored == "1"

        def marker_count():
            return int(sql(f"SELECT COUNT(*) FROM t_link_stats_event WHERE stream_id='{original_id}'"))

        try:
            assert drain() == [1, 1, 1] and marker_count() == 1
            restore_pending()
            assert drain() == [1, 1, 1] and marker_count() == 1

            removed = sql(f"DELETE FROM t_link_stats_event WHERE stream_id='{original_id}'; SELECT ROW_COUNT()")
            assert removed == "1" and marker_count() == 0
            assert drain() == [1, 1, 1]

            restore_pending()
            assert drain() == [2, 2, 2] and marker_count() == 1
            replay_id = add([visit])[0]
            assert replay_id != original_id
            wait_until(lambda: not redis("XRANGE", STREAM, replay_id, replay_id) and backlog() == 0,
                       20, "new-ID replay acknowledgement")
            assert totals(url) == [3, 3, 3] and marker_count() == 1
            return {"same_id_with_marker": [1, 1, 1], "pruned_after_ack_without_restore": [1, 1, 1],
                    "same_id_from_older_backup_after_pruning": [2, 2, 2],
                    "identical_payload_with_new_stream_id": [3, 3, 3]}
        finally:
            redis("DEL", snapshot)

    poisoned = create().removeprefix("http://")
    archived_code = "ar" + secrets.token_hex(3)
    archived_url = f"127.0.0.1:{app_port}/{archived_code}"
    archived_payload = payload(archived_url, day)
    rollback_before = metric("linkstamp.stats.rollback")
    exhausted_before = metric("linkstamp.stats.dead_letter", "exhausted", "reason")
    bad, good = add([archived_payload, payload(poisoned, day)])
    wait_until(lambda: metric("linkstamp.stats.rollback") > rollback_before, 10, "initial batch rollback")
    assert totals(poisoned) == [0, 0, 0]
    wait_until(lambda: not redis("XRANGE", STREAM, good, good) and not redis("XRANGE", STREAM, bad, bad),
               35, "poison isolation and exhausted retry")
    assert totals(poisoned) == [1, 1, 1] and metric("linkstamp.stats.dead_letter", "exhausted", "reason") - exhausted_before == 1
    archived = []
    for _, fields in inspect("XRANGE", DEAD, "-", "+"):
        if isinstance(fields, list):
            fields = dict(zip(fields[::2], fields[1::2], strict=True))
        if fields.get("originalId") == bad:
            archived.append(fields["statsRecord"])
    assert archived == [archived_payload] and totals(archived_url) == [0, 0, 0]
    restored_link = http_json(api + "/create", {"gid": gid, "originUrl": destination, "createdType": 1,
                              "validDateType": 0, "customCode": archived_code, "describe": "dead-letter fixture"}, headers)
    assert restored_link["fullShortUrl"].removeprefix("http://") == archived_url
    replay_ids = [bad]
    for count in (1, 2):
        replay_id = add(archived)[0]
        assert replay_id not in replay_ids
        replay_ids.append(replay_id)
        wait_until(lambda: not redis("XRANGE", STREAM, replay_id, replay_id) and backlog() == 0,
                   18, "dead-letter payload replay")
        assert totals(archived_url) == [count, count, count]
    invalid_before = metric("linkstamp.stats.dead_letter", "invalid_payload", "reason")
    add(["{invalid"])
    wait_until(lambda: metric("linkstamp.stats.dead_letter", "invalid_payload", "reason") - invalid_before == 1,
               10, "immediate invalid payload archive")

    ack_failure_before = metric("linkstamp.stats.ack.failure")
    last_commit_before = metric("linkstamp.stats.last.commit")
    last_ack_before = metric("linkstamp.stats.last.ack")
    ack_lost = create().removeprefix("http://")
    bad_ack = proxy.arm((b"EVAL", b"EVALSHA"), GROUP.encode(), "reject")
    ack_id = add([payload(ack_lost, day)])[0]
    bad_ack.wait()
    wait_until(lambda: metric("linkstamp.stats.ack.failure") - ack_failure_before == 1, 10, "ACK failure metric")
    wait_until(lambda: not redis("XRANGE", STREAM, ack_id, ack_id), 20, "ACK failure recovery")
    assert totals(ack_lost) == [1, 1, 1]
    wait_until(lambda: metric("linkstamp.stats.last.ack") > last_ack_before, 5, "successful ACK gauge")
    assert metric("linkstamp.stats.last.commit") > last_commit_before

    locked = create().removeprefix("http://")
    failed_lock_before = metric("linkstamp.stats.batch.duration", "lock_failed")
    lock_rejected = proxy.arm((b"EVAL", b"EVALSHA"), f"short-link:lock:update-gid:{locked}".encode(), "reject")
    lock_id = add([payload(locked, day)])[0]
    lock_rejected.wait()
    wait_until(lambda: metric("linkstamp.stats.batch.duration", "lock_failed") > failed_lock_before,
               10, "consumer lock failure classified separately")
    assert totals(locked) == [0, 0, 0]
    wait_until(lambda: not redis("XRANGE", STREAM, lock_id, lock_id), 18, "lock failure recovered")
    assert totals(locked) == [1, 1, 1] and lock_id not in redis("XRANGE", DEAD, "-", "+")

    read_rejected = proxy.arm((b"XREADGROUP",), STREAM.encode(), "reject")
    read_rejected.wait()
    next_poll_url = create().removeprefix("http://")
    next_poll_id = add([payload(next_poll_url, day)])[0]
    wait_until(lambda: not redis("XRANGE", STREAM, next_poll_id, next_poll_id), 18, "next poll recovers after a read error")
    assert totals(next_poll_url) == [1, 1, 1]

    old_url, fresh_url = [create().removeprefix("http://") for _ in range(2)]
    frozen_poll = proxy.arm((b"XREADGROUP",), STREAM.encode(), "hold-command")
    try:
        frozen_poll.wait()
        old_ids = add([payload(old_url, day)] * 55)
        inspect("XREADGROUP", "GROUP", GROUP, "disposable-previous-consumer", "COUNT", "55", "STREAMS", STREAM, ">")
        assert int(pending_sample()["pending"]) == 55
        new_ids = add([payload(fresh_url, day)] * 4)
        ahead = pending_sample()
        assert ahead["lag"] == 4 and ahead["pending"] == 55, ahead
        started = time.monotonic()
    finally:
        frozen_poll.release.set()
    wait_until(lambda: not redis("XRANGE", STREAM, new_ids[-1], new_ids[-1]), 18, "fresh event tail survives pending backlog")
    fresh_seconds = round(time.monotonic() - started, 3)
    wait_until(lambda: backlog() == 0, 25, "pending backlog larger than a single claim drained")
    old_seconds = round(time.monotonic() - started, 3)
    assert totals(old_url) == [55, 55, 55] and totals(fresh_url) == [4, 4, 4]
    assert not redis("XRANGE", STREAM, old_ids[-1], old_ids[-1])

    # Contrast the earlier restart with an intentionally pruned marker for one disposable visit.
    retention_url = create()
    retention_full = retention_url.removeprefix("http://")
    before = entries_added()
    held_ack = proxy.arm((b"EVAL", b"EVALSHA"), GROUP.encode(), "hold-command")
    try:
        assert browse(retention_url) == 302
        held_ack.wait()
        pending = inspect("XPENDING", STREAM, GROUP, "-", "+", "2")
        assert len(pending) == 1 and totals(retention_full) == [1, 1, 1], pending
        retention_id = pending[0][0]
        if not re.fullmatch(r"\d+-\d+", retention_id) or sql("SELECT DATABASE()") != "linkstamp_regression":
            raise RuntimeError("Premature pruning fixture requires the isolated schema and a Stream ID")
        removed = sql(f"DELETE FROM t_link_stats_event WHERE stream_id='{retention_id}'; SELECT ROW_COUNT()")
        assert removed == "1"
        assert inspect("XPENDING", STREAM, GROUP, retention_id, retention_id, "1"), "Fixture event no longer pending"
        restart(held_ack, "aggregation-retention-replacement.log")
    finally:
        held_ack.discard = True
        held_ack.release.set()
    wait_until(lambda: backlog() == 0 and totals(retention_full) == [2, 2, 2],
               22, "reclaim after simulated premature pruning")
    assert entries_added() == before + 1
    assert sql(f"SELECT COUNT(*) FROM t_link_stats_event WHERE stream_id='{retention_id}'") == "1"

    retention_replays = verify_retention_replays()
    parallel_app()
    dual_url = create().removeprefix("http://")
    first = proxy.arm((b"EVAL", b"EVALSHA"), GROUP.encode(), "hold-command")
    second = None
    try:
        a_id = add([payload(dual_url, day - timedelta(seconds=2))])[0]
        first.wait()
        second = proxy.arm((b"EVAL", b"EVALSHA"), GROUP.encode(), "hold-command")
        b_id = add([payload(dual_url, day + timedelta(seconds=2))])[0]
        second.wait()
        lookup = {item[0]: item[1] for item in inspect("XPENDING", STREAM, GROUP, "-", "+", "20")}
        assert lookup[a_id] != lookup[b_id]
        assert totals(dual_url) == [2, 2, 2]
    finally:
        first.release.set()
        if second is not None:
            second.release.set()
    wait_until(lambda: backlog() == 0, 15, "two-consumer drain")
    per_day = sql(f"SELECT today_pv,today_uv,today_uip FROM t_link_stats_today WHERE full_short_url='{dual_url}' ORDER BY date")
    assert per_day.splitlines() == ["1\t1\t1", "1\t1\t1"]

    slow_url = create().removeprefix("http://")
    pause = proxy.arm((b"EVAL", b"EVALSHA"), f"short-link:lock:update-gid:{slow_url}".encode(), "hold-command")
    replacement_ack = None
    try:
        slow_id = add([payload(slow_url, day)])[0]
        pause.wait()
        began = time.monotonic()
        first_claim = inspect("XPENDING", STREAM, GROUP, slow_id, slow_id, "1")[0]
        assert first_claim[0] == slow_id and totals(slow_url) == [0, 0, 0]
        replacement_ack = proxy.arm((b"EVAL", b"EVALSHA"), GROUP.encode(), "hold-command")
        replacement_ack.wait()
        claimed = inspect("XPENDING", STREAM, GROUP, slow_id, slow_id, "1")[0]
        retried_in_seconds = round(time.monotonic() - began, 3)
        assert claimed[1] != first_claim[1] and claimed[3] >= 2 and totals(slow_url) == [1, 1, 1], claimed
    finally:
        pause.release.set()
        if replacement_ack:
            replacement_ack.release.set()
    wait_until(lambda: backlog() == 0, 15, "slow first consumer and claimant drained")
    assert totals(slow_url) == [1, 1, 1] and sql(f"SELECT COUNT(*) FROM t_link_stats_event WHERE stream_id='{slow_id}'") == "1"
    with urlopen(f"http://127.0.0.1:{app_port}/actuator/scheduledtasks", timeout=5) as scheduled:
        schedules = json.load(scheduled)
    poll_tasks = [item for item in schedules["fixedDelay"] if item["runnable"]["target"].endswith("ShortLinkStatsSaveConsumer.poll")]
    assert len(poll_tasks) == 1, schedules

    def route(full):
        query = " UNION ALL ".join(f"SELECT {n},total_pv,total_uv,total_uip FROM t_link_{n} "
                                   f"WHERE full_short_url='{full}' AND del_flag=0" for n in range(16))
        return list(map(int, sql(query).split()))

    home = route(dual_url)
    assert home[1:] == [2, 1, 1]
    group = "verification-move"
    target = None
    current = gid
    for index in range(4):
        name = f"{group}-{index}"
        http_json(api + "/group", {"name": name}, headers)
        candidate = next(item["gid"] for item in http_json(api + "/group", headers=headers) if item["name"] == name)
        def move(source, destination_gid):
            http_json(api + "/update", {"fullShortUrl": dual_url, "originGid": source, "gid": destination_gid,
                       "originUrl": destination, "validDateType": 0, "describe": "migration fixture"}, headers)
        move(current, candidate)
        current = candidate
        target = route(dual_url)
        if target[0] != home[0]:
            break
    assert target[0] != home[0] and target[1:] == home[1:]
    move(current, gid)
    assert route(dual_url) == home

    return {"rejected_xadd": rejected_result,
            "backlog_diagnosis": {"idle": idle_diagnosis, "blocked": blocked_diagnosis, "after_recovery": drained_diagnosis},
            "xadd_reply_timeout": {"status": 302, "actual_stream_delta": 1, "unconfirmed_delta": 1,
                                   "independent_access_daily_total": [2, 2, 2]},
            "restart_before_ack": recovery_samples,
            "retention_replays": retention_replays,
            "premature_dedupe_pruning": {"redis_entries_added": 1, "pending_when_pruned": 1,
                                         "before_prune_access_daily_total": [1, 1, 1],
                                         "after_reclaim_access_daily_total": [2, 2, 2], "dedupe_records_recreated": 1},
            "bad_batch": {"initial_good_rows": 0, "recovered_good_access_daily_total": [1, 1, 1],
                          "exhausted_dead_letter_delta": 1, "malformed_dead_letter_delta": 1},
            "dead_letter_replay": {"original_visit_count": 0, "replayed_ids_distinct": len(set(replay_ids)) == 3,
                                   "first_replay_access_daily_total": [1, 1, 1],
                                   "second_replay_access_daily_total": [2, 2, 2]},
            "ack_failure": {"errors_delta": 1, "committed_access_daily_total": [1, 1, 1],
                            "last_commit_epoch_seconds": metric("linkstamp.stats.last.commit"),
                            "last_ack_epoch_seconds": metric("linkstamp.stats.last.ack")},
            "lock_failure": {"recovered_access_daily_total": [1, 1, 1], "moved_to_dead_letter": False},
            "read_group_failure": {"next_poll_credited": [1, 1, 1]},
            "multiple_claim_windows": {"initial": ahead, "older_messages_credited": 55, "new_messages_credited": 4,
                                       "fresh_tail_seconds": fresh_seconds, "all_drained_seconds": old_seconds},
            "slow_processing_reclaimed": {"first_attempt_still_waiting_on_redis_lock": True,
                                            "another_consumer_reclaimed_seconds": retried_in_seconds,
                                            "redis_delivery_count_at_claim": claimed[3], "access_daily_total": [1, 1, 1],
                                            "dedupe_records": 1, "scheduled_tasks": schedules},
            "dual_consumers_and_migration": {"concurrent_distinct_claimants": True,
                                             "daily_pv_uv_ip": [line.split() for line in per_day.splitlines()],
                                             "cumulative_pv_uv_ip": home[1:],
                                             "shards": [home[0], target[0], home[0]]}}
