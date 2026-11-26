"""Paths, constants, settings from the environment, and the run state file."""
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(os.environ.get("REPRO_OUT_DIR") or ROOT / "out")
TOOLS = ROOT / ".tools"
STATE_FILE = OUT / "state.json"
WEBHOOK_LOG = OUT / "webhooks.jsonl"
SENDS_LOG = OUT / "sends.jsonl"
SEND_LOG_COPY = OUT / "sentry_send_log.jsonl"
EVIDENCE_FILE = OUT / "evidence.json"
SECRET_FILE = OUT / ".client_secret"

PREFIX = "repro-race"
RECEIVER_HOST = "127.0.0.1"
RECEIVER_PORT = 8787

BURST = 4  # error events per burst
CYCLE_S = 150  # seconds between two bursts of one monitor
COLLECT_EVERY_S = 60  # evidence collection interval
SEND_LOG_EVERY_S = 20  # Sentry keeps only the latest 100 sends: poll often
FINAL_WAIT_S = 180  # after the last burst, wait for the last periods to close
FINAL_EXTRA_S = 150  # ... and this much longer while some period is still open or just closed
SETTLE_S = 45  # a closed period is classified once it has been closed this long
PERIOD_ID_OFFSET = 10_000_000_000  # webhook metric_alert.id = offset + open period id

# Scopes the personal token needs, and what each one is used for.
REQUIRED_SCOPES = {
    "org:read": "read the org and its teams, read the integration's send log",
    "org:write": "create the internal integration",
    "org:admin": "delete the internal integration on teardown",
    "project:read": "read the project's client key",
    "project:write": "create the project",
    "project:admin": "delete the project on teardown",
    "alerts:read": "read monitors, open periods and automation fire history",
    "alerts:write": "create and delete the monitors and the automation",
    "event:read": "read the metric issues behind the monitors",
}


def load_dotenv():
    """Read ROOT/.env. Variables already set in the environment win."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key.strip(), val)


def _int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        sys.exit(f"{name} must be a whole number, got {raw!r}")
    if value < 1:
        sys.exit(f"{name} must be 1 or more, got {value}")
    return value


@dataclass
class Settings:
    org: str
    token: str
    api_base: str
    public_url: str
    monitors: int
    target_periods: int
    stop_after_failures: int


def load_settings():
    load_dotenv()
    org = os.environ.get("SENTRY_ORG", "").strip()
    token = os.environ.get("SENTRY_AUTH_TOKEN", "").strip()
    missing = [n for n, v in (("SENTRY_ORG", org), ("SENTRY_AUTH_TOKEN", token)) if not v]
    if missing:
        sys.exit(
            "Missing " + " and ".join(missing) + ". Copy .env.example to .env and fill it in "
            "(or export the variables)."
        )
    return Settings(
        org=org,
        token=token,
        api_base=(os.environ.get("SENTRY_API_BASE", "").strip() or "https://sentry.io/api/0").rstrip("/"),
        public_url=os.environ.get("WEBHOOK_PUBLIC_URL", "").strip().rstrip("/"),
        monitors=_int("MONITORS", 20),
        target_periods=_int("TARGET_PERIODS", 200),
        stop_after_failures=_int("STOP_AFTER_FAILURES", 2),
    )


def read_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(state):
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_FILE)


def names(runid):
    """Names of everything this run creates on sentry.io."""
    base = f"{PREFIX}-{runid}-"
    return {
        "base": base,
        "project": base + "api",
        "app": base + "webhook",
        "workflow": base + "automation",
        "monitor": lambda i: f"{base}{i}",
    }
