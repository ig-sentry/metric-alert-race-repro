"""Entry point: python -m live live [--keep] | python -m live teardown [--runid ID]."""
import argparse
import secrets
import shutil
import string
import sys
import time

from . import config, report, resources, tunnel
from .api import APIError, SentryAPI
from .evidence import Evidence
from .load import Load

NO_PERIOD_LIMIT_S = 600  # give up if no monitor has opened by then
GENERATED = ("webhooks.jsonl", "sends.jsonl", "sentry_send_log.jsonl", "evidence.json",
             "report.md", "report.json", "receiver.log", "cloudflared.log", ".client_secret")


def say(text=""):
    print(text, flush=True)


def new_runid():
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(6))


def archive_previous_output(prior):
    """Move the files of an earlier run to out/previous/<runid>/ so logs never mix."""
    present = [config.OUT / name for name in GENERATED if (config.OUT / name).exists()]
    if not present:
        return
    target = config.OUT / "previous" / str(prior.get("runid") or int(time.time()))
    target.mkdir(parents=True, exist_ok=True)
    for path in present:
        shutil.move(str(path), str(target / path.name))


def progress(summary, load, started):
    counts = summary["counts"]
    elapsed = int(time.time() - started)
    say(
        f"  {elapsed // 60:3d}:{elapsed % 60:02d}  bursts sent {load.bursts:4d} | "
        f"periods closed {summary['closed']:4d} | OK {counts['OK']:4d} | DROP {counts['DROP']} | "
        f"MISLABEL {counts['MISLABEL']} | late {counts['LATE_CRITICAL']} | other {counts['OTHER']} | "
        f"open or settling {summary['open'] + summary['settling']}"
    )


def setup(api, settings, state, public_url):
    """Create the project, the integration, the monitors and the automation."""
    names = config.names(state["runid"])

    state["project"] = resources.create_project(api, settings, names)
    config.write_state(state)
    client_key = resources.read_client_key(api, settings, state["project"]["slug"])
    say(f"  project {state['project']['slug']}")

    state["app"] = resources.create_app(api, settings, names, public_url)
    config.write_state(state)
    app_id = resources.find_app_id(api, settings, state["app"])
    say(f"  internal integration {state['app']['slug']}")

    paths = resources.monitor_paths(settings, state["project"])
    state["monitors"] = {}
    for i in range(1, settings.monitors + 1):
        body = resources.monitor_body(names, state["runid"], i, state["project"]["id"])
        created = resources.create_monitor(api, body, paths)
        state["monitors"][str(i)] = str(created["id"])
        config.write_state(state)
    say(f"  {settings.monitors} metric monitors ({names['monitor'](1)} .. {names['monitor'](settings.monitors)})")

    state["workflow_id"] = resources.create_workflow(
        api, settings, names, state["app"], app_id, state["monitors"].values()
    )
    config.write_state(state)
    say(f"  automation {names['workflow']}")
    return client_key


def run_load(api, settings, state, client_key, public_url):
    """Send bursts and collect evidence until a stop condition is met."""
    say(
        f"\n[3/5] Load: {settings.monitors} monitors, a burst of {config.BURST} errors each every "
        f"{config.CYCLE_S} s. Stops at {settings.target_periods} closed periods or "
        f"{settings.stop_after_failures} failure(s). Ctrl-C stops early and still reports."
    )
    state["started_at"] = time.time()
    config.write_state(state)
    evidence = Evidence(api, settings, state)
    load = Load(client_key, state["runid"], settings.monitors)
    load.start()

    started = state["started_at"]
    next_collect = started + config.COLLECT_EVERY_S
    next_send_log = started + config.SEND_LOG_EVERY_S
    unhealthy = 0
    reason = None
    try:
        while reason is None:
            time.sleep(1)
            now = time.time()
            if now >= next_send_log:
                evidence.poll_send_log()
                next_send_log = now + config.SEND_LOG_EVERY_S
            if now < next_collect:
                continue
            next_collect = now + config.COLLECT_EVERY_S
            summary = evidence.collect()
            progress(summary, load, started)
            unhealthy = 0 if tunnel.healthy(public_url) else unhealthy + 1
            if summary["failures"] >= settings.stop_after_failures:
                reason = f"STOP_AFTER_FAILURES={settings.stop_after_failures} reached"
            elif summary["closed"] >= settings.target_periods:
                reason = f"TARGET_PERIODS={settings.target_periods} reached"
            elif unhealthy >= 3:
                reason = "the public webhook URL stopped answering (results after that point are not reliable)"
            elif not evidence.periods and now - started > NO_PERIOD_LIMIT_S:
                reason = f"no monitor opened within {NO_PERIOD_LIMIT_S // 60} minutes (check the monitors in Sentry)"
    except KeyboardInterrupt:
        reason = "interrupted with Ctrl-C"
        say("\n  interrupted: stopping the load and reporting what was collected")

    load.halt()
    load_seconds = time.time() - started
    if reason != "interrupted with Ctrl-C":
        say(f"\n[4/5] {reason}. Events stopped; waiting {config.FINAL_WAIT_S} s for the last periods to close.")
        try:
            deadline = time.time() + config.FINAL_WAIT_S
            while time.time() < deadline:
                time.sleep(min(config.SEND_LOG_EVERY_S, max(0.0, deadline - time.time())))
                evidence.poll_send_log()
            # A burst opens its period up to two minutes later, so a few periods can
            # still be open, or too fresh to classify. Give those a little longer.
            deadline = time.time() + config.FINAL_EXTRA_S
            while time.time() < deadline:
                summary = evidence.collect()
                pending = summary["open"] + summary["settling"]
                if not pending:
                    break
                say(f"  {pending} period(s) still open or just closed; waiting a little longer")
                time.sleep(config.SEND_LOG_EVERY_S)
        except KeyboardInterrupt:
            say("  interrupted: skipping the rest of the wait")
    summary = evidence.collect(refresh_failures=True)
    progress(summary, load, started)
    meta = {
        "runid": state["runid"],
        "monitors": settings.monitors,
        "target_periods": settings.target_periods,
        "stop_after_failures": settings.stop_after_failures,
        "stop_reason": reason,
        "bursts_sent": load.bursts,
        "load_seconds": round(load_seconds),
    }
    return report.write(summary, meta)


def stop_background(state):
    pids = state.get("pids") or {}
    tunnel.stop_pid(pids.get("tunnel"), expect="cloudflared")
    tunnel.stop_pid(pids.get("receiver"), expect="receiver.py")
    state["pids"] = {}


def do_teardown(api, settings, state, runid, own=True):
    """Delete the run's resources. `own` is False when the run is not the one in out/state.json."""
    say(f"\n[5/5] Teardown of {config.PREFIX}-{runid}-*")
    left, queued = resources.teardown(api, settings, runid, state if own else None)
    if own:
        stop_background(state)
        say("  tunnel and receiver stopped")
        state["torn_down"] = not left
        config.write_state(state)
    if left:
        say("  STILL LEFT on sentry.io (delete by hand, or rerun ./run.sh teardown):")
        for item in left:
            say(f"    {item}")
    elif queued:
        say(
            f"  nothing named {config.PREFIX}-{runid}-* is left on sentry.io, except {queued} "
            "integration(s) marked deletion_in_progress: Sentry removes those in the background"
        )
    else:
        say(f"  nothing named {config.PREFIX}-{runid}-* is left on sentry.io")
    return not left


def cmd_live(args):
    settings = config.load_settings()
    prior = config.read_state()
    if prior.get("runid") and not prior.get("torn_down"):
        sys.exit(
            f"Run {prior['runid']} was not torn down yet. Run ./run.sh teardown first "
            "(it deletes that run's resources on sentry.io and stops its tunnel)."
        )
    api = SentryAPI(settings.api_base, settings.token)
    missing = resources.check_access(api, settings)
    if missing:
        say("Warning: the token lacks these scopes; a later step may fail:")
        for scope in missing:
            say(f"  {scope}: needed to {config.REQUIRED_SCOPES[scope]}")

    config.OUT.mkdir(parents=True, exist_ok=True)
    archive_previous_output(prior)
    state = {"runid": new_runid(), "org": settings.org, "pids": {}, "torn_down": False}
    config.write_state(state)
    say(f"Run id {state['runid']}: everything created on sentry.io is named {config.PREFIX}-{state['runid']}-*")

    result = None
    try:
        say(f"\n[1/5] Receiver on {config.RECEIVER_HOST}:{config.RECEIVER_PORT} and public URL")
        state["pids"]["receiver"] = tunnel.start_receiver()
        config.write_state(state)
        public_url = settings.public_url
        if public_url:
            say("  using WEBHOOK_PUBLIC_URL")
        else:
            state["pids"]["tunnel"], public_url = tunnel.start_tunnel()
            config.write_state(state)
            say("  cloudflared quick tunnel is up")
        tunnel.self_test(public_url)
        say("  self-test passed: a POST to the public URL reached the receiver (HTTP 204)")

        say("\n[2/5] Setup on sentry.io")
        client_key = setup(api, settings, state, public_url)
        result = run_load(api, settings, state, client_key, public_url)
    except APIError as err:
        say(f"\nSentry API error: {err}")
        if err.status in (401, 403):
            say("The token may lack a scope. The README lists the scopes it needs.")
    except SystemExit as stop:
        say(f"\nStopped: {stop}")
    except KeyboardInterrupt:
        say("\nInterrupted during setup.")
    finally:
        if args.keep:
            say(
                f"\n[5/5] --keep: the {config.PREFIX}-{state['runid']}-* resources, the tunnel and the "
                "receiver are left running. Run ./run.sh teardown when you are done."
            )
        else:
            try:
                do_teardown(api, settings, state, state["runid"])
            except APIError as err:
                say(f"  teardown failed: {err}\n  Rerun ./run.sh teardown.")

    if result is None:
        sys.exit(1)
    say("\n" + "=" * 72)
    say(result["verdict"])
    counts = result["counts"]
    say("  " + "  ".join(f"{name} {counts[name]}" for name in counts))
    say("  report: out/report.md and out/report.json (they hold real ids: keep them local)")
    for line in result["confirm"]:
        say(line)


def cmd_teardown(args):
    settings = config.load_settings()
    state = config.read_state()
    api = SentryAPI(settings.api_base, settings.token)
    runid = args.runid or state.get("runid")
    if not runid:
        found = resources.find_resources(api, settings, config.PREFIX + "-")
        found.pop("apps_deleting")
        names = sorted(name for items in found.values() for _, name in items)
        if not names:
            stop_background(state)
            say(f"No run recorded in out/state.json and nothing named {config.PREFIX}-* in the org.")
            return
        say(f"No run recorded in out/state.json, but the org has {config.PREFIX}-* resources:")
        for name in names:
            say(f"  {name}")
        sys.exit("Pass the run id to delete them: ./run.sh teardown --runid <runid>")
    own = not args.runid or args.runid == state.get("runid")
    if own and state.get("org") and state["org"] != settings.org:
        sys.exit("SENTRY_ORG differs from the org this run was created in. Fix .env, then rerun.")
    if not do_teardown(api, settings, state, runid, own=own):
        sys.exit(1)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="./run.sh")
    sub = parser.add_subparsers(dest="command", required=True)
    live = sub.add_parser("live", help="run the live repro against sentry.io")
    live.add_argument("--keep", action="store_true", help="skip teardown at the end")
    live.set_defaults(func=cmd_live)
    down = sub.add_parser("teardown", help="delete the run's resources, stop tunnel and receiver")
    down.add_argument("--runid", help="run id to delete (default: the one in out/state.json)")
    down.set_defaults(func=cmd_teardown)
    args = parser.parse_args(argv)
    args.func(args)
