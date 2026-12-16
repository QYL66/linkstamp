"""Recalculate the three historical 500 RPS confirmation runs from committed observations."""

import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
from statistics import median


SOURCE = Path(__file__).resolve().parents[1] / "docs/benchmark/batch-jmeter-summary.csv"
COUNTS = ("visits", "dedupe_events", "daily_pv", "total_pv")


def check(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = [row for row in csv.DictReader(source) if row["variant"] == "batch-500-confirm"]
    if sorted(row["seed"] for row in rows) != ["1001", "2002", "3003"]:
        raise ValueError("Expected exactly one confirmation run per seed")
    if len({(row["campaign"], row["aggregation_jar_sha256"], row["http_implementation"], row["rate"])
            for row in rows}) != 1 or any(row["rate"] != "500" or row["abort"] for row in rows):
        raise ValueError("Confirmation runs are not comparable or did not finish")
    runs = []
    for row in rows:
        numbers = {key: int(row[key]) for key in (
            "steady_ok", "all_successes", "errors", "p99_ms", "stop_lag", "stop_pending",
            "stop_backlog", "final_backlog", "dead_letters", *COUNTS)}
        if (round(numbers["steady_ok"] / 60, 3) != float(row["success_rps"])
                or numbers["steady_ok"] > numbers["all_successes"]
                or numbers["stop_backlog"] != numbers["stop_lag"] + numbers["stop_pending"]
                or any(numbers[count] != numbers["all_successes"] for count in COUNTS)
                or row["reconciled"] != "True"):
            raise ValueError(f"Denominator, backlog or four-way reconciliation mismatch for seed {row['seed']}")
        runs.append({"seed": int(row["seed"]), **numbers, "drain_seconds": float(row["drain_seconds"]),
                     "steady_rps": numbers["steady_ok"] / 60})
    return {"source_sha256": sha256(path.read_bytes()).hexdigest(), "steady_seconds_per_run": 60,
            "jar_sha256": rows[0]["aggregation_jar_sha256"], "http_implementation": rows[0]["http_implementation"],
            "runs": runs, "steady_successes": sum(run["steady_ok"] for run in runs),
            "whole_run_successes": sum(run["all_successes"] for run in runs),
            "errors": sum(run["errors"] for run in runs),
            "median_of_run_p99_ms": median(run["p99_ms"] for run in runs),
            "whole_run_deltas": {key: sum(run[key] for run in runs) for key in COUNTS}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=SOURCE)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = json.dumps(check(args.input), indent=2) + "\n"
    if args.out:
        with args.out.open("x", encoding="utf-8") as output:
            output.write(report)
    else:
        print(report, end="")
