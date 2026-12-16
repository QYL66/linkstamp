"""Run the existing open-model JMX against 100 links in a fresh local verification stack."""

import csv
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener

from verify_local_http import NoRedirect, http_json


def run_pilot(root, out, jmeter, app_port, gateway_port, inspect_redis, sql, wait_until, *,
              rate=8, steady=8, scenario="80/20", seeds=(1001,)):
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
    links = []
    with fixture.open("x", encoding="utf-8") as files:
        for index in range(100):
            link = http_json(api + "/create", {"gid": gid, "originUrl": "https://example.com/", "createdType": 1,
                             "customCode": f"pilot{index:03}", "validDateType": 0,
                             "describe": "local JMeter fixture"}, headers)["fullShortUrl"]
            url = urlsplit(link)
            assert url.hostname == "127.0.0.1" and url.port == app_port
            files.write(url.path + "\n")
            links.append(link)
    weighted = out / "hotspots.csv"
    benchmark = root / "docs/benchmark"
    flags = ["--single-hotspot"] if scenario == "single-95" else []
    subprocess.run([sys.executable, str(benchmark / "make_hotspot.py"), str(fixture), str(weighted), *flags],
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
            assert response.code == 302 and response.headers["Location"] == "https://example.com/"
            response.close()
        else:
            raise AssertionError("Fixture warm-up did not return 302")
    wait_until(lambda: backlog() == 0 and database_counts() == [100] * 4, 25, "drain the setup visits")
    rounds = []
    for seed in seeds:
        trial = out / str(seed)
        trial.mkdir()
        rounds.append(run_trial(trial, jmeter, benchmark, weighted, rate, steady, seed, database_counts, backlog, wait_until))
    return {"scenario": scenario, "rate": rate, "steady_seconds": steady, "warmed_fixture_links": len(links), "rounds": rounds}


def run_trial(out, jmeter, benchmark, weighted, rate, steady, seed, database_counts, backlog, wait_until):
    import psutil

    before = database_counts()
    jtl = out / "pilot.jtl"
    warmup, warmup_rate = (4, min(rate, 40)) if rate > 8 else (2, 5)
    args = [str(jmeter), "-n", "-t", str(benchmark / "LinkStamp.jmx"),
            "-q", str(benchmark / "cli.properties"), "-l", str(jtl), "-j", str(out / "jmeter.log"),
            f"-Jlinks={weighted}", "-JhttpImpl=Java", f"-JwarmupRate={warmup_rate}", f"-Jrate={rate}",
            f"-Jduration={steady}", f"-Jwarmup={warmup}", f"-Jseed={seed}"]
    config = {**os.environ, "JVM_ARGS": "-Dhttp.keepAlive=true -Dhttp.maxConnections=256"}
    samples = []
    with (out / "jmeter-console.log").open("wb") as log:
        with subprocess.Popen(args, cwd=out, env=config, stdout=log, stderr=subprocess.STDOUT,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            deadline = time.monotonic() + steady + 60
            try:
                while process.poll() is None:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("JMeter pilot exceeded its time budget")
                    lag, pending = backlog(split=True)
                    samples.append({"sampled_at": datetime.now(timezone.utc).isoformat(), "lag": lag, "pending": pending,
                                    "backlog": lag + pending, "host_cpu_percent": psutil.cpu_percent(),
                                    "host_memory_used_bytes": psutil.virtual_memory().used})
                    time.sleep(1)
                if process.returncode != 0:
                    raise RuntimeError(f"JMeter pilot returned {process.returncode}")
            finally:
                if process.poll() is None:
                    process.terminate()
    stop_lag, stop_pending = backlog(split=True)
    drain_start = time.monotonic()
    wait_until(lambda: backlog() == 0, 30, "pilot drain")
    drain = time.monotonic() - drain_start
    with jtl.open(encoding="utf-8-sig") as fp:
        rows = list(csv.DictReader(fp))
    first_millis = min(int(row["timeStamp"]) for row in rows)
    steady_rows = [row for row in rows if warmup * 1000 <= int(row["timeStamp"]) - first_millis
                   < (warmup + steady) * 1000]
    successful = sum(row["success"] == "true" for row in rows)
    steady_ok = sorted(int(row["elapsed"]) for row in steady_rows if row["success"] == "true")
    p95, p99 = (steady_ok[math.ceil(len(steady_ok) * q) - 1] for q in (0.95, 0.99))
    after = database_counts()
    deltas = [x - y for x, y in zip(after, before, strict=True)]
    report = {"target_rps": rate, "sampling": "Java keep-alive; exact HTTP 302 and full Location assertions", "seed": seed, "warmup_s": warmup,
              "steady_s": steady, "steady_elapsed_mask": "relative to first request",
              "offered_rps": len(steady_rows) / steady, "success_rps": len(steady_ok) / steady,
              "steady_errors": len(steady_rows) - len(steady_ok), "steady_p95_ms": p95, "steady_p99_ms": p99,
              "whole_successes": successful, "records_dedupe_daily_total": deltas,
              "lag_at_jmeter_exit": stop_lag, "pending_at_jmeter_exit": stop_pending,
              "backlog_at_jmeter_exit": stop_lag + stop_pending, "drain_after_jmeter_exit_s": round(drain, 3),
              "backlog_samples": samples, "jtl": "pilot.jtl"}
    (out / "pilot-summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert deltas == [successful] * 4
    assert (len(steady_rows) - len(steady_ok)) / len(steady_rows) <= 0.005 and p99 <= 500
    return report
