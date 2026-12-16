"""Reconcile the dashboard against an independent fixture in the disposable stack."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
from secrets import token_hex
from urllib.parse import urlencode, urlsplit

from verify_local_http import http_json


def visitor_dashboard(sql, redis, wait_until, port, expected, browser=None):
    base = f"http://127.0.0.1:{port}/api/short-link/admin/v1"
    username = "uv" + token_hex(4)
    password = "Example!" + token_hex(6)
    http_json(base + "/user", {"username": username, "password": password,
                              "realName": "Regression", "phone": "130" + str(int(username[2:], 16))[-8:].zfill(8),
                              "mail": username + "@example.test"})
    token = http_json(base + "/user/login", {"username": username, "password": password})["token"]
    headers = {"username": username, "token": token}
    gid = http_json(base + "/group", headers=headers)[0]["gid"]
    link = http_json(base + "/create", {"originUrl": "https://example.test/dashboard", "gid": gid,
                                      "createdType": 1, "validDateType": 0, "describe": "Visitor dashboard"},
                     headers=headers)["fullShortUrl"]
    url = urlsplit(link)
    short = url.netloc + url.path
    start, end = "2026-05-02 00:00:00", "2026-05-03 23:59:59"
    events = []

    def insert(rows):
        events.extend(rows)
        ids = []
        for visitor, at, ip in rows:
            timestamp = datetime.fromisoformat(at).replace(tzinfo=timezone(timedelta(hours=8)))
            payload = json.dumps({"fullShortUrl": short, "uv": visitor, "remoteAddr": ip, "os": "Windows",
                                  "browser": "Chrome", "device": "PC", "network": "WIFI",
                                  "currentDate": int(timestamp.timestamp() * 1000)}, separators=(",", ":"))
            ids.append(redis("EVAL", "return redis.call('XADD',KEYS[1],'*','statsRecord',ARGV[1])",
                             "1", "short-link:stats-stream", stdin=payload.encode("utf-8")))
        joined = ",".join(f"'{item}'" for item in ids)
        wait_until(lambda: sql(f"SELECT COUNT(*) FROM t_link_stats_event WHERE stream_id IN ({joined})") == str(len(ids)),
                   15, "synthetic visits durable in MySQL")

    def request(path, **extra):
        params = {"gid": gid, "fullShortUrl": short, "enableStatus": 0, "startDate": start, "endDate": end, **extra}
        return http_json(base + path + "?" + urlencode(params), headers=headers)

    def read(name):
        first = {}
        active = defaultdict(list)
        for visitor, at, ip in events:
            if at < "2026-05-04 00:00:00":
                first[visitor] = min(first.get(visitor, at), at)
            if start <= at < "2026-05-04 00:00:00":
                active[visitor].append(ip)
        labels = {visitor: "老访客" if first[visitor] < start else "新访客" for visitor in active}
        gold = {"newUser": list(labels.values()).count("新访客"), "oldUser": list(labels.values()).count("老访客")}
        summary = request("/stats")
        counts = {row["uvType"]: row["cnt"] for row in summary["uvTypeStats"]}
        details = request("/stats/access-record", current=1, size=10)
        observed = {row["user"]: row["uvType"] for row in details["records"]}
        totals = [summary[key] for key in ("pv", "uv", "uip")]
        assert totals == [sum(map(len, active.values())), len(active),
                          len({ip for ips in active.values() for ip in ips})], (name, totals)
        assert observed == labels, (name, observed, labels)
        if expected == "fixed":
            assert counts == gold, (name, counts, gold)
        return {"case": name, "pvuvi": totals, "actual": counts, "expected": gold, "labels": observed}

    insert([(visitor, f"2026-05-0{day} 12:00:00", "192.0.2.1")
            for visitor, days in {"A": [2, 3], "B": [1, 2], "C": [1, 4], "D": [3]}.items() for day in days])
    result = [read("initial")]
    insert([("D", "2026-05-04 00:00:00", "192.0.2.1")])
    result.append(read("future_event"))
    insert([("A", "2026-05-01 23:59:59", "192.0.2.1")])
    result.append(read("late_history"))
    if expected == "legacy":
        assert [row["actual"] for row in result] == [{"newUser": 1, "oldUser": 3},
                                                    {"newUser": 0, "oldUser": 4},
                                                    {"newUser": 0, "oldUser": 4}], result
    else:
        for name, left, right, categories in (
            ("only_returning", "2026-05-04 00:00:00", "2026-05-04 23:59:59", {"newUser": 0, "oldUser": 2}),
            ("boundary_only", "2026-05-04 00:00:00", "2026-05-04 00:00:00", {"newUser": 0, "oldUser": 1}),
        ):
            measured = request("/stats", startDate=left, endDate=right)
            counts = {row["uvType"]: row["cnt"] for row in measured["uvTypeStats"]}
            assert counts == categories, (name, counts)
            result.append({"case": name, "actual": counts})
        assert request("/stats", startDate="2026-05-06 00:00:00", endDate="2026-05-06 23:59:59") is None
        result.append({"case": "empty_window", "summary": None})
        paging = [(f"P{i:02}", "2026-05-02 00:00:00", f"192.0.2.{i+2}") for i in range(25)]
        insert(paging)
        single_second = request("/stats", startDate=start, endDate=start)
        counts = {row["uvType"]: row["cnt"] for row in single_second["uvTypeStats"]}
        assert counts == {"newUser": 25, "oldUser": 0} and single_second["uv"] == 25, counts
        result.append({"case": "only_new_at_boundary", "actual": counts})
        for route in ("/stats/access-record", "/stats/access-record/group"):
            pages = [request(route, startDate=start, endDate=start, current=page, size=10) for page in range(1, 4)]
            ids = [row["user"] for page in pages for row in page["records"]]
            assert len(set(ids)) == len(ids) == 25 and all(int(page["total"]) == 25 for page in pages), ids
            again = request(route, startDate=start, endDate=start, current=1, size=10)
            assert [row["user"] for row in again["records"]] == ids[:10], route
            result.append({"case": route, "same_second_unique": len(set(ids)), "page_sizes": [10, 10, 5]})
        plans = {
            "min_having": f"SELECT user,MIN(create_time) FROM t_link_access_logs WHERE full_short_url='{short}' "
                          "AND del_flag=0 AND create_time<'2026-05-04' GROUP BY user "
                          "HAVING MAX(create_time)>='2026-05-02'",
            "window_then_exists": f"SELECT a.user,EXISTS(SELECT 1 FROM t_link_access_logs p WHERE "
                                  f"p.full_short_url='{short}' AND p.user=a.user AND p.del_flag=0 "
                                  "AND p.create_time<'2026-05-02') FROM (SELECT DISTINCT user FROM t_link_access_logs "
                                  f"WHERE full_short_url='{short}' AND del_flag=0 "
                                  "AND create_time>='2026-05-02' AND create_time<'2026-05-04') a",
        }
        result.append({"case": "sql_plans_single_link", "plans": {
            name: sql("EXPLAIN ANALYZE " + query).replace(short, "[fixture-link]")
            for name, query in plans.items()
        }})
        if browser:
            result.append({"case": "real_console_browser", **browser(headers)})
    return result
