"""Exercise ageing PEL entries and a sustained fresh arrival stream on real Redis and MySQL."""

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timedelta, timezone
import json
from secrets import token_hex
from socket import create_connection
from subprocess import SubprocessError
import time

from verify_local_http import http_json
from verify_stats_delivery import DEAD, GROUP, STREAM


SEND_SECONDS = 150
FRESH_PER_SECOND = 35
RETRY_IDLE_MS = 30_000
POISON = 50
OLD_PER_COHORT = 50
LUA = ("local ids = {}; for i=1,tonumber(ARGV[2]) do "
       "ids[i] = redis.call('XADD',KEYS[1],'*','statsRecord',ARGV[1]) end; return ids")


def sustained_fairness(proxy, redis, inspect, sql, gateway_port, app_port, out, old_completion_limit=None):
    api = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    username = "fair" + token_hex(4)
    password = "FairLocal-" + token_hex(9)
    http_json(api + "/user", {"username": username, "password": password, "realName": "Fairness test",
                             "phone": "13625021037", "mail": username + "@example.test"})
    token = http_json(api + "/user/login", {"username": username, "password": password})["token"]
    auth = {"username": username, "token": token}
    gid = http_json(api + "/group", headers=auth)[0]["gid"]
    cohorts = ("old_first", "old_middle", "old_tail", "fresh")
    urls = {}
    for cohort in cohorts:
        created = http_json(api + "/create", {"gid": gid, "originUrl": "https://example.test/fairness",
                            "createdType": 1, "validDateType": 0, "describe": cohort}, auth)
        urls[cohort] = created["fullShortUrl"].removeprefix("http://")
    poison_url = f"127.0.0.1:{app_port}/missing-{token_hex(6)}"
    timestamp = int(datetime.now(timezone(timedelta(hours=8))).timestamp() * 1000)

    def payload(full):
        return json.dumps({"fullShortUrl": full, "uv": "SameFairnessVisitor", "remoteAddr": "192.0.2.24",
                           "currentDate": timestamp}, separators=(",", ":"))

    def add(url, count):
        # Pass JSON directly over RESP so Windows argv quoting cannot rewrite it.
        values = ("EVAL", LUA, "1", STREAM, payload(url), str(count))
        args = [value.encode("utf-8") for value in values]
        request = f"*{len(args)}\r\n".encode() + b"".join(
            f"${len(value)}\r\n".encode() + value + b"\r\n" for value in args)
        with create_connection(("127.0.0.1", proxy.redis_port), timeout=8) as connection:
            connection.sendall(request)
            with connection.makefile("rb") as response:
                header = response.readline()
                assert header == f"*{count}\r\n".encode(), header
                ids = []
                for _ in range(count):
                    length = response.readline()
                    assert length.startswith(b"$"), length
                    ids.append(response.read(int(length[1:]) + 2)[:-2].decode("ascii"))
        assert len(ids) == count and len(set(ids)) == count, ids
        return ids

    def group_state():
        return next(item for item in inspect("XINFO", "GROUPS", STREAM) if item["name"] == GROUP)

    def log_count():
        fields = ",".join(f"COALESCE(SUM(full_short_url='{url}'),0)" for url in urls.values())
        counts = sql(f"SELECT CONCAT_WS(',',{fields}) FROM t_link_access_logs").split(",")
        if len(counts) != len(urls):
            raise ValueError(f"Unexpected MySQL count snapshot {counts}")
        return list(map(int, counts))

    gate = proxy.arm((b"XREADGROUP",), STREAM.encode(), "hold-command")
    try:
        gate.wait()
        poison_ids = add(poison_url, POISON)
        old = {cohort: add(urls[cohort], OLD_PER_COHORT) for cohort in cohorts[:-1]}
        claimed_count = POISON + sum(map(len, old.values()))
        inspect("XREADGROUP", "GROUP", GROUP, "fairness-old-consumer", "COUNT", str(claimed_count),
                "STREAMS", STREAM, ">")
        initial = group_state()
        assert (initial["pending"], initial["lag"]) == (claimed_count, 0), initial
        started = time.monotonic()
    finally:
        gate.release.set()

    seconds = lambda: round(time.monotonic() - started, 3)

    def producer():
        sent = []
        with (out / "fairness-arrivals.csv").open("w", encoding="utf-8", newline="") as fp:
            writer = csv.writer(fp)
            writer.writerow(("tick", "scheduled_s", "start_s", "reply_s", "count", "first_id", "last_id"))
            for tick in range(SEND_SECONDS):
                wake_up = started + tick
                time.sleep(max(0, wake_up - time.monotonic()))
                began = seconds()
                ids = add(urls["fresh"], FRESH_PER_SECOND)
                writer.writerow((tick, tick, began, seconds(), len(ids), ids[0], ids[-1]))
                fp.flush()
                sent += ids
        return sent

    samples = []
    headings = ("elapsed_s", "lag", "pel", "sample_oldest_idle_ms", "max_deliveries",
                "old_first", "old_middle", "old_tail", "fresh", "dead")
    with ThreadPoolExecutor(max_workers=1) as tasks, (out / "fairness-samples.csv").open(
            "w", encoding="utf-8", newline="") as fp:
        arrivals = tasks.submit(producer)
        writer = csv.DictWriter(fp, fieldnames=headings)
        writer.writeheader()
        while seconds() < SEND_SECONDS + 55:
            try:
                snapshot = group_state()
                pending = inspect("XPENDING", STREAM, GROUP, "-", "+", "1000")
                counts = log_count()
                dead = int(redis("XLEN", DEAD))
            except (OSError, SubprocessError, ValueError) as failure:
                with (out / "fairness-sample-errors.log").open("a", encoding="utf-8") as error_log:
                    error_log.write(f"{seconds()}, {failure}\n")
                time.sleep(0.3)
                continue
            sample = dict(zip(headings, (seconds(), snapshot["lag"], snapshot["pending"],
                                         max((row[2] for row in pending), default=None),
                                         max((row[3] for row in pending), default=0), *counts, dead), strict=True))
            writer.writerow(sample)
            fp.flush()
            samples.append(sample)
            if arrivals.done():
                arrivals.result()
                if snapshot["pending"] == 0 and snapshot["lag"] in (0, None) and seconds() >= SEND_SECONDS:
                    if int(redis("XLEN", STREAM)) != 0:
                        continue
                    break
            time.sleep(1)
        fresh_ids = arrivals.result()

    group_after = group_state()
    assert group_after["pending"] == 0 and int(redis("XLEN", STREAM)) == 0, group_after
    dead = inspect("XRANGE", DEAD, "-", "+")
    def original_id(fields):
        if isinstance(fields, list):
            fields = dict(zip(fields[::2], fields[1::2], strict=True))
        return fields["originalId"]

    dead_ids = {original_id(fields) for _, fields in dead}
    assert dead_ids == set(poison_ids), dead
    expected = dict.fromkeys(cohorts, OLD_PER_COHORT) | {"fresh": len(fresh_ids)}
    assert len(fresh_ids) == FRESH_PER_SECOND * SEND_SECONDS
    assert len(set(fresh_ids)) == len(fresh_ids)
    persisted = {}
    for cohort, url in urls.items():
        queries = [f"SELECT COUNT(*),COUNT(DISTINCT user),COUNT(DISTINCT ip) "
                   f"FROM t_link_access_logs WHERE full_short_url='{url}'",
                   f"SELECT SUM(today_pv),SUM(today_uv),SUM(today_uip) "
                   f"FROM t_link_stats_today WHERE full_short_url='{url}'"]
        columns = ("total_pv", "total_uv", "total_uip")
        queries.append("SELECT " + ",".join(f"SUM({column})" for column in columns) + " FROM ("
                       + " UNION ALL ".join(f"SELECT {','.join(columns)} FROM t_link_{shard} "
                                            f"WHERE full_short_url='{url}' AND del_flag=0" for shard in range(16))
                       + ") AS link_totals")
        observed = [list(map(int, line.split())) for line in sql(" UNION ALL ".join(
            f"({query})" for query in queries)).splitlines()]
        assert observed == [[expected[cohort], 1, 1]] * 3, (cohort, observed)
        persisted[cohort] = observed
    dedupe = sql("SELECT stream_id FROM t_link_stats_event")
    all_expected = set(fresh_ids).union(*map(set, old.values()))
    assert set(dedupe.splitlines()) == all_expected and len(dedupe.splitlines()) == len(all_expected)
    first_fresh = next(row for row in samples if row["fresh"] > 0)
    assert first_fresh["pel"] >= claimed_count and first_fresh["elapsed_s"] < RETRY_IDLE_MS / 1000
    milestones = {cohort: next(row["elapsed_s"] for row in samples if row[cohort] == expected[cohort])
                  for cohort in cohorts}
    assert all(milestones[cohort] < SEND_SECONDS for cohort in cohorts[:-1]), milestones
    if old_completion_limit is not None:
        assert max(milestones[cohort] for cohort in cohorts[:-1]) <= old_completion_limit, milestones
    return {"retry_idle_ms": RETRY_IDLE_MS, "arrival_seconds": SEND_SECONDS,
            "messages_per_second_one_second_batches": FRESH_PER_SECOND, "initial_pending": claimed_count,
            "poison_first": POISON, "successful_visits": len(all_expected), "dead_lettered": len(dead_ids),
            "final_pending": group_after["pending"], "final_lag": group_after["lag"],
            "final_stream_length": 0,
            "fresh_visible_while_initial_pending": first_fresh, "cohort_completion_s_sampled": milestones,
            "old_completion_limit_s": old_completion_limit,
            "peak_pending_sampled": max(row["pel"] for row in samples),
            "peak_lag_sampled": max(row["lag"] for row in samples if row["lag"] is not None),
            "max_sampled_pending_deliveries": max(row["max_deliveries"] for row in samples),
            "final_sample_s": samples[-1]["elapsed_s"], "pv_uv_uip_access_daily_cumulative": persisted,
            "dedupe_records": len(all_expected), "arrivals": "fairness-arrivals.csv",
            "samples": "fairness-samples.csv"}
