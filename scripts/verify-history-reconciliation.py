"""Verify historical reconciliation with generated records in a disposable MySQL 8 container."""

import argparse
import csv
from hashlib import sha256
import io
import json
from pathlib import Path
import re
from secrets import token_hex
import subprocess
from time import monotonic, sleep


ROOT = Path(__file__).resolve().parents[1]
DATABASE = "linkstamp_history_fixture"
TABLES = ("t_link_access_logs", "t_link_access_stats", "t_link_stats_today")
LOWER = "example.test/casea"
UPPER = "example.test/CaseA"


def command(*args, sql=None):
    return subprocess.run(args, input=sql.encode() if sql is not None else None,
                          capture_output=True, check=True, timeout=180).stdout


def digest(value):
    return sha256(value.encode()).hexdigest()


def legacy_tables():
    schema = (ROOT / "resources/database/link.sql").read_text(encoding="utf-8")
    return "\n".join(re.search(rf"(?ms)^CREATE TABLE `{table}`\s*\(.*?^\) ENGINE=[^;]+;", schema)[0]
                      .replace("utf8mb4_bin", "utf8mb4_0900_ai_ci") for table in TABLES)


def fixture():
    visits = [
        (LOWER, "v1", "192.0.2.1", "02 09:00:00", 0),
        (LOWER, "v1", "192.0.2.1", "02 11:00:00", 0),
        (LOWER, "v2", "192.0.2.1", "02 11:01:00", 0),
        (UPPER, "v1", "192.0.2.1", "02 09:00:00", 0),
        (UPPER, "v1", "192.0.2.2", "02 11:00:00", 0),
        (LOWER, "deleted", "192.0.2.9", "02 11:00:00", 1),
        ("example.test/other", "other", "192.0.2.9", "02 09:00:00", 0),
        (LOWER, "v1", "192.0.2.1", "03 09:00:00", 0),
        (LOWER, "", "", "03 10:00:00", 0),
        (LOWER, "v3", "192.0.2.3", "04 09:00:00", 0),
        (LOWER, "v3", "192.0.2.3", "05 09:00:00", 0),
        (LOWER, "v4", "192.0.2.4", "07 00:00:00", 0),
    ]
    rows = ",".join(f"('{url}','{visitor}','{ip}','2026-05-{when}',{deleted})"
                    for url, visitor, ip, when, deleted in visits)
    daily = ",".join(f"('{LOWER}','2026-05-{day:02}',{pv},{pv},{pv},0)"
                     for day, pv in ((2, 5), (3, 2), (4, 2), (6, 1), (7, 1)))
    return (f"INSERT INTO t_link_access_logs(full_short_url,`user`,ip,create_time,del_flag) VALUES {rows};\n"
            f"INSERT INTO t_link_stats_today(full_short_url,`date`,today_pv,today_uv,today_uip,del_flag) VALUES {daily};\n"
            f"INSERT INTO t_link_access_stats(full_short_url,`date`,pv,uv,uip,`hour`,del_flag) "
            f"VALUES ('{LOWER}','2026-05-02',2,1,1,9,0),('{LOWER}','2026-05-02',3,1,1,11,0);")


def verify(mysql):
    source = (ROOT / "scripts/reconcile-short-code-history.sql").read_text(encoding="utf-8")
    mysql(legacy_tables() + "\n" + fixture())
    digest_rows = "\n".join(f"SELECT * FROM {table} ORDER BY id;" for table in TABLES)
    before = sha256(mysql(digest_rows)).hexdigest()

    def replay(first, until, folded=digest(LOWER)):
        data = mysql(f"SET @history_from='{first}',@history_until='{until}',@history_folded_url_sha256='{folded}';\n{source}")
        return list(csv.DictReader(io.StringIO(data.decode()), delimiter="\t"))

    rows = replay("2026-05-02", "2026-05-07")
    coverage = {row["event_day"]: row for row in rows if row["bucket"] == "folded-coverage"}
    expected_days = {
        "2026-05-02": ("5", "5", "pv_reconciled_review_source_coverage"),
        "2026-05-03": ("2", "2", "identity_missing"),
        "2026-05-04": ("1", "2", "retained_pv_mismatch"),
        "2026-05-05": ("1", "NULL", "stored_daily_missing"),
        "2026-05-06": ("0", "1", "retained_pv_mismatch"),
    }
    assert {day: tuple(row[key] for key in ("retained_pv", "stored_pv", "coverage"))
            for day, row in coverage.items()} == expected_days
    assert coverage["2026-05-03"]["missing_visitor_rows"] == coverage["2026-05-03"]["missing_ip_rows"] == "1"
    exact = {(row["exact_url_sha256"], row["event_day"], row["bucket"], row["event_hour"]):
             tuple(map(int, (row["retained_pv"], row["retained_uv"], row["retained_uip"])))
             for row in rows if row["bucket"] != "folded-coverage"}
    assert {key: value for key, value in exact.items() if key[1] == "2026-05-02"} == {
        (digest(LOWER), "2026-05-02", "exact-day", "NULL"): (3, 2, 1),
        (digest(UPPER), "2026-05-02", "exact-day", "NULL"): (2, 1, 2),
        (digest(LOWER), "2026-05-02", "exact-hour", "9"): (1, 1, 1),
        (digest(LOWER), "2026-05-02", "exact-hour", "11"): (2, 1, 0),
        (digest(UPPER), "2026-05-02", "exact-hour", "9"): (1, 1, 1),
        (digest(UPPER), "2026-05-02", "exact-hour", "11"): (1, 0, 1),
    }
    assert exact[(digest(LOWER), "2026-05-03", "exact-day", "NULL")] == (2, 1, 1)
    assert not replay("2026-05-02", "2026-05-02")
    assert not replay("2026-05-03", "2026-05-02")
    assert not replay("2026-04-01", "2026-05-07")
    assert not replay("2026-05-02", "2026-05-07", "unusable")
    assert not replay("2026-05-02", "2026-05-07", "0" * 64)
    assert replay("2026-05-02", "2026-05-07") == rows
    assert sha256(mysql(digest_rows)).hexdigest() == before
    return {"result": "pass", "case_variants": 2, "coverage_days": len(coverage),
            "coverage_statuses": sorted({row["coverage"] for row in coverage.values()}),
            "date_and_scope_guards": 5, "source_and_aggregates_unchanged": True}


def run(image):
    name = "linkstamp-history-" + token_hex(6)
    command("docker", "run", "--rm", "-d", "--name", name, "--network", "none", "--tmpfs",
            "/var/lib/mysql:rw,size=512m", "--env", "MYSQL_ALLOW_EMPTY_PASSWORD=1", "--env",
            "MYSQL_DATABASE=" + DATABASE, image)

    def mysql(sql):
        return command("docker", "exec", "-i", name, "mysql", "--no-defaults", "--protocol=tcp", "-h127.0.0.1",
                       "-uroot", "--default-character-set=utf8mb4", "--batch", "--raw", DATABASE, sql=sql)

    try:
        deadline = monotonic() + 90
        while True:
            try:
                mysql("SELECT 1;")
                break
            except subprocess.CalledProcessError:
                if monotonic() >= deadline:
                    raise RuntimeError("Disposable MySQL did not become ready") from None
                sleep(1)
        return verify(mysql)
    finally:
        command("docker", "stop", "--time", "10", name)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--image", default="mysql:8.0", help="MySQL 8 image for the disposable container")
    args = cli.parse_args()
    print(json.dumps(run(args.image), ensure_ascii=False, indent=2))
