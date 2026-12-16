"""Exercise case-only candidates with the actual MySQL collation and HASH_MOD routing."""

from secrets import token_hex
from pathlib import Path
from datetime import datetime
from subprocess import CalledProcessError
import json
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin
from zoneinfo import ZoneInfo
from urllib.request import Request, build_opener

from verify_local_http import NoRedirect, http_json


def hash_mod(value):
    hashed = 0
    for char in value:
        hashed = (31 * hashed + ord(char)) % (2 ** 32)
    signed = hashed if hashed < 2 ** 31 else hashed - 2 ** 32
    return abs(signed) % 16


def verify_code_case(sql, redis, gateway_port, app_port, expected, wait_until=None):
    api = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    domain = f"127.0.0.1:{app_port}"
    username = "case" + token_hex(4)
    secret = "Fixture!" + token_hex(8)
    http_json(api + "/user", {"username": username, "password": secret, "realName": "Local case fixture",
                             "phone": "13099881105", "mail": username + "@example.test"})
    token = http_json(api + "/user/login", {"username": username, "password": secret})["token"]
    auth = {"username": username, "token": token}
    gid = http_json(api + "/group", headers=auth)[0]["gid"]
    opener = build_opener(NoRedirect())
    exact_target = "https://example.test/case-lower"
    upper_target = "https://example.test/case-upper"

    def short(code):
        return f"{domain}/{code}"

    def visit(code):
        url = "http://" + short(code)
        try:
            opener.open(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=10)
        except HTTPError as response:
            with response:
                assert response.code == 302
                return urljoin(url, response.headers["Location"])
        raise AssertionError("Expected redirect")

    def create(code):
        result = http_json(api + "/create", {"gid": gid, "originUrl": exact_target,
                                           "customCode": code, "validDateType": 0, "createdType": 1,
                                           "describe": "Case fixture"}, auth)
        assert result["fullShortUrl"] == "http://" + short(code)

    assert hash_mod(short("ubtwcxu")) == hash_mod(short("Ubtwcxu"))
    create("ubtwcxu")
    assert visit("ubtwcxu") == exact_target
    alias = visit("Ubtwcxu")
    assert alias == ("http://" + domain + "/page/notfound" if expected == "fixed" else exact_target), alias
    same = hash_mod(short("ubtwcxu"))
    assert sql(f"SELECT COUNT(*) FROM t_link_goto_{same} WHERE full_short_url='{short('Ubtwcxu')}'") == "1"

    assert hash_mod(short("nxyawqk")) != hash_mod(short("Nxyawqk"))
    create("nxyawqk")
    alternate_gid = None
    for i in range(5):
        name = f"case-group-{i}"
        http_json(api + "/group", {"name": name}, auth)
        group = next(item["gid"] for item in http_json(api + "/group", headers=auth) if item["name"] == name)
        if hash_mod(group) != hash_mod(gid):
            alternate_gid = group
            break
    assert alternate_gid
    # Seed a case-only auto-generation candidate with the exact physical sharding of both tables.
    upper = short("Nxyawqk")
    sql(f"INSERT INTO t_link_goto_{hash_mod(upper)}(gid,full_short_url) VALUES('{alternate_gid}','{upper}')")
    sql(f"INSERT INTO t_link_{hash_mod(alternate_gid)}"
        "(gid,domain,short_uri,full_short_url,origin_url,enable_status,created_type,valid_date_type,"
        "total_pv,total_uv,total_uip,create_time,update_time,del_flag,del_time) "
        f"VALUES('{alternate_gid}','{domain}','Nxyawqk','{upper}','{upper_target}',0,1,0,0,0,0,NOW(),NOW(),0,0)")
    redis("DEL", f"short-link:goto:{upper}", f"short-link:is-null:goto_{upper}")
    assert visit("nxyawqk") == exact_target and visit("Nxyawqk") == upper_target
    collations = sql("SELECT TABLE_NAME,COLUMN_NAME,COLLATION_NAME FROM information_schema.columns "
                     "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ('t_link_0','t_link_goto_0') "
                     "AND COLUMN_NAME IN ('short_uri','full_short_url') ORDER BY TABLE_NAME,COLUMN_NAME")
    report = {"same_shard": same, "same_shard_case_alias_redirect": alias,
            "both_variant_route_shards": [hash_mod(short("nxyawqk")), hash_mod(upper)],
            "both_exact_case_variants_reached_own_destination": True, "column_collations": collations.splitlines()}
    if expected == "fixed" and wait_until:
        lower = short("nxyawqk")
        wait_until(lambda: sql("SELECT COUNT(*) FROM t_link_access_logs WHERE BINARY full_short_url "
                               f"IN ('{lower}','{upper}')") == "2", 15, "two exact-case access logs")
        now = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
        counts = []
        totals = []
        for target, group in ((lower, gid), (upper, alternate_gid)):
            query = urlencode({"gid": group, "fullShortUrl": target, "enableStatus": 0, "current": 1, "size": 10,
                               "startDate": f"{now} 00:00:00", "endDate": f"{now} 23:59:59"})
            detail = http_json(api + "/stats/access-record?" + query, headers=auth)
            counts.append(int(detail["total"]))
            stats = http_json(api + "/stats?" + query, headers=auth)
            totals.append([stats[field] for field in ("pv", "uv", "uip")])
        audit = Path(__file__).with_name("audit-short-code-case.sql").read_text(encoding="utf-8")
        try:
            results = sql(audit).splitlines()
        except CalledProcessError as error:
            raise RuntimeError(f"Case audit failed with dashboard counts {counts}: {error.stderr.decode('utf-8', 'replace')}") from error
        assert results and results[0].split()[1] == "2", results[:1]
        assert counts == [1, 1] and totals == [[1, 1, 1], [1, 1, 1]], (counts, totals)
        query = urlencode({"gid": gid, "fullShortUrl": short("Ubtwcxu"), "enableStatus": 0,
                           "startDate": f"{now} 00:00:00", "endDate": f"{now} 23:59:59"})
        with opener.open(Request(api + "/stats?" + query, headers=auth), timeout=10) as response:
            alias_denied = json.load(response)["code"] != "0"
        assert alias_denied
        report.update(case_variant_exact_access_rows=2, dashboard_case_variant_record_counts=counts,
                      dashboard_expected_counts=[1, 1], dashboard_visitor_totals=totals,
                      unregistered_case_alias_statistics_denied=True, dashboard_kept_variants_separate=True,
                      read_only_case_audit_detected_collision=True)
    return report
