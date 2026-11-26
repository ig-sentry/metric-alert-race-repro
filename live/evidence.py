"""Collect evidence from sentry.io and keep a local copy under out/.

  open periods   /organizations/{org}/open-periods/?groupId=<id>
  fires          /organizations/{org}/workflows/<id>/group-history/
  send log       /sentry-apps/<slug>/webhook-requests/ (Sentry keeps only the latest 100)
  receiver log   out/webhooks.jsonl
"""
import json
import math
import time
from datetime import datetime, timezone

from . import classify, config
from .api import APIError


def _utc(epoch, fmt="%Y-%m-%dT%H:%M:%S"):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(fmt)


def read_jsonl(path):
    rows = []
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        pass  # a line still being written
    except OSError:
        pass
    return rows


class Evidence:
    def __init__(self, api, settings, state):
        self.api = api
        self.org = f"/organizations/{settings.org}"
        self.org_slug = settings.org
        self.state = state
        self.started = state["started_at"]
        self.groups = {}  # monitor number -> group id
        self.periods = {}  # open period id -> period
        self.fires = {}  # open period id -> {"count", "last", "final"}
        self.send_log = {}  # key -> entry from Sentry's send log
        self.send_log_path = None
        self.warnings = []
        self._warned = set()

    def warn(self, key, text):
        if key not in self._warned:
            self._warned.add(key)
            self.warnings.append(text)
            print(f"  warning: {text}", flush=True)

    # --- Sentry's send log ---------------------------------------------------

    def poll_send_log(self):
        slug = self.state["app"]["slug"]
        paths = [self.send_log_path] if self.send_log_path else [
            f"/sentry-apps/{slug}/webhook-requests/",
            f"/sentry-apps/{slug}/requests/",
        ]
        entries = None
        for path in paths:
            try:
                entries = self.api.get(path, organizationSlug=self.org_slug)
                self.send_log_path = path
                break
            except APIError as err:
                last = err
        if entries is None:
            self.warn("send_log", f"cannot read Sentry's send log (HTTP {last.status}); using receive times only")
            return
        new = []
        for entry in entries if isinstance(entries, list) else []:
            key = entry.get("requestId") or f"{entry.get('date')}|{entry.get('eventType')}"
            if key not in self.send_log:
                self.send_log[key] = entry
                new.append(entry)
        if new:
            with config.SEND_LOG_COPY.open("a", encoding="utf-8") as fh:
                for entry in new:
                    fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
        if isinstance(entries, list) and len(entries) >= 100 and len(new) >= 100:
            self.warn("send_log_gap", "Sentry's send log rolled over between two polls; some sends may be missing from the local copy")

    # --- open periods --------------------------------------------------------

    def _find_groups(self):
        missing = [i for i in self.state["monitors"] if i not in self.groups]
        if not missing:
            return
        for i in missing:
            try:
                det = self.api.get(f"{self.org}/detectors/{self.state['monitors'][i]}/")
            except APIError:
                continue
            group = det.get("latestGroup") or {}
            if group.get("id"):
                self.groups[i] = str(group["id"])
        if all(i in self.groups for i in self.state["monitors"]):
            return
        # Fallback: the fire history names the monitor and the issue of every fire.
        by_detector = {str(det_id): i for i, det_id in self.state["monitors"].items()}
        try:
            rows = self.api.get(
                f"{self.org}/workflows/{self.state['workflow_id']}/group-history/",
                per_page=100,
                start=_utc(self.started - 60),
                end=_utc(time.time() + 60),
            )
        except APIError:
            return
        for row in rows if isinstance(rows, list) else []:
            i = by_detector.get(str((row.get("detector") or {}).get("id")))
            if i and (row.get("group") or {}).get("id"):
                self.groups.setdefault(i, str(row["group"]["id"]))

    def poll_periods(self):
        self._find_groups()
        for i, det_id in self.state["monitors"].items():
            group = self.groups.get(i)
            params = {"groupId": group} if group else {"detectorId": det_id}
            try:
                rows = list(self.api.pages(f"{self.org}/open-periods/", per_page=100, **params))
            except APIError as err:
                self.warn("periods", f"cannot read open periods (HTTP {err.status}): {str(err.body)[:120]}")
                continue
            for row in rows:
                start = classify.to_epoch(row.get("start") or row.get("dateStarted"))
                if start is None or start < self.started - 5:
                    continue
                end = classify.to_epoch(row.get("end") or row.get("dateEnded"))
                self.periods[str(row["id"])] = {
                    "id": str(row["id"]),
                    "monitor": int(i),
                    "group": group,
                    "start": start,
                    "end": end,
                    "activities": [
                        {"type": a.get("type"), "value": a.get("value"), "at": classify.to_epoch(a.get("dateCreated"))}
                        for a in (row.get("activities") or [])
                    ],
                }

    # --- automation fires ----------------------------------------------------

    def poll_fires(self, now, refresh=()):
        """Count the automation's fires per closed period (one windowed query each)."""
        workflow = self.state["workflow_id"]
        for pid, period in self.periods.items():
            if period["end"] is None or not period["group"]:
                continue
            known = self.fires.get(pid)
            if known and known["final"] and pid not in refresh:
                continue
            if now - period["end"] < config.SETTLE_S:
                continue
            try:
                rows = self.api.get(
                    f"{self.org}/workflows/{workflow}/group-history/",
                    per_page=100,
                    start=_utc(math.floor(period["start"]) - 5),
                    end=_utc(math.ceil(period["end"]) + 30),
                )
            except APIError as err:
                self.warn("fires", f"cannot read automation fire history (HTTP {err.status}): {str(err.body)[:120]}")
                return
            count, last = 0, None
            for row in rows if isinstance(rows, list) else []:
                if str((row.get("group") or {}).get("id")) == period["group"]:
                    count += int(row.get("count") or 0)
                    last = classify.to_epoch(row.get("lastTriggered"))
            self.fires[pid] = {"count": count, "last": last, "final": True}

    # --- all together --------------------------------------------------------

    def collect(self, refresh_failures=False):
        now = time.time()
        self.poll_send_log()
        self.poll_periods()
        self.poll_fires(now)
        summary = self.summary(now)
        if refresh_failures:
            # Look at the odd periods once more, now that everything has settled.
            odd = [r["id"] for r in summary["rows"] if r["class"] != "OK"]
            if odd:
                self.poll_fires(now, refresh=odd)
                summary = self.summary(now)
        self.save()
        return summary

    def summary(self, now=None):
        hooks = classify.parse_webhooks(read_jsonl(config.WEBHOOK_LOG))
        hooks, orphans = classify.merge_send_log(hooks, self.send_log.values())
        fires = {pid: f for pid, f in self.fires.items()}
        result = classify.summarize(
            list(self.periods.values()), hooks, fires, orphans, now or time.time(), config.SETTLE_S
        )
        signed = [h for h in hooks if h.get("signature_ok") is not None]
        result["webhooks"] = {
            "received": sum(1 for h in hooks if h.get("received_at") is not None),
            "in_sentry_send_log": sum(
                1 for h in hooks if h.get("sent_at") is not None and h.get("received_at") is not None
            ),
            "undelivered": sum(1 for h in hooks if h.get("received_at") is None) + len(orphans),
            "signature_ok": sum(1 for h in signed if h["signature_ok"]),
            "signature_failed": sum(1 for h in signed if not h["signature_ok"]),
        }
        result["warnings"] = list(self.warnings)
        return result

    def save(self):
        data = {"periods": self.periods, "fires": self.fires, "groups": self.groups}
        tmp = config.EVIDENCE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        tmp.replace(config.EVIDENCE_FILE)
