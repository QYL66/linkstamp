"""Summarize the paired Bloom-versus-unique-index creation fixture."""

from collections import Counter
import json
from math import ceil
from pathlib import Path
import shutil
from subprocess import run
from zipfile import ZipFile


def creation_bloom(out, jar, gateway_port, app_port, redis_port, mysql_port):
    lib = out / "fixture-classpath"
    lib.mkdir()
    with ZipFile(jar) as archive:
        for entry in archive.namelist():
            if entry.startswith("BOOT-INF/lib/") and entry.endswith(".jar"):
                with archive.open(entry) as source, (lib / Path(entry).name).open("wb") as target:
                    shutil.copyfileobj(source, target)
    with (out / "bloom-driver.log").open("wb") as log:
        run(["java", "-Dfile.encoding=UTF-8", "-cp", str(lib / "*"),
             str(Path(__file__).with_name("VerifyBloomCreation.java")), str(gateway_port), str(app_port),
             str(redis_port), str(mysql_port), str(out)], check=True, timeout=120, stdout=log, stderr=log)
    blocks = [json.loads(line) for line in (out / "bloom-blocks.jsonl").read_bytes().splitlines()]
    raw = [json.loads(line) for line in (out / "bloom-requests.jsonl").read_bytes().splitlines()]
    results = {}
    for scenario in sorted({block["scenario"] for block in blocks}):
        results[scenario] = {}
        for arm in ("Bloom", "Index"):
            subset = [block for block in blocks if block["scenario"] == scenario and block["arm"] == arm]
            rows = [item for item in raw if item["scenario"] == scenario and item["arm"] == arm]
            assert len(subset) == 3 and len(rows) == 180
            latencies = sorted(item["elapsed_ms"] for item in rows)
            created = sum(block["created"] for block in subset)
            sql = Counter()
            redis = Counter()
            for block in subset:
                sql.update(block["sql"])
                redis.update(block["redis_commands_serverwide"])
            tps = created / (sum(block["elapsed_ms_sum"] for block in subset) / 1000)
            results[scenario][arm] = {
                "requests": len(rows), "success": created, "final_errors": len(rows) - created,
                "single_in_flight_creates_per_s": round(tps, 3),
                "p50_p95_p99_ms": [round(latencies[ceil(len(rows) * q) - 1], 3) for q in (0.5, 0.95, 0.99)],
                "candidate_skipped_by_bloom": sum(block["bloom_skips"] for block in subset),
                "candidate_bloom_checks": sum(block["candidate_checks"] for block in subset),
                "candidate_bloom_ms_per_success": round(sum(block["precheck_ms"] for block in subset) / created, 3),
                "candidate_retry": sum(item["injected_collision"] for item in rows),
                "mysql_unique_rejections": sum(block["mysql_duplicate_errors"] for block in subset),
                "http_per_success": sum(row["http_attempts"] for row in rows) / created,
                "sql": dict(sql), "sql_per_success": {key: value / created for key, value in sql.items()},
                "redis_serverwide_per_success": round((sum(redis.values()) - redis.get("info", 0)) / created, 3),
                "redis_serverwide": dict(redis),
            }
    return {"scope": "single-client candidate replay through live custom-code creation transaction",
            "fixed_conditions": "same account/group/database, candidate pattern, indexes, locks, cache and limits",
            "seed": 1215, "results": results, "blocks": "bloom-blocks.jsonl", "requests": "bloom-requests.jsonl"}
