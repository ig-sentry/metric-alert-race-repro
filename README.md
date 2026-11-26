# metric-alert-race-repro

One-command repro for a Sentry bug: a short-lived metric issue never sends its
"critical" notification, or sends it labelled "resolved".

Two modes:

- `./run.sh pytest` shows the cause in Sentry's own test suite. It needs a getsentry/sentry checkout.
- `./run.sh live` shows the effect on sentry.io. It needs a test org and a personal token.

## The bug

A metric monitor crosses its threshold and a metric issue opens. The "critical"
notification for that opening is not sent at once. It is processed in the
background, usually 10 to 60 seconds later.

If the issue auto-resolves before that background step runs, one of two things happens:

- **DROP**: the opening is skipped, so no critical is ever sent. `post_process`
  for metric issues has an `is_unresolved()` guard in front of the workflow
  engine, and the late opening does not get past it.
- **MISLABEL**: the background step had already started, so the opening is
  sent, but labelled "resolved" (status closed). Its `description_text` still
  carries the value that broke the threshold.

Both are one bug: the opening is handled after the resolve, and by then Sentry
looks at what the issue is now, not at what happened.

It only affects open periods that are shorter than the background delay. On
sentry.io that is about 1 to 2% of open periods.

## Expected vs actual

For every open period, an integration that listens for metric alerts should get:

| | Expected | DROP | MISLABEL |
|---|---|---|---|
| When the issue opens | one `critical` | nothing | one `resolved` that carries the breach value |
| When the issue resolves | one `resolved` | one `resolved` | one `resolved` |

So the receiver sees an alert resolve that, as far as it knows, never fired.

## Quick start: live mode

```
git clone https://github.com/ig-sentry/metric-alert-race-repro && cd metric-alert-race-repro
cp .env.example .env        # set SENTRY_ORG and SENTRY_AUTH_TOKEN
./run.sh live               # about 30 minutes with the defaults
cat out/report.md
```

Needs Python 3.11 or newer, `curl`, and a sentry.io org meant for testing.
Token scopes are listed [below](#token-scopes). `./run.sh live --keep` skips
the cleanup at the end; `./run.sh teardown` does it later.

## Quick start: pytest mode

```
git clone https://github.com/ig-sentry/metric-alert-race-repro && cd metric-alert-race-repro
SENTRY_DIR=/path/to/sentry ./run.sh pytest
```

`SENTRY_DIR` is a getsentry/sentry checkout set up with devenv, with
`devservices up` running. The script copies
`pytest/test_repro_late_metric_opening.py` into the checkout, runs it and
removes it again, so `git status` in the checkout stays clean.

**Exit 0 means the bug is there.** The tests assert today's behavior. A failed
assertion means the behavior changed.

What the tests pin down:

- An opening that still carries its regression flag gets past the
  `is_unresolved()` guard even when the issue has already resolved, because an
  earlier step sets the in-memory issue back to unresolved.
- The workflow engine then still dispatches the action for that late opening.
- The payload is built from the issue's current status, so the late opening
  goes out as "resolved" instead of "critical". This is MISLABEL.
- An opening can lose its regression flag: when the occurrence consumer
  processes the same opening message twice, the second copy is not a
  regression, and only one copy is post-processed. If that copy runs, no
  trigger matches and nothing is sent. This is one way to get a DROP.

## What the live run does

1. Starts a webhook receiver on `127.0.0.1:8787` and makes it public. It uses
   `WEBHOOK_PUBLIC_URL` if set. Otherwise it downloads `cloudflared` and opens
   a quick tunnel. Then it tests the URL with `curl`.
2. Creates, through the API, everything it needs under the name
   `repro-race-<runid>-*`: one project, one internal integration that points
   at the receiver, `MONITORS` metric monitors (errors, `count()`, 1-minute
   window, high priority when above 1) and one automation that sends every
   open and every resolve to the integration.
3. Sends a burst of 4 errors per monitor every 150 seconds. Each burst opens
   the monitor's issue; the next quiet minute resolves it. The monitors are
   spread evenly over the 150 seconds.
4. Every 60 seconds it collects open periods, automation fires, Sentry's own
   send log for the integration and the receiver's log, and classifies every
   closed open period.
5. Stops at `TARGET_PERIODS` closed periods or `STOP_AFTER_FAILURES` failures,
   waits 3 minutes for the last periods to close (and up to 2.5 minutes more
   while one is still open), writes the report and deletes everything it
   created.

If the API refuses to create the internal integration, the run prints the
exact steps for the UI and waits for you to paste the integration's slug.

## How to read the results

`out/report.md` starts with one of these lines:

```
BUG REPRODUCED: X failures in N open periods
NOT SEEN in N open periods (expected rate about 1-2%; rerun or raise TARGET_PERIODS)
```

A failure is a DROP or a MISLABEL. Every closed open period gets one class:

| Class | What was seen |
|---|---|
| OK | One `critical` sent before the period ended, plus one `resolved`. |
| DROP | No `critical`. Exactly one `resolved`. The automation fired once, not twice. |
| MISLABEL | No `critical`. Two `resolved`. The first was sent within about 70 s of the start, and one of them carries a value above the threshold in `description_text`. |
| LATE_CRITICAL | The `critical` was sent after the period ended. Not a failure: the receiver still gets `critical`, then `resolved`. It shows how close the race was. |
| OTHER | Anything else. The report says why, for example a webhook that Sentry sent and the receiver never got. |

The report also has:

- **Latency.** How long after the period starts the `critical` goes out, how
  long after the period ends the `resolved` goes out, and how long open
  periods last. The bug needs a period that is shorter than the first number.
- **A timeline for every failure**, in seconds from the start of the open
  period, with the real issue (group) id and open period id.
- **A last line** that says how to confirm a failure in Sentry's backend:
  ask Junior (Sentry's Slack bot) to check that open period in that group.

A webhook is matched to its open period by its id: `data.metric_alert.id` is
`10000000000 + open period id`. Send times come from Sentry's send log when the
webhook is found there, and from the receiver's clock otherwise. "resolved"
webhooks carry `status` 2 (closed); "critical" ones carry 20.

`out/report.json` holds the same data. Everything under `out/` holds real ids
and stays on your machine: the folder is gitignored.

## Example output

From a real run with the defaults (times are seconds from the start of the
open period; ids left out):

```
BUG REPRODUCED: 2 failures in 58 open periods
  OK 56  DROP 2  MISLABEL 0  LATE_CRITICAL 0  OTHER 0
```

| | n | min | p50 | p95 | max |
|---|---:|---:|---:|---:|---:|
| critical sent after the period starts (OK periods) | 56 | 12.5 | 27.9 | 46.7 | 51.7 |
| resolved sent after the period ends (OK periods) | 56 | 2.1 | 4.3 | 6.2 | 7.9 |
| open-period length (all closed periods) | 58 | 23.2 | 57.4 | 70.1 | 109.2 |

One of the two failures, a DROP on an open period that lasted 25.1 s:

| t (s) | what happened |
|---:|---|
| -148.7 | burst of 4 error events sent |
| +0.0 | open period starts (dateStarted): the metric issue opens |
| +25.1 | open period ends (dateEnded): the issue auto-resolves |
| +26.2 | automation fired (1 fire for this period; this is the time of the last one) |
| +29.0 | webhook `resolved` sent: status 2 (closed), description_text 'count() of errors was 0.0 in the last minute' |

No `critical` was sent for that period: not in the receiver's log and not in
Sentry's own send log. Both failures were among the three shortest periods of
the run. The run stopped after 7 minutes because it had its two failures.

The rate varies. The run before this one ended with
`NOT SEEN in 232 open periods`; in two of its periods the `critical` went out
0.6 s and 1.5 s after the period had ended.

## Token scopes

Create a personal token (User settings > Personal Tokens) with these scopes:

| Scope | Used to |
|---|---|
| `org:read` | read the org and its teams, read the integration's send log |
| `org:write` | create the internal integration |
| `org:admin` | delete the internal integration on teardown |
| `project:read` | read the project's client key |
| `project:write` | create the project |
| `project:admin` | delete the project on teardown |
| `alerts:read` | read monitors, open periods and automation fire history |
| `alerts:write` | create and delete the monitors and the automation |
| `event:read` | read the metric issues behind the monitors |

The run prints a warning at the start if the token lacks one of them.

The table follows the scope that each endpoint asks for in Sentry's permission
checks. No endpoint the run calls asks for `event:read` today; it is listed
because the run reads issue ids out of monitor and fire-history responses.
The set was not narrowed down by trial: the test runs used a token that had
all nine scopes and more.

## Settings

All settings come from the environment or from `.env` (see `.env.example`).

| Variable | Default | Meaning |
|---|---|---|
| `SENTRY_ORG` | | Slug of the test org. |
| `SENTRY_AUTH_TOKEN` | | Personal token with the scopes above. |
| `WEBHOOK_PUBLIC_URL` | empty | HTTPS URL that forwards to `http://127.0.0.1:8787`. Empty means: start a cloudflared quick tunnel. |
| `MONITORS` | 20 | Number of metric monitors. |
| `TARGET_PERIODS` | 200 | Stop after this many closed open periods. |
| `STOP_AFTER_FAILURES` | 2 | Stop after this many failures. |

With the defaults the run sends about 30 errors per minute to the test project.

## What it leaves behind

Nothing on sentry.io. The run creates only resources named
`repro-race-<runid>-*` and deletes them at the end: the automation, the
monitors, the integration and the project. It then lists what is left and
says so if anything is. If a run is killed before that, `./run.sh teardown`
cleans up; it also stops the tunnel and the receiver.

Sentry deletes an integration in the background. For a few minutes after
teardown the integration is still listed, with the status
`deletion_in_progress`. Teardown reports that and does not count it as left.

On your machine it leaves `out/` (logs and reports), `live/.venv/` and
`.tools/cloudflared`. All three are gitignored.

## API notes

Found while building this, against sentry.io:

- Monitors are created with `POST /organizations/{org}/projects/{project}/detectors/`.
  `/organizations/{org}/detectors/` allows GET, PUT and DELETE only.
- The internal integration can be created with `POST /sentry-apps/`. Its
  numeric id, which the automation's action needs, is `app.sentryAppId` in
  `GET /organizations/{org}/sentry-app-installations/`.
- The automation's action must be of type `sentry_app`. The `webhook` type
  sends `event_alert`, not `metric_alert`.
- `GET /organizations/{org}/open-periods/?groupId=<id>` returns dateStarted and
  dateEnded as `start` and `end`.
- Sentry's send log is `GET /sentry-apps/{slug}/webhook-requests/`. It keeps
  the latest 100 sends and has no request bodies. A send is tied to a received
  webhook by `requestId`, which equals the webhook's `Request-ID` header.
- Fires are read from `GET /organizations/{org}/workflows/{id}/group-history/`
  with a `start` and `end` around each open period. It returns a count per issue.
- A burst opens its monitor's issue about 100 seconds later.

## Files

```
run.sh                 entry point: ./run.sh pytest | live | teardown
pytest/run.sh          copies the test into SENTRY_DIR, runs it, removes it
pytest/test_repro_late_metric_opening.py
live/main.py           the live run, step by step
live/receiver.py       webhook receiver: logs every request, always answers 204
live/tunnel.py         receiver and cloudflared tunnel: start, self-test, stop
live/resources.py      create and delete the sentry.io resources
live/load.py           the error bursts
live/evidence.py       collects open periods, fires, send log, receiver log
live/classify.py       OK / DROP / MISLABEL / LATE_CRITICAL / OTHER
live/report.py         out/report.md and out/report.json
```
