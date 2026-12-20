"""Run the existing open-model JMX against 100 links in a fresh local verification stack."""

import csv
from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import secrets
import platform
import re
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, urlopen

from verify_local_http import NoRedirect, http_json


def run_pilot(root, out, jmeter, app_port, gateway_port, inspect_redis, sql, wait_until, *,
              rate=8, steady=8, scenario="80/20", seeds=(1001,), ladder=None, batch_size=128):
    assert app_port == 38003  # LinkStamp.jmx is pinned to this loopback port.
    api = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    name = "pilot" + secrets.token_hex(4)
    password = "Disposable-" + secrets.token_hex(8)
    http_json(api + "/user", {"username": name, "password": password, "realName": "Local pilot",
                              "phone": "135" + str(secrets.randbelow(10 ** 8)).zfill(8),
                              "mail": name + "@example.test"})
    token = http_json(api + "/user/login", {"username": name, "password": password})["token"]
    headers = {"username": name, "token": token}
    gid = http_json(api + "/group", headers=headers)[0]["gid"]
    fixture = out / "paths.txt"
    destination = "http://127.0.0.1:38003/benchmark-target" if ladder else "https://example.com/"
    links = []
    with fixture.open("x", encoding="utf-8") as files:
        for index in range(100):
            link = http_json(api + "/create", {"gid": gid, "originUrl": destination, "createdType": 1,
                             "customCode": f"pilot{index:03}", "validDateType": 0,
                             "describe": "local JMeter fixture"}, headers)["fullShortUrl"]
            url = urlsplit(link)
            assert url.hostname == "127.0.0.1" and url.port == app_port
            files.write(url.path + "\n")
            links.append(link)
    weighted = out / "hotspots.csv"
    benchmark = root / "docs/benchmark"
    flags = ["--single-hotspot"] if scenario == "single-95" else []
    subprocess.run([sys.executable, str(benchmark / "make_hotspot.py"), str(fixture), str(weighted), "--target", destination, *flags],
                   check=True, timeout=15)

    def database_counts():
        total = " + ".join(f"(SELECT COALESCE(SUM(total_pv),0) FROM t_link_{shard})" for shard in range(16))
        return list(map(int, sql("SELECT (SELECT COUNT(*) FROM t_link_access_logs), "
                                 "(SELECT COUNT(*) FROM t_link_stats_event), "
                                 "(SELECT COALESCE(SUM(today_pv),0) FROM t_link_stats_today), " + total).split()))

    def backlog(split=False):
        group = next(group for group in inspect_redis("XINFO", "GROUPS", "short-link:stats-stream")
                     if group["name"] == "short-link:stats-stream:only-group")
        assert isinstance(group["lag"], int), group
        return (group["lag"], group["pending"]) if split else group["lag"] + group["pending"]

    opener = build_opener(NoRedirect())
    for url in links:
        try:
            opener.open(url, timeout=10)
        except HTTPError as response:
            assert response.code == 302 and response.headers["Location"] == destination
            response.close()
        else:
            raise AssertionError("Fixture warm-up did not return 302")
    wait_until(lambda: backlog() == 0 and database_counts() == [100] * 4, 25, "drain the setup visits")
    def redis_counts():
        stream = inspect_redis("XINFO", "STREAM", "short-link:stats-stream")
        return stream["entries-added"], inspect_redis("XLEN", "short-link:stats-stream:dead-letter")

    def diagnostics(lag, pending):
        result = {"mysql_status": None, "redis_commandstats": None,
                  "oldest_pending_ms": None, "oldest_unread_ms": None}
        try:
            statuses = sql("SHOW GLOBAL STATUS WHERE Variable_name IN "
                           "('Com_commit','Com_rollback','Innodb_row_lock_time','Innodb_row_lock_waits',"
                           "'Threads_running','Threads_connected')")
            result["mysql_status"] = {key: int(value) for key, value in (line.split() for line in statuses.splitlines())}
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        try:
            commands = inspect_redis("EVAL", "return redis.call('INFO', 'commandstats')", "0")
            if isinstance(commands, str):
                result["redis_commandstats"] = {name: {"calls": int(calls), "usec": int(usec)}
                    for name, calls, usec in re.findall(r"cmdstat_(xadd|xreadgroup|xack|xdel|xclaim|eval|evalsha):calls=(\d+),usec=(\d+)", commands)}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            pass
        try:
            stream, group = "short-link:stats-stream", "short-link:stats-stream:only-group"
            current_ms = int(time.time() * 1000)
            if pending:
                head = inspect_redis("XPENDING", stream, group, "-", "+", "1")
                if head:
                    result["oldest_pending_ms"] = max(0, current_ms - int(head[0][0].split("-", 1)[0]))
            if lag:
                state = next(row for row in inspect_redis("XINFO", "GROUPS", stream) if row["name"] == group)
                unread = inspect_redis("XRANGE", stream, "(" + state["last-delivered-id"], "+", "COUNT", "1")
                if unread:
                    result["oldest_unread_ms"] = max(0, current_ms - int(unread[0][0].split("-", 1)[0]))
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError):
            pass
        return result

    def metrics():
        wanted = ("process_cpu_usage", "jvm_gc_pause_seconds_count", "jvm_gc_pause_seconds_sum",
                  "tomcat_threads_busy_threads", "hikaricp_connections_pending",
                  "linkstamp_stats_batch_duration_seconds_count", "linkstamp_stats_batch_duration_seconds_sum",
                  "linkstamp_stats_delivery_total", "linkstamp_stats_reclaimed_total")
        try:
            with urlopen(f"http://127.0.0.1:{app_port}/actuator/prometheus", timeout=2) as response:
                lines = response.read().decode().splitlines()
            return {line.rsplit(" ", 1)[0]: float(line.rsplit(" ", 1)[1])
                    for line in lines if line.startswith(wanted)}
        except (OSError, ValueError):
            return None

    if ladder:
        return run_ladder(out, jmeter, benchmark, weighted, ladder, steady, seeds, batch_size,
                          database_counts, redis_counts, backlog, metrics, diagnostics, wait_until)
    rounds = []
    for seed in seeds:
        trial = out / str(seed)
        trial.mkdir()
        rounds.append(run_trial(trial, jmeter, benchmark, weighted, rate, steady, seed, database_counts, backlog, wait_until))
    return {"scenario": scenario, "rate": rate, "steady_seconds": steady, "warmed_fixture_links": len(links), "rounds": rounds}


def inspect_new_samples(path, offset, columns):
    if not path.exists():
        return offset, columns, 0, 0
    with path.open("rb") as stream:
        stream.seek(offset)
        block = stream.read()
    end = block.rfind(b"\n") + 1
    if not end:
        return offset, columns, 0, 0
    records = iter(csv.reader(block[:end].decode("utf-8-sig" if offset == 0 else "utf-8", errors="replace").splitlines()))
    if not columns:
        columns = next(records)
    wrong, errors = 0, 0
    for values in records:
        if len(values) != len(columns):
            continue
        row = dict(zip(columns, values, strict=True))
        failed = row["success"] != "true"
        errors += failed
        wrong += failed and row["responseCode"] == "302"
    return offset + end, columns, wrong, errors


def run_trial(out, jmeter, benchmark, weighted, rate, steady, seed, database_counts, backlog, wait_until,
              *, ladder=False, redis_counts=None, metrics=None, diagnostics=None):
    import psutil

    wait_until(lambda: backlog() == 0, 30, "previous load to drain")
    before = database_counts()
    stream_before = redis_counts() if ladder else None
    jtl = out / "pilot.jtl"
    warmup, warmup_rate = (4, min(rate, 40)) if rate > 8 else (2, 5)
    if ladder:
        warmup, warmup_rate = 15, min(rate, 100)
    args = [str(jmeter), "-n", "-t", str(benchmark / "LinkStamp.jmx"),
            "-q", str(benchmark / "cli.properties"), "-l", str(jtl), "-j", str(out / "jmeter.log"),
            f"-Jlinks={weighted}", "-JhttpImpl=Java", f"-JwarmupRate={warmup_rate}", f"-Jrate={rate}",
            f"-Jduration={steady}", f"-Jwarmup={warmup}", f"-Jseed={seed}",
            "-Jjmeter.save.saveservice.assertion_results_failure_message=true"]
    config = {**os.environ, "JVM_ARGS": "-Dhttp.keepAlive=true -Dhttp.maxConnections=256"}
    samples = []

    def stop_sender(process):
        try:
            children = psutil.Process(process.pid).children(recursive=True)
        except psutil.NoSuchProcess:
            children = []
        for child in reversed(children):
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                continue
        if process.poll() is None:
            process.terminate()

    with (out / "jmeter-console.log").open("wb") as log:
        with subprocess.Popen(args, cwd=out, env=config, stdout=log, stderr=subprocess.STDOUT,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            deadline = time.monotonic() + steady + 75
            sender = psutil.Process(process.pid)
            pressure = error_streak = read_offset = 0
            read_columns = []
            sender_children = {}
            safety_stop = None
            try:
                while process.poll() is None:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("JMeter pilot exceeded its time budget")
                    lag, pending = backlog(split=True)
                    sampled = {"sampled_at": datetime.now(timezone.utc).isoformat(), "lag": lag, "pending": pending,
                                    "backlog": lag + pending, "host_cpu_percent": psutil.cpu_percent(),
                                    "host_memory_used_bytes": psutil.virtual_memory().used}
                    if ladder:
                        try:
                            sender_load = sender.cpu_percent()
                            children = sender.children(recursive=True)
                        except psutil.NoSuchProcess:
                            sender_load, children = None, []
                        for child in children:
                            try:
                                if child.pid in sender_children:
                                    child = sender_children[child.pid]
                                sender_children[child.pid] = child
                                sender_load += child.cpu_percent()
                            except psutil.NoSuchProcess:
                                continue
                        sampled.update(sender_cpu_percent=sender_load, service=metrics())
                        read_offset, read_columns, wrong, errors = inspect_new_samples(jtl, read_offset, read_columns)
                        error_streak = error_streak + 1 if errors >= max(5, rate * .05) else 0
                        if wrong or error_streak >= 3:
                            safety_stop = "wrong_location" if wrong else "sustained_response_errors"
                            stop_sender(process)
                            process.wait(timeout=15)
                            break
                        if len(samples) % 4 == 0:
                            sampled.update(db_committed=database_counts()[1] - before[1],
                                           redis_entries=redis_counts()[0] - stream_before[0],
                                           diagnostics=diagnostics(lag, pending))
                        pressure = pressure + 1 if lag + pending > max(5000, rate * 25) else 0
                        if (pressure >= 5 or psutil.virtual_memory().available < 512 * 1024**2
                                or shutil.disk_usage(out).free < 1024**3 or jtl.exists() and jtl.stat().st_size > 64 * 1024**2):
                            safety_stop = "backlog_or_resource_limit"
                            stop_sender(process)
                            process.wait(timeout=15)
                            break
                    samples.append(sampled)
                    time.sleep(1)
                if process.returncode != 0 and safety_stop is None:
                    raise RuntimeError(f"JMeter pilot returned {process.returncode}")
            finally:
                if process.poll() is None:
                    stop_sender(process)
    stop_lag, stop_pending = backlog(split=True)
    drain_start = time.monotonic()
    try:
        wait_until(lambda: backlog() == 0, 30, "pilot drain")
        drain = time.monotonic() - drain_start
    except RuntimeError:
        if not ladder:
            raise
        drain = None
    rows = []
    if jtl.exists():
        with jtl.open(encoding="utf-8-sig") as fp:
            rows = list(csv.DictReader(fp))
    first_millis = min((int(row["timeStamp"]) for row in rows), default=0)
    steady_rows = [row for row in rows if warmup * 1000 <= int(row["timeStamp"]) - first_millis
                   < (warmup + steady) * 1000]
    successful = sum(row["success"] == "true" for row in rows)
    steady_ok = sorted(int(row["elapsed"]) for row in steady_rows if row["success"] == "true")
    p50, p95, p99 = (steady_ok[math.ceil(len(steady_ok) * q) - 1] if steady_ok else None for q in (0.50, 0.95, 0.99))
    after = database_counts()
    deltas = [x - y for x, y in zip(after, before, strict=True)]
    report = {"target_rps": rate, "sampling": "Java keep-alive; exact HTTP 302 and full Location assertions", "seed": seed, "warmup_s": warmup,
              "steady_s": steady, "steady_elapsed_mask": "relative to first request",
              "offered_rps": len(steady_rows) / steady, "success_rps": len(steady_ok) / steady,
              "steady_errors": len(steady_rows) - len(steady_ok), "steady_p50_ms": p50, "steady_p95_ms": p95, "steady_p99_ms": p99,
              "whole_successes": successful, "records_dedupe_daily_total": deltas,
              "lag_at_jmeter_exit": stop_lag, "pending_at_jmeter_exit": stop_pending,
              "backlog_at_jmeter_exit": stop_lag + stop_pending, "drain_after_jmeter_exit_s": round(drain, 3) if drain is not None else None,
              "backlog_samples": samples, "jtl": "pilot.jtl"}
    if ladder:
        stream_after = redis_counts()
        new_events, dead = (value - start for value, start in zip(stream_after, stream_before, strict=True))
        wrong = sum(row["responseCode"] == "302" and row["success"] != "true" for row in rows)
        last_send = max((int(row["timeStamp"]) for row in rows), default=0) / 1000
        last_positive = max((datetime.fromisoformat(sample["sampled_at"]).timestamp() for sample in samples
                             if sample["backlog"] > 0 and datetime.fromisoformat(sample["sampled_at"]).timestamp() >= last_send),
                            default=last_send)
        first_final_empty = next((datetime.fromisoformat(sample["sampled_at"]).timestamp() for sample in samples
                                  if sample["backlog"] == 0 and datetime.fromisoformat(sample["sampled_at"]).timestamp() >= last_positive),
                                 None)
        drained_since_stop = (round(max(0, (first_final_empty or time.time()) - last_send), 3)
                              if drain is not None and last_send else None)
        steady_start = first_millis / 1000 + warmup
        steady_tail = [sample["backlog"] for sample in samples if
                       steady_start + steady / 2 <= datetime.fromisoformat(sample["sampled_at"]).timestamp() <= steady_start + steady]
        quartile = max(1, len(steady_tail) // 4)
        baseline_tail = steady_tail[:quartile]
        end_tail = steady_tail[-quartile:]
        net = (sum(end_tail) / len(end_tail) - sum(baseline_tail) / len(baseline_tail)) if steady_tail else None
        tolerance = max(1, rate * .1)
        unexplained = new_events - successful
        gates = {"arrival": len(steady_rows) >= rate * steady * .98,
                 "redirect": bool(rows) and successful / len(rows) >= .999 and wrong == 0,
                 "tail": p99 is not None and p99 <= 100,
                 "backlog": len(steady_tail) >= 3 and net <= tolerance,
                 "accounted": drained_since_stop is not None and drained_since_stop <= 30 and dead == 0 and deltas == [new_events] * 4 and unexplained == 0,
                 "safe": safety_stop is None}
        report.update(gates=gates, passed=all(gates.values()), stop=safety_stop,
                      whole_sent=len(rows), steady_sent=len(steady_rows), wrong_target=wrong,
                      error_responses=dict(Counter(row["responseCode"] for row in rows if row["success"] != "true")),
                      planned_steady_arrivals=rate*steady, nominal_arrival_shortfall=max(0, rate*steady - len(steady_rows)),
                      stream_entries=new_events, new_dead_letters=dead, uncorrelated_http_stream_delta=unexplained,
                      sampled_drain_since_last_arrival_s=drained_since_stop,
                      steady_tail_change=net, steady_tail_samples=len(steady_tail), steady_tail_noise_tolerance=tolerance)
    (out / "pilot-summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if not ladder:
        assert deltas == [successful] * 4
        assert (len(steady_rows) - len(steady_ok)) / len(steady_rows) <= 0.005 and p99 <= 500
    return report


def run_ladder(out, jmeter, benchmark, weighted, rates, steady, seeds, batch_size,
               database_counts, redis_counts, backlog, metrics, diagnostics, wait_until):
    import psutil

    trials = []
    summary = {"rates": rates, "steady_seconds": steady, "seeds": seeds, "batch_size": batch_size,
               "host": {"system": platform.platform(), "cpu": platform.processor(), "logical_cpus": psutil.cpu_count(),
                        "memory_bytes": psutil.virtual_memory().total, "shared_host": True},
               "rounds": trials, "tested_lower_bound": None, "first_observed_failure": None}
    target = out / "ladder-summary.json"
    try:
        for rate in rates:
            for seed in seeds:
                label = f"{rate}-{seed}"
                trial = out / label
                trial.mkdir()
                result = run_trial(trial, jmeter, benchmark, weighted, rate, steady, seed, database_counts,
                                   backlog, wait_until, ladder=True, redis_counts=redis_counts, metrics=metrics, diagnostics=diagnostics)
                trials.append({key: value for key, value in result.items() if key != "backlog_samples"})
                if result["stop"] or result["wrong_target"] or result["drain_after_jmeter_exit_s"] is None:
                    break
            if len([row for row in trials if row["target_rps"] == rate and row["passed"]]) != len(seeds):
                summary["first_observed_failure"] = rate
                break
            summary["tested_lower_bound"] = rate
    finally:
        target.write_text(json.dumps(summary, indent=2), encoding="utf8")
    return summary
