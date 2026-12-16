"""Exercise the built console against real gateway responses, delaying one older response."""

from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright


class StaticConsole(SimpleHTTPRequestHandler):
    def do_GET(self):
        if str(urlsplit(self.path).path).startswith(("/home/", "/login")):
            self.path = "/index.html"
        super().do_GET()

    def log_message(self, *args):
        pass


def browser_dashboard(console, chrome, gateway_port, out, auth):
    assert (console / "index.html").exists(), "Build console-vue first"
    out.mkdir(exist_ok=True)
    with ThreadingHTTPServer(("127.0.0.1", 38018), partial(StaticConsole, directory=console)) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(executable_path=str(chrome), headless=True)
                try:
                    context = browser.new_context(timezone_id="Asia/Shanghai", viewport={"width": 1440, "height": 960})
                    page = context.new_page()
                    page.clock.set_fixed_time(datetime(2026, 5, 3, 12, tzinfo=ZoneInfo("Asia/Shanghai")))
                    page.add_init_script(f"localStorage.setItem('username',{auth['username']!r});"
                                         f"localStorage.setItem('token',{auth['token']!r});")
                    held = []
                    requests = []
                    dates_seen = {}

                    def traffic(route):
                        parts = urlsplit(route.request.url)
                        if f"{parts.scheme}://{parts.netloc}" != url:
                            return route.abort()
                        if not parts.path.startswith("/api/"):
                            return route.continue_()
                        destination = f"http://127.0.0.1:{gateway_port}{parts.path}?{parts.query}"
                        options = parse_qs(parts.query)
                        if "/stats" in parts.path:
                            requests.append({"path": parts.path, "start": options.get("startDate", [None])[0],
                                             "page": options.get("current", [None])[0]})
                        if (parts.path.endswith("/stats/access-record") and options.get("current") == ["2"]
                                and options.get("startDate") == ["2026-05-02 00:00:00"] and not held):
                            held.append((route, destination))
                            return
                        backend = route.fetch(url=destination, max_redirects=0)
                        if parts.path.endswith("/stats/access-record"):
                            record = backend.json().get("data")
                            if record:
                                dates_seen[options["startDate"][0]] = int(record["total"])
                        route.fulfill(response=backend)

                    page.route("**/*", traffic)
                    page.goto(url + "/home/space", wait_until="domcontentloaded")
                    page.get_by_role("button", name="查看访问统计").first.click()
                    dialog = page.get_by_role("dialog")
                    start_date = dialog.get_by_placeholder("开始日期")

                    def choose(label, date):
                        start_date.click()
                        page.get_by_role("button", name=label, exact=True).click()
                        expect(start_date).to_have_value(date)

                    choose("昨天", "2026-05-02")
                    expect(dialog.get_by_text("去重访客 27 人", exact=False)).to_be_visible()
                    dialog.get_by_role("tab", name="历史记录").click()
                    expect(dialog.locator(".el-pagination__total")).to_contain_text("27")
                    dialog.locator(".el-pager").get_by_text("2", exact=True).click()
                    for _ in range(50):
                        if held:
                            break
                        page.wait_for_timeout(50)
                    assert len(held) == 1, requests
                    choose("今天", "2026-05-03")
                    expect(dialog.locator(".el-pagination__total")).to_contain_text("2")
                    obsolete, destination = held[0]
                    stale_response = obsolete.fetch(url=destination, max_redirects=0)
                    stale_data = stale_response.json()["data"]
                    assert len(stale_data["records"]) == 10 and int(stale_data["total"]) == 27, stale_data
                    obsolete.fulfill(response=stale_response)
                    page.wait_for_timeout(300)
                    expect(dialog.locator(".el-pagination__total")).to_contain_text("2")
                    expect(dialog.locator(".el-pagination__total")).not_to_contain_text("27")
                    expect(dialog.get_by_role("cell", name="192.0.2.1", exact=True)).to_have_count(2)
                    assert dates_seen["2026-05-03 00:00:00"] == 2, dates_seen
                    page.screenshot(path=out / "dashboard-race.png")
                    dialog.locator(".el-dialog__headerbtn").click()
                    expect(dialog).not_to_be_visible()
                    with page.expect_response(lambda response: urlsplit(response.url).path.endswith("/stats/group")):
                        page.get_by_role("button", name="分组统计").click()
                    expect(dialog.get_by_text("共 1 条短链")).to_be_visible()
                    assert any(request["path"].endswith("/stats/group") for request in requests), requests
                    dialog.locator(".el-dialog__headerbtn").click()
                    expect(dialog).not_to_be_visible()
                    return {"browser": browser.version, "real_mysql_rows_in_old_page": 10,
                            "new_page_rows_after_late_response": 2, "group_dialog_open_and_close": True,
                            "requests": requests, "screenshot": "dashboard-race.png"}
                finally:
                    browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
