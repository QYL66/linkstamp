"""Sample LinkStamp consumer progress via a local Redis and Actuator."""

import argparse
from datetime import datetime, timezone
import json
import subprocess
import time
from urllib.request import urlopen

STREAM = "short-link:stats-stream"
GROUP = STREAM + ":only-group"


def has_backlog(row):
    return (row["lag"] or 0) + row["pending"] > 0


def classify(samples, stall_after):
    after = samples[-1][1]
    if not has_backlog(after):
        return "unknown_lag" if after["lag"] is None else "empty"
    start = None
    previous = None
    state = "backlog"
    for observed_at, row in samples:
        if previous is not None:
            deltas = [row[key] - previous[key] for key in ("last_commit", "last_ack")]
            if min(deltas) < 0:
                start, state = None, "metrics_reset"
            elif max(deltas) > 0:
                start, state = None, "progress"
        if not has_backlog(row):
            start, state = None, "backlog"
        elif start is None:
            start = observed_at
        previous = row
    if samples[-1][0] - start >= stall_after:
        return "backlog_without_observed_progress"
    return state


def observe(options):
    start = time.monotonic()
    end = start + max(options.interval, options.stall_after)
    rows = []
    while True:
        row = sample(options)
        measured = time.monotonic()
        rows.append((measured, row))
        # Use the first completed sample as the start of the observed backlog.
        end = max(end, rows[0][0] + options.stall_after)
        if measured >= end:
            return {"first": rows[0][1], "second": row, "sample_count": len(rows),
                    "observed_seconds": round(measured - rows[0][0], 3),
                    "state": classify(rows, options.stall_after)}
        time.sleep(min(options.interval, end - measured))


def sample(options):
    redis_cli = [options.redis_cli, "-h", "127.0.0.1", "-p", str(options.redis_port), "-3", "--json"]

    def redis(*args):
        return json.loads(subprocess.check_output([*redis_cli, *args], timeout=5))

    def metric(name):
        with urlopen(f"http://127.0.0.1:{options.app_port}/actuator/metrics/linkstamp.stats.last." + name,
                     timeout=5) as response:
            return json.load(response)["measurements"][0]["value"]

    state = next(row for row in redis("XINFO", "GROUPS", STREAM) if row["name"] == GROUP)
    pending = redis("XPENDING", STREAM, GROUP, "-", "+", "100")
    return {"sampled_at": datetime.now(timezone.utc).isoformat(), "lag": state["lag"],
            "pending": state["pending"], "pending_sample_size": len(pending),
            "oldest_sampled_pending_idle_ms": max((row[2] for row in pending), default=None),
            "last_commit": metric("commit"), "last_ack": metric("ack")}


def self_check():
    idle = {"lag": 0, "pending": 0, "last_commit": 0, "last_ack": 0}
    queued = {**idle, "lag": 10, "pending": 3}
    progress = {**queued, "last_ack": 100}
    unknown = {**idle, "lag": None}
    assert classify([(0, idle), (30, idle)], 30) == "empty"
    assert classify([(0, idle), (30, queued)], 30) == "backlog"
    assert classify([(0, queued), (5, queued)], 30) == "backlog"
    assert classify([(0, queued), (30, queued)], 30) == "backlog_without_observed_progress"
    assert classify([(0, queued), (5, idle), (30, queued)], 30) == "backlog"
    assert classify([(0, queued), (15, progress), (30, progress)], 30) == "progress"
    assert classify([(0, progress), (30, queued)], 30) == "metrics_reset"
    assert classify([(0, queued), (5, unknown), (30, queued)], 30) == "backlog"
    assert classify([(0, idle), (30, unknown)], 30) == "unknown_lag"
    print("PASS: idle, short backlog, persistent backlog, interruption, progress, reset and unknown lag")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-cli", default="redis-cli")
    parser.add_argument("--redis-port", type=int, default=36371)
    parser.add_argument("--app-port", type=int, default=38003)
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--stall-after", type=float, default=30, help="Seconds of observed backlog without progress")
    parser.add_argument("--self-check", action="store_true")
    options = parser.parse_args()
    if not 0 < options.interval <= 60:
        parser.error("--interval must be between 0 and 60 seconds")
    if not 0 < options.stall_after <= 300:
        parser.error("--stall-after must be between 0 and 300 seconds")
    if options.self_check:
        self_check()
    else:
        print(json.dumps(observe(options), indent=2))
