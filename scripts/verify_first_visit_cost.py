"""Compare first visits to manually warmed and cold links inside an isolated fixture."""

from math import ceil
from random import Random
from secrets import token_hex
from statistics import median
from time import perf_counter
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from verify_local_http import NoRedirect, http_json


def first_visit_pilot(sql, redis, gateway_port, app_port):
    api = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    username = "pilot" + token_hex(3)
    secret = "Example!" + token_hex(8)
    http_json(api + "/user", {"username": username, "password": secret, "realName": "Pilot",
                             "phone": "13099887711", "mail": username + "@example.test"})
    tok = http_json(api + "/user/login", {"username": username, "password": secret})["token"]
    auth = {"username": username, "token": tok}
    gid = http_json(api + "/group", headers=auth)[0]["gid"]
    target = "https://example.test/first-visit"
    warm = Random(1001)
    opener = build_opener(NoRedirect())

    def sql_counts():
        result = sql("SHOW GLOBAL STATUS WHERE Variable_name IN ('Com_select','Com_insert')")
        counts = {name: int(count) for name, count in map(str.split, result.splitlines())}
        return counts["Com_select"], counts["Com_insert"]

    def now_ms(start):
        return round((perf_counter() - start) * 1000, 3)

    def read_http(link):
        start = perf_counter()
        try:
            with opener.open(Request(link, headers={"User-Agent": "Mozilla/5.0"}), timeout=10) as response:
                raise AssertionError(f"Unexpected HTTP {response.status}")
        except HTTPError as response:
            with response:
                assert response.code == 302 and response.headers["Location"] == target
                return now_ms(start)

    groups = {}
    first_counter = sql_counts()
    second_counter = sql_counts()
    counter_overhead = tuple(end - begin for begin, end in zip(first_counter, second_counter, strict=True))
    assert counter_overhead[1] == 0
    for visit_count in (2, 10, 20):
        cohort = {}
        order = [False, True]
        warm.shuffle(order)
        for kind in order:
            before = sql_counts()
            created = []
            for index in range(20):
                code = ("wh" if kind else "wc") + f"{visit_count:02d}{index:02d}"
                start = perf_counter()
                item = http_json(api + "/create", {"gid": gid, "customCode": code, "originUrl": target,
                                                "createdType": 1, "validDateType": 0, "describe": "First visit pilot"}, auth)
                create_ms = now_ms(start)
                parsed = urlsplit(item["fullShortUrl"])
                assert parsed.hostname == "127.0.0.1" and parsed.port == app_port
                cache_key = "short-link:goto:" + parsed.netloc + parsed.path
                assert redis("EXISTS", cache_key) == "0"
                created.append((item["fullShortUrl"], cache_key, create_ms))
            after_create = sql_counts()
            rows = []
            for index, (url, cache_key, create_ms) in enumerate(created):
                preheat_ms = None
                if kind:
                    start = perf_counter()
                    assert redis("SET", cache_key, target, "EX", "600") == "OK"
                    preheat_ms = now_ms(start)
                latency = read_http(url) if index < visit_count else None
                cached = kind or latency is not None
                rows.append({"create_ms": create_ms, "first_visit_ms": latency, "preheat_cli_ms": preheat_ms,
                             "cache_bytes": int(redis("MEMORY", "USAGE", cache_key)) if cached else 0})
            create_sql = tuple(end - begin - overhead
                               for begin, end, overhead in zip(before, after_create, counter_overhead, strict=True))
            read_sql = tuple(end - begin - overhead
                             for begin, end, overhead in zip(after_create, sql_counts(), counter_overhead, strict=True))
            assert create_sql[1] == 40 and read_sql == (0 if kind else visit_count * 2, 0), (create_sql, read_sql)
            latency = sorted(row["first_visit_ms"] for row in rows if row["first_visit_ms"] is not None)
            cohort["prewarmed_after_commit" if kind else "cold"] = {
                "created": len(rows), "visited": len(latency), "median_create_ms": median(row["create_ms"] for row in rows),
                "median_first_visit_ms": median(latency), "p99_first_visit_ms": latency[ceil(len(latency) * .99) - 1],
                "create_sql_select_insert": create_sql, "visit_sql_select_insert": read_sql,
                "unvisited_prewarmed": 20 - visit_count if kind else 0,
                "cache_bytes": sum(row["cache_bytes"] for row in rows), "observations": rows,
            }
        groups[f"visited_{visit_count * 5}_percent"] = cohort
    return {"arrival_seed": 1001, "generated_candidates": "explicit_custom_codes", "first_visits": 64,
            "method": "manual committed prewarm; CLI overhead separate; stats consumer paused for SQL attribution",
            "counter_sampling_overhead_select_insert": counter_overhead,
            "groups": groups, "mysql_version": sql("SELECT VERSION()")}
