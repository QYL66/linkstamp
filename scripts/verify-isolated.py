"""Boot a fresh, loopback-only LinkStamp integration environment and retain evidence."""

import argparse
from contextlib import ExitStack
from datetime import datetime
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from urllib.request import urlopen
from verify_stats_delivery import stats_checks
from verify_jmeter_pilot import run_pilot
from verify_visitor_dashboard import visitor_dashboard
from verify_cold_redirect import cold_redirect
from verify_bloom_recovery import recovery
from verify_management_isolation import management_isolation
from verify_first_visit_cost import first_visit_pilot
from verify_stats_timeline import late_timeline
from verify_code_case import verify_code_case
from verify_code_retry import fixture_command, verify_code_retry
from verify_storage_shape import verify_storage_shape
from verify_stats_fairness import RETRY_IDLE_MS, sustained_fairness
from verify_creation_bloom import creation_bloom


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "linkstamp_regression"
MYSQL_PORT, REDIS_PORT, PROXY_PORT, APP_PORT, GATEWAY_PORT = 33371, 36371, 36372, 38003, 38000
SECOND_APP_PORT = 38004
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def load_race():
    spec = importlib.util.spec_from_file_location("verify_cache_race", Path(__file__).with_name("verify-cache-race.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def wait_until(probe, seconds, what):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if probe():
                return
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Timed out waiting for {what}")


def command(args, input=None):
    return subprocess.run(args, input=input, capture_output=True, check=True, timeout=60,
                          creationflags=HIDDEN).stdout.decode("utf-8").strip()


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def launch(stack, path, args, env=None):
    log = stack.enter_context(path.open("wb"))
    process = subprocess.Popen(args, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                               creationflags=HIDDEN)
    stack.callback(stop, process)
    return process


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=8)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="Fresh evidence/runtime directory")
    parser.add_argument("--mysqld", default="mysqld")
    parser.add_argument("--mysql", default="mysql")
    parser.add_argument("--redis-server", default="redis-server")
    parser.add_argument("--redis-cli", default="redis-cli")
    parser.add_argument("--aggregation", type=Path, default=ROOT / "aggregation/target/linkstamp-aggregation.jar")
    parser.add_argument("--gateway", type=Path, default=ROOT / "gateway/target/linkstamp-gateway.jar")
    parser.add_argument("--expect-cache", choices=("legacy", "fixed"), default="fixed")
    parser.add_argument("--fairness-max-old-s", type=float,
                        help="Fail the fairness fixture if an old healthy cohort exceeds this time")
    parser.add_argument("--dashboard-chrome", type=Path, help="Also exercise the built console in headless Chrome")
    parser.add_argument("--jmeter-rate", type=int, default=8)
    parser.add_argument("--jmeter-steady", type=int, default=8)
    parser.add_argument("--jmeter-shape", choices=("80/20", "single-95"), default="80/20")
    parser.add_argument("--jmeter-rounds", type=int, choices=(1, 3), default=1)
    parser.add_argument("--stats-batch-size", type=int, choices=(32, 128), default=128)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--cache-only", action="store_true")
    selection.add_argument("--ladder-jmeter", type=Path, help="Run the localhost throughput ladder")
    parser.add_argument("--ladder-rates", type=int, nargs="+", default=[100, 250, 500, 750, 1000])
    selection.add_argument("--pilot-jmeter", type=Path, help="Run only the small localhost JMeter pilot")
    selection.add_argument("--visitor-dashboard", choices=("legacy", "fixed"), help="Run only visitor/dashboard checks")
    selection.add_argument("--cold-redirect", choices=("legacy", "fixed"), help="Run only creation and Bloom checks")
    selection.add_argument("--bloom-recovery", action="store_true", help="Exercise an isolated Redis outage and offline recovery")
    selection.add_argument("--management-rate-limit", choices=("legacy", "fixed"), help="Run only the quota checks")
    selection.add_argument("--first-visit-pilot", action="store_true", help="Run a seeded cold/warm first-visit comparison")
    selection.add_argument("--late-stats-timeline", action="store_true", help="Run the UTC+8 group migration timeline")
    selection.add_argument("--code-case", choices=("legacy", "fixed"), help="Run the case-collation fixture")
    selection.add_argument("--code-retry", action="store_true", help="Run deterministic automatic candidate retries")
    selection.add_argument("--storage-shape", action="store_true", help="Compare uniform and concentrated group data")
    selection.add_argument("--delivery-only", action="store_true", help="Run only the statistics fault suite")
    selection.add_argument("--stats-fairness", action="store_true", help="Run the sustained arrival and pending fairness fixture")
    selection.add_argument("--creation-bloom", action="store_true", help="Run the candidate Bloom cost benchmark")
    args = parser.parse_args()
    if args.pilot_jmeter and (args.jmeter_rate not in (8, 200, 500) or args.jmeter_steady not in (8, 15, 30, 60)):
        parser.error("Pilot uses the original supported rate and duration options")
    if args.ladder_jmeter and (not 60 <= args.jmeter_steady <= 300 or args.ladder_rates != sorted(set(args.ladder_rates))
            or not all(1 <= rate <= 1000 for rate in args.ladder_rates)):
        parser.error("Ladder needs 60–300 seconds and ascending, distinct rates from 1 to 1000")
    if args.dashboard_chrome and args.visitor_dashboard != "fixed":
        parser.error("--dashboard-chrome requires --visitor-dashboard fixed")
    started = time.monotonic()
    out = args.out.resolve()
    for port in (MYSQL_PORT, REDIS_PORT, PROXY_PORT, APP_PORT, GATEWAY_PORT, SECOND_APP_PORT):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
    out.mkdir(parents=True, exist_ok=False)
    mysql_dir, redis_dir = out / "mysql", out / "redis"
    mysql_dir.mkdir()
    redis_dir.mkdir()
    db_options = [args.mysqld, "--no-defaults", f"--datadir={mysql_dir}", "--bind-address=127.0.0.1",
                  f"--port={MYSQL_PORT}", "--mysqlx=OFF", "--default-time-zone=+08:00"]
    mysql = [args.mysql, "--no-defaults", "-h", "127.0.0.1", "-P", str(MYSQL_PORT),
             "-u", "root", "--default-character-set=utf8mb4", "-N", "-B"]
    redis_cli = [args.redis_cli, "--raw", "-h", "127.0.0.1", "-p", str(REDIS_PORT)]
    schema_sql = ROOT / "resources/database/link.sql"
    report = {"started": datetime.now().astimezone().isoformat(), "head": command(["git", "rev-parse", "HEAD"]),
              "jars": {path.name: digest(path) for path in (args.aggregation, args.gateway)},
              "schema_sha256": digest(schema_sql), "scenario": args.expect_cache, "result": "failed"}
    def sql(statement):
        return command([*mysql, SCHEMA, "-e", statement])

    try:
        with (out / "mysql-initialize.log").open("wb") as log:
            subprocess.run([*db_options, "--initialize-insecure"], check=True, timeout=90,
                           creationflags=HIDDEN, stdout=log, stderr=subprocess.STDOUT)
        race = load_race()
        with ExitStack() as stack:
            launch(stack, out / "mysql.log", [*db_options, f"--log-error={out / 'mysql-server.err'}"])
            wait_until(lambda: command([*mysql, "-e", "SELECT 1"]) == "1", 30, "MySQL")
            stack.callback(command, [*mysql, "-e", "SHUTDOWN"])
            command([*mysql, "-e", f"CREATE DATABASE {SCHEMA} CHARACTER SET utf8mb4"])
            command([*mysql, SCHEMA], schema_sql.read_bytes())
            report["mysql_version"] = sql("SELECT VERSION()")
            if args.delivery_only:
                sql("DROP TABLE t_link_stats_event; CREATE TABLE t_link_stats_event "
                    "(stream_id varchar(64) PRIMARY KEY) ENGINE=InnoDB; "
                    "INSERT INTO t_link_stats_event VALUES ('1-0');")
                migration = ROOT / "resources/database/migrate-stats-event-identity.sql"
                command([*mysql, SCHEMA], migration.read_bytes())
                assert sql("SELECT event_id FROM t_link_stats_event") == "legacy:short-link:stats-stream:1-0"
                assert sql("SELECT COUNT(*) FROM t_link_stats_event_v1_backup") == "1"

            def start_redis(directory, filename):
                return launch(stack, out / filename, [args.redis_server, "--bind", "127.0.0.1", "--port",
                              str(REDIS_PORT), "--dir", str(directory), "--appendonly", "yes", "--appendfsync", "everysec"])

            redis_process = start_redis(redis_dir, "redis.log")
            wait_until(lambda: command([*redis_cli, "PING"]) == "PONG", 25, "Redis")
            nonce = secrets.token_hex(16)
            assert command([*redis_cli, "SET", "linkstamp:isolated-replay-scope", nonce]) == "OK"
            marker = out / "active-replay-scope.json"
            marker.write_text(json.dumps({"port": REDIS_PORT, "nonce": nonce}), encoding="utf8")
            stack.callback(marker.unlink, missing_ok=True)
            report["redis_version"] = next(line for line in command([*redis_cli, "INFO", "server"]).splitlines()
                                           if line.startswith("redis_version:")).split(":", 1)[1]
            proxy = stack.enter_context(race.RedisProxy(PROXY_PORT, REDIS_PORT))
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            stack.callback(proxy.shutdown)
            jdbc = (f"jdbc:mysql://127.0.0.1:{MYSQL_PORT}/{SCHEMA}?connectionTimeZone=SERVER"
                    "&allowPublicKeyRetrieval=true&sslMode=DISABLED")
            template = (ROOT / "resources/sharding-local.example.yaml").read_text(encoding="utf-8")
            config = out / "sharding.yaml"
            config.write_text(template.replace("@DB_URL@", jdbc).replace("@DB_USER@", "root")
                              .replace("@DB_PASSWORD@", "").replace("@ENCRYPT_KEY@", secrets.token_hex(16)),
                              encoding="utf-8")
            env = {**os.environ, "SHORTLINK_SHARDING_FILE": config.as_posix(),
                   "SHORTLINK_REDIS_HOST": "127.0.0.1", "SHORTLINK_REDIS_PORT": str(PROXY_PORT),
                   "SHORTLINK_DOMAIN": f"127.0.0.1:{APP_PORT}", "SHORTLINK_AMAP_KEY": "",
                   "SHORTLINK_AGGREGATION_URL": f"http://127.0.0.1:{APP_PORT}"}
            common = ["java", f"-Dcsp.sentinel.log.dir={out.as_posix()}", "-Xmx512m", "-Duser.timezone=Asia/Shanghai", "-Dfile.encoding=UTF-8", "-jar"]
            app_command = common + [str(args.aggregation.resolve())]
            if args.code_retry:
                app_command = common[:-1] + fixture_command(out, args.aggregation.resolve())
            retry_ms = RETRY_IDLE_MS if args.stats_fairness else 3000
            args_app = [f"--short-link.stats.retry-idle-ms={retry_ms}", "--spring.data.redis.timeout=12s",
                        "--short-link.creation-qps=200",
                        f"--short-link.stats.batch-size={args.stats_batch_size}",
                        "--short-link.flow-limit.enable=" + ("true" if args.management_rate_limit else "false"),
                        "--management.endpoints.web.exposure.include=health,metrics,prometheus,scheduledtasks"]
            if args.bloom_recovery:
                args_app[1] = "--spring.data.redis.timeout=2s"
            if args.cold_redirect:
                args_app.extend(["--short-link.bloom-fallback.permits=4", "--short-link.bloom-fallback.window-ms=60000"])
            if args.first_visit_pilot:
                args_app.append("--short-link.stats.retry-poll-ms=600000")
            if args.management_rate_limit:
                args_app.extend(["--short-link.flow-limit.time-window=6",
                                 "--short-link.flow-limit.max-access-count=5"])
            def start_app(name, port=APP_PORT):
                process = launch(stack, out / name, [*app_command,
                                 f"--server.port={port}", *args_app], env)
                wait_until(lambda: urlopen(f"http://127.0.0.1:{port}/actuator/health", timeout=3).status == 200,
                           80, "aggregation")
                return process

            app = start_app("aggregation.log")
            launch(stack, out / "gateway.log", [*common, str(args.gateway.resolve()), "--server.address=127.0.0.1",
                   f"--server.port={GATEWAY_PORT}"], env)
            wait_until(lambda: urlopen(f"http://127.0.0.1:{GATEWAY_PORT}/api/short-link/admin/v1/"
                                       "user/has-username?username=local-ready", timeout=3).status == 200,
                       65, "gateway")
            def redis_inspect(*argv):
                return json.loads(command([*redis_cli, "-3", "--json", *argv]))

            if args.code_retry:
                report["code_retry"] = verify_code_retry(sql, lambda *argv: command([*redis_cli, *argv]),
                                                         out, GATEWAY_PORT, APP_PORT)
            elif args.storage_shape:
                report["storage_shape"] = verify_storage_shape(sql, GATEWAY_PORT, APP_PORT)
            elif args.bloom_recovery:
                def restart_empty_redis(probe):
                    stop(redis_process)
                    observed = probe()
                    empty_dir = out / "replacement-redis"
                    empty_dir.mkdir()
                    start_redis(empty_dir, "replacement-redis.log")
                    wait_until(lambda: command([*redis_cli, "PING"]) == "PONG", 25, "empty Redis")
                    return observed

                def reopen(name):
                    nonlocal app
                    app = start_app(name)

                report["bloom_recovery"] = recovery(sql, lambda *argv: command([*redis_cli, *argv]),
                    restart_empty_redis, lambda: stop(app), reopen, out, args.aggregation.resolve(),
                    GATEWAY_PORT, APP_PORT, REDIS_PORT)
            elif args.creation_bloom:
                report["creation_bloom"] = creation_bloom(out, args.aggregation.resolve(), GATEWAY_PORT, APP_PORT,
                                                         REDIS_PORT, MYSQL_PORT)
            elif args.stats_fairness:
                report["stats_fairness"] = sustained_fairness(proxy, lambda *argv: command([*redis_cli, *argv]),
                                                             redis_inspect, sql, GATEWAY_PORT, APP_PORT, out,
                                                             args.fairness_max_old_s)
            elif args.code_case:
                report["code_case"] = verify_code_case(sql, lambda *argv: command([*redis_cli, *argv]),
                                                       GATEWAY_PORT, APP_PORT, args.code_case, wait_until)
            elif args.late_stats_timeline:
                def append_event(payload):
                    return command([*redis_cli, "-x", "EVAL",
                                   "return redis.call('XADD',KEYS[1],'*','statsRecord',ARGV[1])",
                                   "1", "short-link:stats-stream"], payload)

                report["late_stats_timeline"] = late_timeline(sql, append_event, wait_until, GATEWAY_PORT)
            elif args.first_visit_pilot:
                report["first_visit_pilot"] = first_visit_pilot(
                    sql, lambda *argv: command([*redis_cli, *argv]), GATEWAY_PORT, APP_PORT)
            elif args.management_rate_limit:
                def add_management_visit(payload):
                    return command([*redis_cli, "-x", "EVAL", "return redis.call('XADD',KEYS[1],'*','statsRecord',ARGV[1])",
                                    "1", "short-link:stats-stream"], payload)

                report["management_rate_limit"] = management_isolation(
                    lambda *argv: command([*redis_cli, *argv]), wait_until, GATEWAY_PORT, args.management_rate_limit,
                    (proxy, sql, add_management_visit))
            elif args.cold_redirect:
                report["cold_redirect"] = cold_redirect(sql, lambda *argv: command([*redis_cli, *argv]),
                                                        GATEWAY_PORT, APP_PORT, args.cold_redirect)
            elif args.visitor_dashboard:
                def redis_fixture(*argv, stdin):
                    return command([*redis_cli, "-x", *argv], stdin)

                browser = None
                if args.dashboard_chrome:
                    from verify_dashboard_browser import browser_dashboard

                    def browser(auth):
                        return browser_dashboard(ROOT / "console-vue/dist", args.dashboard_chrome, GATEWAY_PORT, out, auth)

                report["visitor_dashboard"] = visitor_dashboard(sql, redis_fixture, wait_until,
                                                                GATEWAY_PORT, args.visitor_dashboard, browser)
            elif args.pilot_jmeter or args.ladder_jmeter:
                report["jmeter_pilot"] = run_pilot(ROOT, out, (args.pilot_jmeter or args.ladder_jmeter).resolve(), APP_PORT,
                    GATEWAY_PORT, redis_inspect, sql, wait_until, rate=args.jmeter_rate,
                    steady=args.jmeter_steady, scenario=args.jmeter_shape, seeds=(1001, 2002, 3003)[:args.jmeter_rounds],
                    ladder=args.ladder_rates if args.ladder_jmeter else None, batch_size=args.stats_batch_size)
                report["jmeter_pilot"]["stats_batch_size"] = args.stats_batch_size
            elif not args.delivery_only:
                report["cache_races"] = race.race_checks(proxy, APP_PORT, GATEWAY_PORT,
                    lambda *argv: command([*redis_cli, *argv]), sql, args.expect_cache)
            if not any((args.cache_only, args.pilot_jmeter, args.ladder_jmeter, args.visitor_dashboard, args.cold_redirect,
                        args.management_rate_limit, args.first_visit_pilot, args.late_stats_timeline, args.code_case,
                        args.stats_fairness, args.creation_bloom, args.code_retry, args.storage_shape,
                        args.bloom_recovery)):
                def replace_app(gate, name="aggregation-replacement.log"):
                    nonlocal app
                    stop(app)
                    gate.discard = True
                    gate.release.set()
                    app = start_app(name)

                def diagnose_stats():
                    result = command([sys.executable, str(ROOT / "scripts/diagnose-stats.py"),
                                      "--redis-cli", args.redis_cli, "--redis-port", str(REDIS_PORT),
                                      "--app-port", str(APP_PORT), "--interval", "0.25", "--stall-after", "1"])
                    return json.loads(result)

                def replay_archived(dead_id, execute):
                    args_replay = [sys.executable, str(ROOT / "scripts/replay_stats_dead_letter.py"),
                                   "--runtime", str(out), "--id", dead_id, "--redis-cli", args.redis_cli]
                    if execute:
                        args_replay.append("--execute")
                    return command(args_replay)

                report["delivery"] = stats_checks(proxy, lambda *argv: command([*redis_cli, *argv]),
                        redis_inspect,
                        sql, GATEWAY_PORT, APP_PORT, replace_app,
                        lambda: start_app("aggregation-parallel.log", SECOND_APP_PORT), wait_until, diagnose_stats, replay_archived)
                if not args.delivery_only:
                    core = [sys.executable, str(ROOT / "scripts/verify-core.py"), "--database", SCHEMA,
                            "--mysql", args.mysql, "--redis-cli", args.redis_cli, "--mysql-port", str(MYSQL_PORT),
                            "--redis-port", str(REDIS_PORT), "--gateway-port", str(GATEWAY_PORT),
                            "--short-port", str(APP_PORT)]
                    with (out / "core.log").open("wb") as log:
                        subprocess.run(core, check=True, stdout=log, stderr=subprocess.STDOUT, timeout=160)
                    report["core"] = "core.log"
        if args.ladder_jmeter and report["jmeter_pilot"]["first_observed_failure"] is not None:
            raise RuntimeError("An observed ladder point failed the frozen acceptance gates")
        report["result"] = "passed"
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        report["elapsed_s"] = round(time.monotonic() - started, 3)
        (out / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Evidence: {out / 'result.json'}")


if __name__ == "__main__":
    main()
