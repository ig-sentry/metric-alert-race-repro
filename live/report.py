"""Write out/report.md and out/report.json from a classified summary."""
import json
from datetime import datetime, timezone

from . import classify, config
from .evidence import read_jsonl

NOT_OK = ("DROP", "MISLABEL", "LATE_CRITICAL", "OTHER")


def verdict(summary):
    failures, closed = summary["failures"], summary["closed"]
    if failures:
        return (
            f"BUG REPRODUCED: {failures} failure{'' if failures == 1 else 's'} "
            f"in {closed} open periods"
        )
    return (
        f"NOT SEEN in {closed} open periods "
        "(expected rate about 1-2%; rerun or raise TARGET_PERIODS)"
    )


def junior_line(row):
    return (
        "To confirm in Sentry's backend, ask Junior (Sentry's Slack bot) to check "
        f"open period {row['open_period_id']} in group {row['group_id']}."
    )


def timeline(row, sends):
    """Events of one period, in seconds relative to dateStarted."""
    start, end = row["start"], row["end"]
    events = [(0.0, "open period starts (dateStarted): the metric issue opens")]
    events.append((end - start, "open period ends (dateEnded): the issue auto-resolves"))
    # A burst opens its period one to two minutes later. Show every burst of this
    # monitor from the last cycle and a bit, so the one that opened the period is in.
    for sent in sends:
        if sent.get("monitor") == row["monitor"] and start - config.CYCLE_S - 30 <= sent["sent_at"] <= start:
            events.append((sent["sent_at"] - start, f"burst of {config.BURST} error events sent"))
    fire = row.get("fires")
    if fire and fire.get("last") is not None:
        count = fire["count"]
        events.append(
            (
                fire["last"] - start,
                f"automation fired ({count} fire{'' if count == 1 else 's'} for this period; "
                "this is the time of the last one)",
            )
        )
    elif fire:
        events.append((end - start, f"automation fires for this period: {fire['count']}"))
    for hook in row["hooks"]:
        note = f"webhook `{hook['action']}` sent: status {hook['status']}, description_text {hook['text']!r}"
        if hook.get("received_at") is None:
            note += " (in Sentry's send log, never received)"
        elif hook.get("sent_at") is None:
            note += " (receive time; not found in Sentry's send log)"
        events.append((hook["t"] - start, note))
    events.sort(key=lambda e: e[0])
    return [{"t": round(t, 1), "what": what} for t, what in events]


def build(summary, meta):
    sends = read_jsonl(config.SENDS_LOG)
    detail = []
    for row in summary["rows"]:
        if row["class"] not in NOT_OK:
            continue
        detail.append(
            {
                "class": row["class"],
                "why": row["why"],
                "monitor": row["monitor"],
                "group_id": row["group"],
                "open_period_id": row["id"],
                "date_started_utc": datetime.fromtimestamp(row["start"], timezone.utc).isoformat(
                    timespec="milliseconds"
                ),
                "open_period_length": round(row["end"] - row["start"], 1),
                "timeline": timeline(row, sends),
            }
        )
    failures = [d for d in detail if d["class"] in classify.FAILURES]
    return {
        "verdict": verdict(summary),
        **meta,
        "open_periods_closed": summary["closed"],
        "failures": summary["failures"],
        "counts": summary["counts"],
        "not_counted": {"still_open": summary["open"], "closed_too_recently": summary["settling"]},
        "latency_seconds": summary["latency_seconds"],
        "webhooks": summary["webhooks"],
        "warnings": summary["warnings"],
        "failure_periods": failures,
        "other_periods": [d for d in detail if d["class"] not in classify.FAILURES],
        "confirm": [junior_line(d) for d in failures],
    }


def _fmt(value):
    return "-" if value is None else f"{value:.1f}"


def _period_md(n, item):
    lines = [
        f"### {n}. {item['class']}: monitor {item['monitor']}",
        "",
        f"- group id: `{item['group_id']}`",
        f"- open period id: `{item['open_period_id']}`",
        f"- dateStarted (UTC): {item['date_started_utc']}",
        f"- open period length: {item['open_period_length']} s",
        f"- why: {item['why']}",
        "",
        "| t (s) | what happened |",
        "|---:|---|",
    ]
    lines += [f"| {e['t']:+.1f} | {e['what']} |" for e in item["timeline"]]
    return lines + [""]


def to_markdown(report):
    counts, lat = report["counts"], report["latency_seconds"]
    lines = [
        "# Metric-alert race repro: report",
        "",
        f"**{report['verdict']}**",
        "",
        f"Run `{report['runid']}`: {report['monitors']} monitors, one burst of {config.BURST} errors per "
        f"monitor every {config.CYCLE_S} s, {report['bursts_sent']} bursts in "
        f"{report['load_seconds'] / 60:.0f} min. Stopped because: {report['stop_reason']}.",
        "",
        "This file holds real ids. Keep it local.",
        "",
        "## Counts",
        "",
        "| class | open periods |",
        "|---|---:|",
    ]
    lines += [f"| {name} | {counts[name]} |" for name in classify.CLASSES]
    lines += [
        f"| **closed, classified** | **{report['open_periods_closed']}** |",
        "",
        f"Not counted: {report['not_counted']['still_open']} still open, "
        f"{report['not_counted']['closed_too_recently']} closed less than {config.SETTLE_S} s before the end.",
        "",
        "## Latency (seconds)",
        "",
        "| | n | min | p50 | p95 | max |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for key, label in (
        ("critical_after_open", "critical sent after the period starts (OK periods)"),
        ("resolved_after_close", "resolved sent after the period ends (OK periods)"),
        ("open_period_length", "open-period length (all closed periods)"),
    ):
        s = lat[key]
        lines.append(f"| {label} | {s['n']} | {_fmt(s['min'])} | {_fmt(s['p50'])} | {_fmt(s['p95'])} | {_fmt(s['max'])} |")
    hooks = report["webhooks"]
    lines += [
        "",
        f"Webhooks: {hooks['received']} received, {hooks['in_sentry_send_log']} of them matched in "
        f"Sentry's send log, {hooks['undelivered']} in Sentry's send log but never received. Signatures: "
        f"{hooks['signature_ok']} ok, {hooks['signature_failed']} failed.",
        "",
        "## Failures (DROP and MISLABEL)",
        "",
    ]
    if not report["failure_periods"]:
        lines += ["None in this run.", ""]
    for n, item in enumerate(report["failure_periods"], 1):
        lines += _period_md(n, item)
    if report["other_periods"]:
        lines += ["## Other periods that were not OK", ""]
        for n, item in enumerate(report["other_periods"], 1):
            lines += _period_md(n, item)
    if report["warnings"]:
        lines += ["## Warnings", ""] + [f"- {w}" for w in report["warnings"]] + [""]
    if report["confirm"]:
        lines += ["## Confirm", ""] + [f"- {line}" for line in report["confirm"]] + [""]
    return "\n".join(lines)


def write(summary, meta):
    report = build(summary, meta)
    (config.OUT / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (config.OUT / "report.md").write_text(to_markdown(report), encoding="utf-8")
    return report
