"""Test basic offline Bloom recovery on a new dedicated Redis while retaining MySQL."""

from pathlib import Path
from random import Random
import subprocess
from time import perf_counter
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import build_opener
from zipfile import ZipFile
import shutil

from verify_code_case import hash_mod
from verify_local_http import NoRedirect, http_json


def recovery(sql, redis, restart_empty_redis, close_app, open_app, out, jar, gateway_port, app_port, redis_port):
    api = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    domain = f"127.0.0.1:{app_port}"
    app = "http://" + domain
    api_password = "BloomFixture!16"
    account = "bloomrecoveryfixture"
    http_json(api + "/user", {"username": account, "password": api_password, "realName": "Recovery fixture",
                              "phone": "13099881117", "mail": account + "@example.test"})

    def login():
        token = http_json(api + "/user/login", {"username": account, "password": api_password})["token"]
        return {"username": account, "token": token}

    auth = login()
    gid = http_json(api + "/group", headers=auth)[0]["gid"]
    by_shard = {}
    random = Random(1216)
    for _ in range(1024):
        code = "rec" + format(random.randrange(16 ** 4), "04x")
        by_shard.setdefault(hash_mod(domain + "/" + code), code)
        if len(by_shard) == 16:
            break
    assert len(by_shard) == 16

    def create(code, validity=None):
        data = {"gid": gid, "originUrl": "https://example.test/" + code, "customCode": code, "createdType": 1,
                "validDateType": 1 if validity else 0, "validDate": validity, "describe": "Recovery fixture"}
        return http_json(api + "/create", data, auth)["fullShortUrl"]

    active = [create(by_shard[shard]) for shard in range(16)]
    expired = create("recexp", "2020-01-01 00:00:00")
    recycled = create("recrecy")
    retired = create("recret")
    for url in (recycled, retired):
        payload = {"gid": gid, "fullShortUrl": url.removeprefix("http://")}
        http_json(api + "/recycle-bin/save", payload, auth)
        if url == retired:
            http_json(api + "/recycle-bin/remove", payload, auth)

    def visit(url):
        try:
            with build_opener(NoRedirect()).open(url, timeout=30) as response:
                return response.status, None, response.headers.get("Retry-After")
        except HTTPError as response:
            with response:
                location = response.headers.get("Location")
                return response.code, urljoin(url, location) if location else None, response.headers.get("Retry-After")

    def assert_active(urls):
        for url in urls:
            assert visit(url) == (302, "https://example.test/" + url.rsplit("/", 1)[1], None), url

    def outage_probe():
        status, location, retry_after = visit(active[0])
        assert (status, location, retry_after) == (503, None, "1"), (status, location, retry_after)
        return status

    assert_active(active[:1])
    status = restart_empty_redis(outage_probe)
    close_app()
    open_app("aggregation-empty-redis.log")
    assert_active(active[:2])
    close_app()

    lib = out / "bloom-tools"
    lib.mkdir()
    with ZipFile(jar) as package:
        for entry in package.namelist():
            if entry.startswith("BOOT-INF/lib/") and entry.endswith(".jar"):
                with package.open(entry) as source, (lib / Path(entry).name).open("wb") as destination:
                    shutil.copyfileobj(source, destination)

    def java_check(label, rows, command="fill"):
        snapshot = out / f"{label}.txt"
        snapshot.write_text("\n".join(rows) + "\n", encoding="ascii")
        output = subprocess.run(["java", "-cp", str(lib / "*"),
                                 str(Path(__file__).with_name("BloomRecoveryFixture.java")),
                                 str(redis_port), str(snapshot), command], timeout=55, check=True, capture_output=True)
        assert f"CHECKED {len(rows)}".encode() in output.stdout, output.stdout

    per_shard = {}

    def scan(shard):
        ids, last = [], 0
        while True:
            page = sql(f"SELECT id,full_short_url FROM t_link_goto_{shard} WHERE id>{last} ORDER BY id LIMIT 2")
            if not page:
                break
            for line in page.splitlines():
                value, link = line.split("\t")
                last = int(value)
                ids.append(link)
        return ids

    partial = scan(0)
    java_check("partial", partial)
    try:
        sql("SELECT full_short_url FROM t_link_goto_fixture_unavailable")
    except subprocess.CalledProcessError:
        pass
    else:
        raise AssertionError("Expected missing shard read to fail")
    open_app("aggregation-interrupted-rebuild.log")
    assert_active(active[-2:])
    close_app()

    pause = perf_counter()
    for shard in range(16):
        per_shard[shard] = scan(shard)
        assert len(per_shard[shard]) == int(sql(f"SELECT COUNT(*) FROM t_link_goto_{shard}"))
    all_rows = [link for group in per_shard.values() for link in group]
    assert len(all_rows) == len(set(all_rows)) == 19 and retired.removeprefix("http://") in all_rows
    java_check("all-reservations", all_rows)
    java_check("all-verified", all_rows, command="verify")
    reopen = perf_counter()
    open_app("aggregation-rebuilt-redis.log")
    downtime_s = round(perf_counter() - pause, 3)
    assert_active(active)
    for url in (expired, recycled, retired):
        assert visit(url) == (302, app + "/page/notfound", None), url
    auth = login()
    created = create("recnew1")
    java_check("candidate-created-after-reopen", [created.removeprefix("http://")], command="verify")
    assert_active([created])

    return {"actual_redis_outage_http": status, "empty_redis_active_links_verified": 2,
            "partial_rebuild_active_links_verified": 2, "missing_shard_aborted_first_attempt": True,
            "reservations_by_shard": {str(shard): len(rows) for shard, rows in per_shard.items()},
            "verified_reservations": len(all_rows), "active_exact_redirects": len(active), "inactive_not_found": 3,
            "bloom_memory_bytes": int(redis("MEMORY", "USAGE", "shortUriCreateCachePenetrationBloomFilter")),
            "final_stop_to_healthy_seconds": downtime_s, "scan_add_verify_seconds": round(reopen - pause, 3),
            "new_creation_after_reopen_verified": True}
