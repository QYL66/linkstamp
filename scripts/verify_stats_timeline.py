"""Check late arrivals across a physical group move with browser-scoped cookies."""

from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
import json
from secrets import token_hex
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

from verify_local_http import NoRedirect, http_json


def late_timeline(sql, append, wait_until, gateway_port):
    base = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    username = "delay" + token_hex(3)
    password = "Fixture!" + token_hex(6)
    http_json(base + "/user", {"username": username, "password": password, "realName": "Local fixture",
                              "phone": "13099881126", "mail": username + "@example.test"})
    token = http_json(base + "/user/login", {"username": username, "password": password})["token"]
    auth = {"username": username, "token": token}
    home_gid = http_json(base + "/group", headers=auth)[0]["gid"]
    target = "https://example.test/timeline"
    create = {"gid": home_gid, "originUrl": target, "createdType": 1, "validDateType": 0, "describe": "Late timeline"}
    link1, link2 = [http_json(base + "/create", create, auth)["fullShortUrl"] for _ in range(2)]
    full1, full2 = [link.removeprefix("http://") for link in (link1, link2)]

    jar = CookieJar()
    browser = build_opener(NoRedirect(), HTTPCookieProcessor(jar))
    for link in (link1, link2):
        try:
            browser.open(Request(link, headers={"User-Agent": "Mozilla/5.0"}), timeout=10)
        except HTTPError as response:
            with response:
                assert response.code == 302 and response.headers["Location"] == target
        else:
            raise AssertionError("Expected 302")
    ids = {cookie.path: cookie.value for cookie in jar if cookie.name == "uv"}
    visitor1, visitor2 = [ids[urlsplit(link).path] for link in (link1, link2)]
    assert visitor1 != visitor2
    wait_until(lambda: sql(f"SELECT COUNT(*) FROM t_link_access_logs WHERE full_short_url IN ('{full1}', '{full2}')") == "2",
               15, "two setup visits from the same browser")

    def event(full, visitor, timestamp):
        at = datetime.fromisoformat(timestamp).replace(tzinfo=timezone(timedelta(hours=8)))
        row = {"fullShortUrl": full, "uv": visitor, "remoteAddr": "192.0.2.55", "os": "Windows",
               "browser": "Chrome", "device": "PC", "network": "WIFI", "currentDate": int(at.timestamp() * 1000)}
        record = append(json.dumps(row, separators=(",", ":")).encode("utf-8"))
        wait_until(lambda: sql(f"SELECT COUNT(*) FROM t_link_stats_event WHERE stream_id='{record}'") == "1",
                   10, "event committed")

    def link_row():
        parts = " UNION ALL ".join(f"SELECT {i},total_pv,total_uv,total_uip FROM t_link_{i} "
                                   f"WHERE full_short_url='{full1}' AND del_flag=0" for i in range(16))
        return list(map(int, sql(parts).split()))

    def move(source, destination):
        http_json(base + "/update", {"fullShortUrl": full1, "gid": destination, "originGid": source,
                                     "originUrl": target, "validDateType": 0, "describe": "Late timeline"}, auth)

    def stats(gid, section):
        params = {"gid": gid, "startDate": "2026-05-02 00:00:00", "endDate": "2026-05-03 23:59:59",
                  "fullShortUrl": full1, "enableStatus": 0}
        return http_json(base + section + "?" + urlencode(params), headers=auth)

    def score(row):
        return [row["pv"], row["uv"], row["uip"]]

    # Model the true timestamps, holding L1's first-day visit until the next-day visit commits.
    event(full2, visitor2, "2026-05-02 23:59:59")
    before = link_row()
    current = home_gid
    for i in range(4):
        name = f"timeline-target-{i}"
        http_json(base + "/group", {"name": name}, auth)
        destination = next(row["gid"] for row in http_json(base + "/group", headers=auth) if row["name"] == name)
        move(current, destination)
        current = destination
        if link_row()[0] != before[0]:
            break
    after_move = link_row()
    assert after_move[0] != before[0]
    event(full1, visitor1, "2026-05-03 00:00:01")
    event(full1, visitor1, "2026-05-02 23:59:58")
    event(full1, "synthetic-new-browser", "2026-05-03 00:00:02")
    individual = stats(current, "/stats")
    both_days = [score(day) for day in individual["daily"]]
    assert both_days == [[1, 1, 1], [2, 2, 1]], both_days
    assert score(individual) == [3, 2, 1]
    assert score(stats(home_gid, "/stats/group")) == [1, 1, 1]
    assert score(stats(current, "/stats/group")) == [3, 2, 1]
    after_late = link_row()
    assert after_late[1:] == [4, 2, 2], after_late  # Includes the live setup visit from loopback.
    move(current, home_gid)
    assert score(stats(home_gid, "/stats/group")) == [4, 3, 1]
    assert stats(current, "/stats/group") is None
    body = {"gid": home_gid, "fullShortUrl": full1}
    http_json(base + "/recycle-bin/save", body, auth)
    assert score(stats(home_gid, "/stats/group")) == [1, 1, 1]
    http_json(base + "/recycle-bin/recover", body, auth)
    assert score(stats(home_gid, "/stats/group")) == [4, 3, 1]
    return {"cookie_paths_distinct": True, "input": "fixed event timestamps; live HTTP CookieJar setup",
            "newer_event_committed_before_delayed_event": True, "daily_pv_uv_ip": both_days,
            "link1_window_pv_uv_ip": score(individual), "group_after_moving_back": [4, 3, 1],
            "group_when_link1_recycled": [1, 1, 1], "shards": [before[0], after_move[0], link_row()[0]],
            "link1_lifetime_including_setup": after_late[1:]}
