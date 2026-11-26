"""Join webhooks with open periods and classify each closed period.

Pure functions, no network: easy to test with made-up data.

Classes, per closed open period:
  OK             one critical sent before the period ended, plus one resolved
  MISLABEL       no critical, two resolved; the opening went out labelled resolved
  DROP           no critical, exactly one resolved, the automation fired once
  LATE_CRITICAL  the critical was sent after the period ended
  OTHER          anything else (the reason is given)
"""
import json
import re
from datetime import datetime, timezone

from .config import PERIOD_ID_OFFSET

MISLABEL_WINDOW_S = 70  # a mislabelled opening is sent within this many seconds of the start
# A critical counts as late when it was sent after dateEnded. Sentry's send log
# shares a clock with dateEnded, so no slack is given there. When only the local
# receive time is known, allow this much for the network and the local clock.
RECEIVE_SLACK_S = 2
BREACH_ABOVE = 1  # the monitor opens when count() > 1
FAILURES = ("DROP", "MISLABEL")
CLASSES = ("OK", "DROP", "MISLABEL", "LATE_CRITICAL", "OTHER")


def to_epoch(text):
    """Parse an ISO time from the Sentry API into epoch seconds (UTC)."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    parsed = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00").replace(" ", "T", 1))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def breach_value(text):
    """The metric value quoted in description_text.

    The text reads like 'count() of errors was 4.0 in the last minute'.
    """
    text = text or ""
    match = re.search(r"\bwas (-?\d+(?:\.\d+)?)", text) or re.search(r"(-?\d+(?:\.\d+)?)", text)
    return float(match.group(1)) if match else None


# data.metric_alert.status in the webhook is a number.
STATUS_NAMES = {1: "open", 2: "closed", 10: "warning", 20: "critical"}


def _hook_from_body(body):
    """Pick the fields we need out of one metric_alert webhook body. None if it is not one."""
    if not isinstance(body, dict):
        return None
    data = body.get("data") or {}
    alert = data.get("metric_alert")
    if not isinstance(alert, dict) or alert.get("id") is None:
        return None
    text = data.get("description_text")
    status = alert.get("status")
    return {
        "period": str(int(alert["id"]) - PERIOD_ID_OFFSET),
        "rule": str((alert.get("alert_rule") or {}).get("id") or "") or None,
        "action": body.get("action"),
        "status": f"{status} ({STATUS_NAMES[status]})" if status in STATUS_NAMES else status,
        "text": text,
        "value": breach_value(text),
    }


def parse_webhooks(records):
    """Receiver log records -> metric_alert webhooks."""
    hooks = []
    for rec in records:
        hook = _hook_from_body(rec.get("body"))
        if not hook:
            continue
        headers = {k.lower(): v for k, v in (rec.get("headers") or {}).items()}
        hook.update(
            received_at=rec["received_at"],
            sent_at=None,
            request_id=headers.get("request-id"),
            response_code=None,
            signature_ok=rec.get("signature_ok"),
        )
        hooks.append(hook)
    return hooks


def merge_send_log(hooks, entries):
    """Add Sentry's own send times to the received webhooks.

    Returns (hooks, orphans). A send in Sentry's log that the receiver never got
    still counts as sent: if the log entry carries the request body, it becomes
    a hook with received_at None. Without a body it cannot be tied to a period
    and is returned as an orphan (time and action only).
    """
    by_request = {h["request_id"]: h for h in hooks if h.get("request_id")}
    orphans = []
    for entry in entries:
        event_type = str(entry.get("eventType") or "")
        if not event_type.startswith("metric_alert."):
            continue
        logged_at = to_epoch(entry.get("date"))
        duration = entry.get("durationMs")
        # The log line is written after the answer came back: subtract the round trip.
        sent_at = logged_at - duration / 1000 if logged_at and isinstance(duration, (int, float)) else logged_at
        hook = by_request.get(entry.get("requestId"))
        if hook:
            hook["sent_at"] = sent_at
            hook["response_code"] = entry.get("responseCode")
            continue
        body = entry.get("request_body") or entry.get("requestBody")
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                body = None
        extra = _hook_from_body(body)
        orphan = {
            "action": event_type.split(".", 1)[1],
            "subject": str(entry.get("subjectId") or "") or None,  # the monitor's alert rule id
            "sent_at": sent_at,
            "request_id": entry.get("requestId"),
            "response_code": entry.get("responseCode"),
        }
        if extra and sent_at is not None:
            extra.update(orphan, received_at=None, signature_ok=None)
            hooks.append(extra)
        else:
            orphans.append(orphan)
    for hook in hooks:
        # Best estimate of when Sentry sent it. Sentry's own log shares a clock
        # with dateStarted and dateEnded; the local receive time is the fallback.
        hook["t"] = hook["sent_at"] if hook.get("sent_at") is not None else hook["received_at"]
    return hooks, orphans


def classify(period, hooks, fires=None, orphans=()):
    """Classify one closed period. Returns (class, reason).

    period: {"start": epoch, "end": epoch}
    hooks:  this period's webhooks (see parse_webhooks / merge_send_log)
    fires:  how many times the automation fired for this period, or None if unknown
    orphans: sends in Sentry's log, inside this period's time window, that never arrived
    """
    start, end = period["start"], period["end"]
    hooks = sorted(hooks, key=lambda h: h["t"])
    crit = [h for h in hooks if h["action"] == "critical"]
    res = [h for h in hooks if h["action"] == "resolved"]
    odd = sorted({str(h["action"]) for h in hooks} - {"critical", "resolved"})
    fired = "unknown" if fires is None else str(fires)
    seen = f"{len(crit)} critical, {len(res)} resolved, automation fires: {fired}"

    if odd:
        return "OTHER", f"unexpected webhook action(s) {', '.join(odd)}; {seen}"

    if len(crit) == 1:
        slack = 0 if crit[0].get("sent_at") is not None else RECEIVE_SLACK_S
        if crit[0]["t"] > end + slack:
            return "LATE_CRITICAL", (
                f"critical sent {crit[0]['t'] - end:.1f} s after the period ended; {seen}"
            )
        if len(res) == 1:
            return "OK", ""
        return "OTHER", f"critical sent in time, but not exactly one resolved; {seen}"
    if len(crit) > 1:
        return "OTHER", f"more than one critical; {seen}"

    # No critical from here on.
    if orphans:
        kinds = ", ".join(sorted({str(o["action"]) for o in orphans}))
        return "OTHER", (
            f"no critical received, but Sentry's send log has undelivered send(s) ({kinds}) in "
            f"this period's time window (delivery problem, not the bug); {seen}"
        )
    if len(res) == 2:
        first_after = res[0]["t"] - start
        breach = [h for h in res if h["value"] is not None and h["value"] > BREACH_ABOVE]
        if breach and first_after <= MISLABEL_WINDOW_S:
            return "MISLABEL", (
                f"no critical; two resolved, the first {first_after:.1f} s after the start; "
                f"one says {breach[0]['text']!r} (the breach value)"
            )
        why = []
        if not breach:
            why.append("neither description_text shows a value above the threshold")
        if first_after > MISLABEL_WINDOW_S:
            why.append(f"the first came {first_after:.1f} s after the start (limit {MISLABEL_WINDOW_S} s)")
        return "OTHER", f"no critical and two resolved, but {' and '.join(why)}; {seen}"
    if len(res) == 1:
        if fires is None:
            return "DROP", "no critical, one resolved (automation fire count not available)"
        if fires == 1:
            return "DROP", "no critical, one resolved, the automation fired once"
        return "OTHER", (
            f"no critical and one resolved, but the automation fired {fires} times "
            "(expected 1 for a DROP)"
        )
    if not res:
        return "OTHER", f"no webhooks at all for this period; {seen}"
    return "OTHER", f"no critical; {seen}"


def percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    idx = min(len(values) - 1, max(0, round(p / 100 * (len(values) - 1))))
    return round(values[idx], 1)


def stats(values):
    values = [v for v in values if v is not None]
    return {
        "n": len(values),
        "min": percentile(values, 0),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "max": percentile(values, 100),
    }


def summarize(periods, hooks, fires, orphans, now, settle_s):
    """Classify every period and build the numbers for the report.

    periods: list of {"id", "monitor", "group", "start", "end" (None while open)}
    fires:   {period id: {"count": int, "last": epoch or None}}
    Closed periods are classified once they have been closed for settle_s seconds;
    younger ones are counted as "settling" (their last webhook may still be on its way).
    """
    by_period = {}
    for hook in hooks:
        by_period.setdefault(hook["period"], []).append(hook)

    # monitor -> alert rule id, as seen in that monitor's webhooks. An undelivered
    # send in Sentry's log names only the rule, so this ties it to a monitor.
    rule_of = {}
    for period in periods:
        for hook in by_period.get(period["id"], []):
            if hook.get("rule"):
                rule_of[period["monitor"]] = hook["rule"]

    rows, counts = [], {name: 0 for name in CLASSES}
    still_open = settling = 0
    for period in sorted(periods, key=lambda p: p["start"]):
        mine = sorted(by_period.get(period["id"], []), key=lambda h: h["t"])
        if period["end"] is None:
            still_open += 1
            continue
        if now - period["end"] < settle_s:
            settling += 1
            continue
        fire = fires.get(period["id"])
        window = (period["start"] - 5, period["end"] + 30)
        rule = rule_of.get(period["monitor"])
        near = [
            o
            for o in orphans
            if o["sent_at"]
            and window[0] <= o["sent_at"] <= window[1]
            and (rule is None or o.get("subject") is None or o["subject"] == rule)
        ]
        kind, why = classify(period, mine, fire["count"] if fire else None, near)
        counts[kind] += 1
        rows.append({**period, "class": kind, "why": why, "hooks": mine, "fires": fire})

    ok = [r for r in rows if r["class"] == "OK"]
    closed = len(rows)
    failures = sum(counts[name] for name in FAILURES)
    return {
        "closed": closed,
        "failures": failures,
        "counts": counts,
        "open": still_open,
        "settling": settling,
        "latency_seconds": {
            "critical_after_open": stats(
                [h["t"] - r["start"] for r in ok for h in r["hooks"] if h["action"] == "critical"]
            ),
            "resolved_after_close": stats(
                [h["t"] - r["end"] for r in ok for h in r["hooks"] if h["action"] == "resolved"]
            ),
            "open_period_length": stats([r["end"] - r["start"] for r in rows]),
        },
        "rows": rows,
    }
