"""Isolated proof of creation parity and incomplete Bloom behaviour."""

from secrets import token_hex
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, build_opener

from verify_local_http import NoRedirect, http_json


def cold_redirect(sql, redis, gateway_port, app_port, expected):
    admin = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    app = f"http://127.0.0.1:{app_port}"
    username = "cold" + token_hex(4)
    password = "Example!" + token_hex(6)
    http_json(admin + "/user", {"username": username, "password": password, "realName": "Fixture",
                               "phone": "130" + str(int(username[-8:], 16))[-8:].zfill(8),
                               "mail": username + "@example.test"})
    token = http_json(admin + "/user/login", {"username": username, "password": password})["token"]
    auth = {"username": username, "token": token}
    gid = http_json(admin + "/group", headers=auth)[0]["gid"]
    destination = "https://example.test/cold"
    payload = {"originUrl": destination, "gid": gid, "createdType": 1, "validDateType": 0, "describe": "Cold fixture"}
    opener = build_opener(NoRedirect())

    def observe(link):
        try:
            with opener.open(Request(link, headers={"User-Agent": "Mozilla/5.0"}), timeout=20) as response:
                return [response.status, None, response.headers.get("Retry-After")]
        except HTTPError as response:
            with response:
                location = response.headers.get("Location")
                return [response.code, urljoin(link, location) if location else None, response.headers.get("Retry-After")]

    def short_code(link):
        parsed = urlsplit(link)
        return parsed.netloc + parsed.path

    def clear(link):
        redis("DEL", "short-link:goto:" + short_code(link), "short-link:is-null:goto_" + short_code(link))

    links = [http_json(admin + "/create", payload, auth)["fullShortUrl"],
             http_json(admin + "/create", {**payload, "customCode": "cold" + token_hex(2)}, auth)["fullShortUrl"],
             http_json(app + "/api/short-link/v1/create/by-lock", payload, auth)["fullShortUrl"]]
    batch = http_json(app + "/api/short-link/v1/create/batch",
                      {**payload, "originUrls": [destination], "describes": ["Batch cold"]}, auth)
    links.append(batch["baseLinkInfos"][0]["fullShortUrl"])
    for link in links:
        counts = " UNION ALL ".join(f"SELECT COUNT(*) AS c FROM t_link_goto_{shard} "
                                    f"WHERE full_short_url='{short_code(link)}'" for shard in range(16))
        assert sql(f"SELECT SUM(c) FROM ({counts}) AS route_counts") == "1"
        clear(link)
        assert observe(link)[:2] == [302, destination], link
    retired = links[0]
    body = {"gid": gid, "fullShortUrl": short_code(retired)}
    http_json(admin + "/recycle-bin/save", body, auth)
    http_json(admin + "/recycle-bin/remove", body, auth)
    assert redis("UNLINK", "shortUriCreateCachePenetrationBloomFilter") == "1"
    for link in links:
        clear(link)
    observed = [observe(link) for link in links]
    assert observed[0][:2] == [302, app + "/page/notfound"], observed
    assert all(result[:2] == [302, destination if expected == "fixed" else app + "/page/notfound"]
               for result in observed[1:]), observed
    if expected == "fixed":
        # The runner uses a four-per-minute test budget. All four negative lookups above consumed it.
        refused = observe(app + "/misstest")
        assert refused[:2] == [503, None] and 0 < int(refused[2]) <= 60, refused
        assert redis("EXISTS", "short-link:is-null:goto_" + app.removeprefix("http://") + "/misstest") == "0"
        configured = redis("KEYS", "*shortUriCreateCachePenetrationBloomFilter*").splitlines()
        assert configured and all(name.endswith(":config") for name in configured), configured
        redis("UNLINK", *configured)
        redis("DEL", "short-link:bloom-negative-lookup")
        for link in links:
            clear(link)
        metadata_lost = [observe(link)[:2] for link in links]
        assert metadata_lost == [[302, app + "/page/notfound"], *([[302, destination]] * 3)], metadata_lost
    else:
        metadata_lost = None
    return {"healthy_cold_paths": ["ordinary", "custom", "by-lock", "batch"],
            "incomplete_bitmap": {"retired": observed[0][0:2], "active": [item[0:2] for item in observed[1:]]},
            "bloom_configuration_loss": metadata_lost,
            "recovery_budget_http": 503 if expected == "fixed" else None}
