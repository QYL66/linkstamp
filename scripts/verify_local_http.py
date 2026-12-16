"""Shared loopback-only HTTP helpers for LinkStamp's isolated runner."""

import json
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_json(url, payload=None, headers=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(url, data, {"Content-Type": "application/json", **(headers or {})})
    with build_opener(NoRedirect()).open(request, timeout=20) as response:
        result = json.load(response)
    assert result.get("code") == "0", result
    return result.get("data")
