"""Drive deterministic candidates through real transactions in an isolated app and MySQL."""

import json
import os
from pathlib import Path
import subprocess
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import Request, build_opener
from zipfile import ZipFile

from verify_code_case import hash_mod
from verify_local_http import NoRedirect, http_json


def fixture_command(out, jar):
    extracted = out / "app-classpath"
    with ZipFile(jar) as archive:
        for entry in archive.namelist():
            if entry.startswith(("BOOT-INF/classes/", "BOOT-INF/lib/")) and not entry.endswith("/"):
                archive.extract(entry, extracted)
    classpath = os.pathsep.join(str(extracted / path) for path in ("BOOT-INF/classes", "BOOT-INF/lib/*"))
    source = Path(__file__).with_name("ShortCodeTestApplication.java")
    subprocess.run(["javac", "-encoding", "UTF-8", "-cp", classpath, "-d", str(extracted), str(source)], check=True)
    return ["-cp", classpath + os.pathsep + str(extracted), "ShortCodeTestApplication"]


def verify_code_retry(sql, redis, out, gateway_port, app_port):
    gateway = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    backend = f"http://127.0.0.1:{app_port}/api/short-link/v1"
    domain = f"127.0.0.1:{app_port}"
    username, password = "candidatefixture", "LocalCandidateFixture!5"
    http_json(gateway + "/user", {"username": username, "password": password, "realName": "Code fixture",
                                  "phone": "13099881107", "mail": username + "@example.test"})
    token = http_json(gateway + "/user/login", {"username": username, "password": password})["token"]
    auth = {"username": username, "token": token}
    gid = http_json(gateway + "/group", headers=auth)[0]["gid"]

    def create(path, custom=None, endpoint="/create", success=True):
        url = (backend if endpoint == "/create/by-lock" else gateway) + endpoint
        body = {"gid": gid, "originUrl": "https://example.test" + path,
                "customCode": custom, "validDateType": 0, "createdType": 1, "describe": "Candidate fixture"}
        request = Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **auth})
        with build_opener(NoRedirect()).open(request, timeout=20) as response:
            result = json.load(response)
        assert (result["code"] == "0") == success, result
        return result["data"]["fullShortUrl"] if success else result.get("message")

    def url(code):
        return f"{domain}/{code}"

    def cold_redirect(code, path):
        short = url(code)
        redis("DEL", f"short-link:goto:{short}", f"short-link:is-null:goto_{short}")
        try:
            build_opener(NoRedirect()).open("http://" + short, timeout=10)
        except HTTPError as response:
            with response:
                assert response.code == 302
                target = path if path.startswith("http") else "https://example.test" + path
                assert urljoin("http://" + short, response.headers["Location"]) == target
                return
        raise AssertionError(f"{short} did not redirect")

    def exact_count(table, code, own_group=True):
        group_filter = f" AND gid='{gid}'" if own_group else ""
        return int(sql(f"SELECT COUNT(*) FROM {table} WHERE BINARY full_short_url='{url(code)}'{group_filter}"))

    main = f"t_link_{hash_mod(gid)}"
    route = lambda code: f"t_link_goto_{hash_mod(url(code))}"
    # A permanent reservation intentionally has no current main row and no Redis bit.
    sql(f"INSERT INTO {route('takenabc')}(gid,full_short_url) VALUES ('{gid}','{url('takenabc')}')")
    assert create("/route-retry") == "http://" + url("routeab1")
    assert exact_count(main, "takenabc") == 0 and exact_count(route("takenabc"), "takenabc") == 1
    cold_redirect("routeab1", "/route-retry")
    assert "已被占用" in create("/custom", "takenabc", success=False)
    cold_redirect("takenabc", f"http://{domain}/page/notfound")

    create("/original-main", "oldlinkx")
    # Retain the main row but replace Redis Bloom data so the first candidate reaches MySQL.
    assert redis("DEL", "shortUriCreateCachePenetrationBloomFilter") == "1"
    assert create("/main-retry") == "http://" + url("mainab12")
    cold_redirect("oldlinkx", "/original-main")
    cold_redirect("mainab12", "/main-retry")

    assert route("ubtwcxu") == route("Ubtwcxu") and route("nxyawqk") != route("Nxyawqk")
    create("/original-case-same", "ubtwcxu")
    assert create("/case-same") == "http://" + url("sameab12")
    cold_redirect("Ubtwcxu", f"http://{domain}/page/notfound")
    cold_redirect("ubtwcxu", "/original-case-same")
    create("/original-case-cross", "nxyawqk")
    # The route sharding allows both values, while a shared main shard's unique key still rejects the alias.
    for index in range(24):
        name = f"candidate-{index}"
        http_json(gateway + "/group", {"name": name}, auth)
        other = next(group["gid"] for group in http_json(gateway + "/group", headers=auth) if group["name"] == name)
        if hash_mod(other) != hash_mod(gid):
            break
    else:
        raise AssertionError("No different physical main shard")
    saved_gid, gid = gid, other
    assert create("/case-cross") == "http://" + url("Nxyawqk")
    gid = saved_gid
    cold_redirect("nxyawqk", "/original-case-cross")
    cold_redirect("Nxyawqk", "/case-cross")

    assert create("/global-retry", endpoint="/create/by-lock") == "http://" + url("globab12")
    cold_redirect("globab12", "/global-retry")
    assert "稍后再试" in create("/exhausted", success=False)
    faulty = route("failab12")
    sql(f"CREATE TRIGGER candidate_fixture BEFORE INSERT ON {faulty} FOR EACH ROW "
        "SIGNAL SQLSTATE '23000' SET MYSQL_ERRNO=1062, MESSAGE_TEXT='Duplicate entry for key ''PRIMARY''' ")
    try:
        assert "已被占用" not in str(create("/unrelated", success=False))
    finally:
        sql("DROP TRIGGER candidate_fixture")
    assert all(exact_count(table, code) == 0 for code in ("failab12", "wrong123") for table in (main, route(code)))
    assert create("/reserved") == "http://" + url("0")
    cold_redirect("0", "/reserved")

    observed = {}
    for line in (out / "aggregation.log").read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("SHORT_CODE_FIXTURE "):
            path, code = line.removeprefix("SHORT_CODE_FIXTURE ").split(" ", 1)
            observed.setdefault(path, []).append(code)
    assert observed == {"/route-retry": ["takenabc", "routeab1"], "/main-retry": ["oldlinkx", "mainab12"],
                        "/case-same": ["Ubtwcxu", "sameab12"], "/case-cross": ["Nxyawqk"],
                        "/global-retry": ["takenabc", "globab12"], "/exhausted": ["takenabc"] * 11,
                        "/unrelated": ["failab12"], "/reserved": ["api", "", "123456789", "0"]}, observed
    return {"candidates": observed, "result": "passed", "permanent_code_retained": True,
            "rollback_left_no_main_or_route": True, "case_exact_cold_redirects": True}
