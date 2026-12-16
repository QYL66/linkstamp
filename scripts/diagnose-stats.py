"""Sample LinkStamp consumer progress via a local Redis and Actuator."""

import argparse
from datetime import datetime, timezone
import json
import subprocess
import time
from urllib.request import urlopen

STREAM = "short-link:stats-stream"
GROUP = STREAM + ":only-group"


def classify(before, after):
    positive = all((row["lag"] or 0) + row["pending"] > 0 for row in (before, after))
    progressed = any(after[key] > before[key] for key in ("last_commit", "last_ack"))
    if positive and not progressed:
        return "backlog_without_observed_progress"
    if not (after["pending"] or after["lag"]):
        return "unknown_lag" if after["lag"] is None else "empty"
    return "progress" if progressed else "backlog"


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
    assert classify(idle, idle) == "empty"
    assert classify(idle, queued) == "backlog"
    assert classify(queued, queued) == "backlog_without_observed_progress"
    assert classify(queued, {**queued, "last_ack": 100}) == "progress"
    assert classify(idle, {**idle, "lag": None}) == "unknown_lag"
    print("PASS: idle, growing backlog, stalled backlog, progress, unknown lag")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-cli", default="redis-cli")
    parser.add_argument("--redis-port", type=int, default=36371)
    parser.add_argument("--app-port", type=int, default=38003)
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--self-check", action="store_true")
    options = parser.parse_args()
    if not 0 < options.interval <= 60:
        parser.error("--interval must be between 0 and 60 seconds")
    if options.self_check:
        self_check()
    else:
        start = sample(options)
        time.sleep(options.interval)
        finish = sample(options)
        print(json.dumps({"first": start, "second": finish, "state": classify(start, finish)}, indent=2))
