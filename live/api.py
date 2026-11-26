"""Small Sentry API client: retries, rate limits, cursor pagination."""
import re
import time

import requests


class APIError(Exception):
    def __init__(self, method, path, status, body):
        self.method, self.path, self.status, self.body = method, path, status, body
        super().__init__(f"{method} {path} -> HTTP {status}: {str(body)[:400]}")


class SentryAPI:
    def __init__(self, base, token):
        self.base = base
        self.session = requests.Session()
        self.session.headers.update(
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        )

    def raw(self, method, path, params=None, body=None, attempts=5):
        """Return (status, parsed body, response headers). Retries 429, 5xx and network errors."""
        url = path if path.startswith("http") else self.base + path
        last = None
        for attempt in range(attempts):
            try:
                resp = self.session.request(method, url, params=params, json=body, timeout=30)
            except requests.RequestException as exc:
                last = (0, f"network error: {type(exc).__name__}", {})
                time.sleep(min(2**attempt, 15))
                continue
            try:
                data = resp.json() if resp.content else None
            except ValueError:
                data = resp.text
            last = (resp.status_code, data, resp.headers)
            if resp.status_code == 429:
                time.sleep(min(float(resp.headers.get("Retry-After") or 2**attempt), 30))
                continue
            if resp.status_code >= 500 and method == "GET":
                time.sleep(min(2**attempt, 15))
                continue
            return last
        return last

    def call(self, method, path, params=None, body=None):
        status, data, _ = self.raw(method, path, params=params, body=body)
        if not 200 <= status < 300:
            raise APIError(method, path, status, data)
        return data

    def get(self, path, **params):
        return self.call("GET", path, params=params or None)

    def post(self, path, body):
        return self.call("POST", path, body=body)

    def delete(self, path):
        """Delete; a 404 counts as already gone. Returns True if something was deleted."""
        status, data, _ = self.raw("DELETE", path)
        if status == 404:
            return False
        if not 200 <= status < 300:
            raise APIError("DELETE", path, status, data)
        return True

    def pages(self, path, max_pages=20, **params):
        """Yield the items of a list endpoint, following Link cursors."""
        url, query = path, dict(params)
        for _ in range(max_pages):
            status, data, headers = self.raw("GET", url, params=query)
            if not 200 <= status < 300:
                raise APIError("GET", path, status, data)
            if not isinstance(data, list):
                return
            yield from data
            match = re.search(r'<([^>]+)>;\s*rel="next";\s*results="true"', headers.get("Link", ""))
            if not match or not data:
                return
            url, query = match.group(1), None
