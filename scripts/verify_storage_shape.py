"""Compare equally sized group layouts in a disposable MySQL instance."""

from math import ceil
from time import perf_counter
from urllib.parse import urlencode

from verify_code_case import hash_mod
from verify_local_http import http_json


def verify_storage_shape(sql, gateway_port, app_port):
    gateway = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    domain = f"127.0.0.1:{app_port}"
    username, password = "distribfixture", "LocalDistributionFixture!16"
    http_json(gateway + "/user", {"username": username, "password": password, "realName": "Distribution fixture",
                                  "phone": "13099881116", "mail": username + "@example.test"})
    token = http_json(gateway + "/user/login", {"username": username, "password": password})["token"]
    auth = {"username": username, "token": token}
    uniform = {}
    for n in range(256):
        gid = f"distri{n:03d}"
        uniform.setdefault(hash_mod(gid), gid)
        if len(uniform) == 16:
            break
    assert len(uniform) == 16
    skew_gid = "skewfixture"
    group_rows = ",".join(f"('{gid}','{gid}','{username}',0,NOW(),NOW(),0)" for gid in [*uniform.values(), skew_gid])
    sql(f"INSERT INTO t_group_{hash_mod(username)} (gid,name,username,sort_order,create_time,update_time,del_flag) "
        f"VALUES {group_rows};")
    total, size = 4096, 20

    def shape(prefix, gids, each):
        for gid in gids:
            shard = hash_mod(gid)
            sql(f"SET SESSION cte_max_recursion_depth=5000; INSERT INTO t_link_{shard} "
                "(domain,short_uri,full_short_url,origin_url,gid,enable_status,created_type,valid_date_type,"
                "total_pv,total_uv,total_uip,create_time,update_time,del_time,del_flag) "
                f"WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<{each}) "
                f"SELECT '{domain}',CONCAT('{prefix}',LPAD(n,4,'0')),CONCAT('{domain}/{prefix}',"
                f"LPAD({shard},2,'0'),LPAD(n,4,'0')),'https://example.test/{prefix}',"
                f"'{gid}',0,1,0,0,0,0,TIMESTAMP('2026-05-01')+INTERVAL n SECOND,NOW(),0,0 FROM seq;")
        parts = " UNION ALL ".join(f"SELECT {index} s,COUNT(*) n FROM t_link_{index} "
                                   f"WHERE origin_url='https://example.test/{prefix}'" for index in range(16))
        distribution = [int(row.split()[1]) for row in sql(f"SELECT * FROM ({parts}) m ORDER BY s").splitlines()]
        assert sum(distribution) == total
        return {"rows_by_physical_shard": distribution, "max_to_mean": max(distribution) / (total / 16)}

    result = {}
    comparison = ("uniform", "di", list(uniform.values()), uniform[hash_mod(skew_gid)], total // 16), (
        "single_group", "sk", [skew_gid], skew_gid, total)
    anchors = {"first": 1, "near_end": None}

    def sql_lock_wait():
        status = sql("SHOW GLOBAL STATUS LIKE 'Innodb_row_lock_waits'")
        return int(status.split()[-1])

    before_wait = sql_lock_wait()
    for arm, prefix, groups, gid, count in comparison:
        row = result[arm] = shape(prefix, groups, count)
        row["queries"] = {}
        for anchor, page in anchors.items():
            current = page or count // size
            query = urlencode({"gid": gid, "current": current, "size": size, "orderTag": ""})
            times = []
            for index in range(31):
                start = perf_counter()
                response = http_json(gateway + "/page?" + query, headers=auth)
                elapsed = round((perf_counter() - start) * 1000, 3)
                assert int(response["total"]) == count and len(response["records"]) == size, response
                if index:
                    times.append(elapsed)
            offset = (current - 1) * size
            plan = sql("EXPLAIN ANALYZE SELECT t.*,COALESCE(s.today_pv,0) AS todayPv,"
                       "COALESCE(s.today_uv,0) AS todayUv,COALESCE(s.today_uip,0) AS todayUip "
                       f"FROM t_link_{hash_mod(gid)} t LEFT JOIN t_link_stats_today s "
                       "ON t.full_short_url=s.full_short_url AND s.date=DATE(UTC_TIMESTAMP()+INTERVAL 8 HOUR) "
                       f"WHERE t.gid='{gid}' AND t.enable_status=0 AND t.del_flag=0 "
                       f"ORDER BY t.create_time DESC,t.id DESC LIMIT {offset},{size}")
            row["queries"][anchor] = {"page": current, "samples_ms": times,
                                      "p95_ms": sorted(times)[ceil(.95 * len(times)) - 1], "mysql_explain": plan}
        if arm == "uniform":
            for shard in range(16):
                sql(f"DELETE FROM t_link_{shard} WHERE origin_url='https://example.test/di'")
                assert sql(f"SELECT COUNT(*) FROM t_link_{shard}") == "0"
    after_wait = sql_lock_wait()
    assert result["uniform"]["max_to_mean"] == 1 and result["single_group"]["max_to_mean"] == 16
    return {"rows_per_arm": total, "group_pagination": result, "mysql_lock_wait_count_delta": after_wait - before_wait,
            "scope": "equal-size datasets loaded one at a time; sequential reads; no competing writers"}
