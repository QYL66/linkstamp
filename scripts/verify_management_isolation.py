"""Exercise authenticated and anonymous quotas on a fresh loopback gateway."""

import json
from datetime import datetime, timezone, timedelta
from secrets import token_hex
from urllib.parse import urlencode
from urllib.request import Request, build_opener


def management_isolation(redis, wait_until, gateway_port, expected, isolation=None):
    base = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    anonymous = [build_opener(), build_opener()]
    prefix = "short-link:user-flow-risk-control:"

    def request(path, payload=None, auth=None, browser=0):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        with anonymous[browser].open(Request(base + path, data,
                                    {"Content-Type": "application/json", **(auth or {})}), timeout=10) as response:
            return response.status, json.load(response)

    def account(name, phone):
        secret = "Example!" + token_hex(8)
        assert request("/user", {"username": name, "password": secret, "realName": "Local fixture",
                                 "phone": phone, "mail": name + "@example.test"})[1]["code"] == "0"
        result = request("/user/login", {"username": name, "password": secret})[1]
        assert result["code"] == "0", result
        return {"username": name, "token": result["data"]["token"]}

    for name in ("other", "anonymous"):
        redis("DEL", prefix + name)
    other = account("other", "13001010001")
    second = account("local" + token_hex(3), "13001010002")
    second_gid = request("/group", auth=second)[1]["data"][0]["gid"]
    for name in ("other", "anonymous", "user:other"):
        redis("DEL", prefix + name)
    public = "/user/has-username?username=unusedalias"
    anon_key = prefix + ("anonymous" if expected == "fixed" else "other")
    for i in range(5):
        assert request(public, browser=i % 2)[1]["code"] == "0"
        if i == 0:
            initial_ttl = int(redis("PTTL", anon_key))
    status, blocked = request(public, browser=1)
    assert status == 200 and blocked["code"] != "0"
    assert int(redis("GET", anon_key)) == 6 and 0 < int(redis("PTTL", anon_key)) <= initial_ttl
    logged_in = request("/group", auth=other)[1]["code"]
    assert (logged_in == "0") == (expected == "fixed"), logged_in
    assert request("/group", auth=second)[1]["code"] == "0"
    wait_until(lambda: redis("EXISTS", anon_key) == "0", 12, "anonymous quota window expired")
    assert request(public, browser=1)[1]["code"] == "0"
    assert request("/group", auth=other)[1]["code"] == "0"
    query = urlencode({"gid": second_gid, "startDate": "2026-05-02 00:00:00", "endDate": "2026-05-02 23:59:59"})
    denies_foreign = request("/stats/group?" + query, auth=other)[1]["code"] != "0"
    assert denies_foreign
    result = {"two_anonymous_clients_share_budget": True, "limit": 5, "rejected_request_http": status,
            "anonymous_ttl_after_first_ms": initial_ttl, "same_name_account_allowed": logged_in == "0",
            "different_account_allowed": True, "next_window_allowed": True, "foreign_group_stats_denied": True}
    if expected == "fixed" and isolation:
        proxy, sql, add_event = isolation
        wait_until(lambda: redis("EXISTS", anon_key) == "0", 12, "fresh anonymous window for error injection")
        failed_redis = proxy.arm((b"EVAL", b"EVALSHA"), anon_key.encode(), "reject")
        fault_http, fault_body = request(public)
        failed_redis.wait()
        assert fault_http == status and fault_body["code"] == blocked["code"]
        assert redis("EXISTS", anon_key) == "0"
        assert request(public)[1]["code"] == "0" and redis("GET", anon_key) == "1"

        gids = (request("/group", auth=other)[1]["data"][0]["gid"], second_gid)
        ids = []
        for index, (person, gid) in enumerate(zip((other, second), gids, strict=True)):
            own_link = request("/create", {"gid": gid, "originUrl": "https://example.test/private-fixture",
                              "customCode": f"isolar{index}", "describe": "Isolated account", "createdType": 1,
                              "validDateType": 0}, auth=person)[1]
            assert own_link["code"] == "0", own_link
            timestamp = datetime(2026, 5, 2, 12, tzinfo=timezone(timedelta(hours=8)))
            payload = {"fullShortUrl": own_link["data"]["fullShortUrl"].removeprefix("http://"),
                       "uv": "same-visitor-id", "remoteAddr": "192.0.2.30", "os": "Windows", "browser": "Chrome",
                       "device": "PC", "network": "WIFI", "currentDate": int(timestamp.timestamp() * 1000)}
            ids.append(add_event(json.dumps(payload).encode()))
        ids_sql = ",".join(f"'{stream_id}'" for stream_id in ids)
        wait_until(lambda: sql(f"SELECT COUNT(*) FROM t_link_stats_event WHERE stream_id IN ({ids_sql})") == "2",
                   15, "two isolated visits committed")
        accounts = []
        for person, own_gid, foreign_gid in ((other, gids[0], gids[1]), (second, gids[1], gids[0])):
            for target, allowed in ((own_gid, True), (foreign_gid, False)):
                params = urlencode({"gid": target, "startDate": "2026-05-02 00:00:00", "endDate": "2026-05-02 23:59:59"})
                read = request("/stats/group?" + params, auth=person)[1]
                assert (read["code"] == "0") == allowed, read
                if allowed:
                    numbers = [read["data"][field] for field in ("pv", "uv", "uip")]
                    assert numbers == [1, 1, 1], read
                    accounts.append(numbers)
        result.update(redis_fault_preserved_client_code=True, redis_fault_consumed_no_quota=True,
                      next_after_fault_allowed=True, same_visitor_per_account_pv_uv_uip=accounts)
    return result
