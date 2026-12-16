"""Deterministic HTTP/cache interleavings against the disposable verification stack."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import queue
import secrets
import socket
import socketserver
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import Request, build_opener

from verify_local_http import NoRedirect, http_json


STREAM = b"short-link:stats-stream"


def frame(reader):
    line = reader.readline()
    if not line:
        raise EOFError
    kind, length = line[:1], line[1:-2]
    if kind in (b"$", b"!", b"=") and int(length) >= 0:
        payload = reader.read(int(length) + 2)
        return line + payload, payload[:-2]
    if kind in (b"*", b"%", b"~", b">", b"|") and int(length) >= 0:
        items = [frame(reader) for _ in range(int(length) * (2 if kind in (b"%", b"|") else 1))]
        return line + b"".join(raw for raw, _ in items), [value for _, value in items]
    return line, length


@dataclass
class Gate:
    commands: tuple[bytes, ...]
    key: bytes
    action: str
    reached: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    discard: bool = False

    def wait(self):
        assert self.reached.wait(10), f"No {self.commands!r} for {self.key!r} at barrier"


class RedisProxy(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, port, redis_port):
        super().__init__(("127.0.0.1", port), ProxyConnection)
        self.redis_port = redis_port
        self.gates = []
        self.lock = threading.Lock()

    def arm(self, commands, key, action):
        gate = Gate(commands, key, action)
        with self.lock:
            self.gates.append(gate)
        return gate

    def match(self, args):
        if not isinstance(args, list) or not args:
            return None
        with self.lock:
            for gate in self.gates:
                if args[0].upper() in gate.commands and gate.key in args[1:]:
                    self.gates.remove(gate)
                    return gate
        return None


class ProxyConnection(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.create_connection(("127.0.0.1", self.server.redis_port), timeout=5) as backend:
            backend.settimeout(None)
            outstanding = queue.Queue()

            def responses():
                try:
                    with backend.makefile("rb") as source:
                        while True:
                            raw, value = frame(source)
                            pushed = raw.startswith((b">", b"|")) or (
                                isinstance(value, list) and value and value[0] in (b"message", b"pmessage", b"smessage")
                            )
                            gate = None if pushed else outstanding.get(timeout=20)
                            if gate and gate.action == "hold-reply":
                                gate.reached.set()
                                gate.release.wait(22)
                            if gate and gate.action == "reject":
                                raw = b"-ERR verification injected command rejection\r\n"
                            self.request.sendall(raw)
                except (EOFError, OSError, queue.Empty):
                    pass
                finally:
                    try:
                        self.request.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

            receiver = threading.Thread(target=responses, daemon=True)
            receiver.start()
            try:
                with self.request.makefile("rb") as source:
                    while True:
                        raw, args = frame(source)
                        gate = self.server.match(args)
                        if gate and gate.action != "hold-reply":
                            gate.reached.set()
                            if gate.action == "hold-command":
                                gate.release.wait(15)
                                if gate.discard:
                                    return
                            if gate.action == "reject":
                                raw = b"*1\r\n$4\r\nPING\r\n"
                        outstanding.put(gate)
                        backend.sendall(raw)
            except (EOFError, OSError):
                pass


def race_checks(proxy, http_port, gateway_port, redis, sql, expect):
    api = f"http://127.0.0.1:{gateway_port}/api/short-link/admin/v1"
    origin = "https://example.test/old"
    destination = "https://example.test/new"
    name = "review" + secrets.token_hex(4)
    password = "LocalReview-" + secrets.token_hex(8)
    http_json(api + "/user", {"username": name, "password": password, "realName": "Local verification",
                              "phone": "137" + str(secrets.randbelow(10 ** 8)).zfill(8),
                              "mail": name + "@example.test"})
    token = http_json(api + "/user/login", {"username": name, "password": password})["token"]
    headers = {"username": name, "token": token}
    gid = http_json(api + "/group", headers=headers)[0]["gid"]
    opener = build_opener(NoRedirect())
    records = []

    def redirect(url):
        try:
            with opener.open(Request(url), timeout=15) as response:
                return [response.status, response.headers.get("Location")]
        except HTTPError as result:
            with result:
                location = result.headers.get("Location")
                return [result.code, urljoin(url, location) if location else None]

    def create():
        return http_json(api + "/create", {"originUrl": origin, "gid": gid, "createdType": 1,
                         "validDateType": 0, "describe": "disposable cache verification"}, headers)["fullShortUrl"]

    for order in ("invalidate-before-commit", "old-read-before-invalidate"):
        url = create()
        full = url.removeprefix("http://")
        assert url.startswith(f"http://127.0.0.1:{http_port}/")
        key = f"short-link:goto:{full}"
        lock_key = f"short-link:lock:goto:{full}".encode()
        update = {"originUrl": destination, "gid": gid, "originGid": gid, "fullShortUrl": full,
                  "validDateType": 0, "describe": "verified update"}
        if order == "invalidate-before-commit":
            assert redirect(url) == [302, origin]
        gate = proxy.arm((b"DEL", b"UNLINK") if order == "invalidate-before-commit" else (b"SET", b"PSETEX"),
                         key.encode(), "hold-reply" if order == "invalidate-before-commit" else "hold-command")
        with ThreadPoolExecutor(max_workers=2) as executor:
            try:
                if order == "invalidate-before-commit":
                    writer = executor.submit(http_json, api + "/update", update, headers)
                    gate.wait()
                    assert redis("GET", key) == ""
                    watcher = proxy.arm((b"EVAL", b"EVALSHA"), lock_key, "observe")
                    reader = executor.submit(redirect, url)
                    if expect == "legacy":
                        assert reader.result(8) == [302, origin]
                    else:
                        watcher.wait()
                        assert not reader.done()
                else:
                    reader = executor.submit(redirect, url)
                    gate.wait()
                    watcher = proxy.arm((b"EVAL", b"EVALSHA"), lock_key, "observe")
                    writer = executor.submit(http_json, api + "/update", update, headers)
                    if expect == "legacy":
                        writer.result(8)
                    else:
                        watcher.wait()
                        assert not writer.done()
            finally:
                gate.release.set()
            concurrent_redirect = reader.result(10)
            writer.result(10)
        shard_select = " UNION ALL ".join(
            f"SELECT origin_url FROM t_link_{index} WHERE full_short_url='{full}' AND del_flag=0"
            for index in range(16))
        stored = sql(shard_select)
        cached = redis("GET", key)
        final_http = redirect(url)
        expected = origin if expect == "legacy" else destination
        assert stored == destination and final_http == [302, expected], (order, stored, cached, final_http)
        records.append({"order": order, "concurrent_response": concurrent_redirect, "committed_target": stored,
                        "cache_before_final_read": cached, "final_response": final_http})
    report = {"isolation": sql("SELECT @@transaction_isolation"), "expected_version": expect, "orders": records}
    if expect == "fixed":
        url = create()
        full = url.removeprefix("http://")
        key = f"short-link:goto:{full}"
        missing = f"short-link:is-null:goto_{full}"
        update = {"originUrl": destination, "gid": gid, "originGid": gid, "fullShortUrl": full,
                  "validDateType": 0, "describe": "rollback test"}
        assert redirect(url) == [302, origin]
        failure = proxy.arm((b"DEL", b"UNLINK"), key.encode(), "reject")
        try:
            http_json(api + "/update", update, headers)
        except (HTTPError, AssertionError):
            failure.wait()
        else:
            raise AssertionError("Cache invalidation error did not reject the update")
        assert redirect(url) == [302, origin]
        update.update(validDateType=1, validDate=int(time.time() * 1000) - 60000)
        http_json(api + "/update", update, headers)
        not_found = [302, urljoin(url, "/page/notfound")]
        assert redirect(url) == not_found and redis("GET", missing) == "-"
        update.update(validDateType=0, validDate=None)
        http_json(api + "/update", update, headers)
        assert redis("GET", missing) == "" and redirect(url) == [302, destination]
        identity = {"gid": gid, "fullShortUrl": full}
        http_json(api + "/recycle-bin/save", identity, headers)
        assert redirect(url) == not_found and redis("GET", missing) == "-"
        http_json(api + "/recycle-bin/recover", identity, headers)
        assert redis("GET", missing) == "" and redirect(url) == [302, destination]
        report["transition_assertions"] = ["redis_delete_failure_rolls_back", "expiry",
                                           "renewal_clears_negative", "recycle_and_recover"]
    return report
