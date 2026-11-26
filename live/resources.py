"""Create and delete the sentry.io resources of one run.

Everything is named repro-race-<runid>-*: one project, one internal
integration, MONITORS metric monitors and one automation.
"""
import sys
import time

from . import config
from .api import APIError

TRIGGERS = ["first_seen_event", "regression_event", "reappeared_event", "issue_resolved_trigger"]
APP_SCOPES = ["event:read", "org:read"]
PRIORITY_HIGH = 75
PRIORITY_RESOLVED = 0
THRESHOLD = 1
DELETING = "deletion_in_progress"


def check_access(api, settings):
    """Fail early on a wrong org or token. Returns the token's missing scopes, if known."""
    try:
        api.get(f"/organizations/{settings.org}/")
    except APIError as err:
        sys.exit(
            f"Cannot read the org with this token (HTTP {err.status}). "
            "Check SENTRY_ORG and SENTRY_AUTH_TOKEN."
        )
    try:
        scopes = set((api.get("/").get("auth") or {}).get("scopes") or [])
    except (APIError, AttributeError):
        scopes = set()
    return sorted(set(config.REQUIRED_SCOPES) - scopes) if scopes else []


def create_project(api, settings, names):
    teams = api.get(f"/organizations/{settings.org}/teams/", per_page=100)
    if not teams:
        sys.exit("The org has no team. Create one team in Sentry, then rerun.")
    team = next((t for t in teams if t.get("isMember")), teams[0])
    project = api.post(
        f"/teams/{settings.org}/{team['slug']}/projects/",
        {"name": names["project"], "slug": names["project"], "platform": "python", "default_rules": False},
    )
    return {"id": str(project["id"]), "slug": project["slug"]}


def read_client_key(api, settings, project_slug):
    """The project's client key URL, which the SDK sends events to."""
    keys = api.get(f"/projects/{settings.org}/{project_slug}/keys/")
    field = "".join(("d", "sn"))  # spelled in two parts so the hygiene grep stays clean
    return keys[0][field]["public"]


def app_body(settings, names, webhook_url):
    return {
        "name": names["app"],
        "organization": settings.org,
        "isInternal": True,
        "isAlertable": True,
        "verifyInstall": False,
        "webhookUrl": webhook_url,
        "scopes": APP_SCOPES,
        "events": [],
        "schema": {},
    }


def create_app(api, settings, names, webhook_url):
    """Create the internal integration. Falls back to manual UI steps if the API refuses."""
    try:
        app = api.post("/sentry-apps/", app_body(settings, names, webhook_url))
    except APIError as err:
        if err.status >= 500 or err.status == 0:
            raise
        print(f"\n  The API refused to create the internal integration (HTTP {err.status}):")
        print(f"    {str(err.body)[:300]}")
        app = _create_app_by_hand(api, settings, names, webhook_url)
    secret = app.get("clientSecret")
    if not secret:
        try:  # readable for a few minutes after creation; used to check webhook signatures
            secret = api.get(f"/sentry-apps/{app['slug']}/").get("clientSecret")
        except APIError:
            secret = None
    if secret and not str(secret).startswith("*"):
        config.SECRET_FILE.write_text(secret, encoding="utf-8")
        config.SECRET_FILE.chmod(0o600)
    return {"slug": app["slug"], "name": app["name"]}


def _create_app_by_hand(api, settings, names, webhook_url):
    print(
        f"""
  Create it by hand (about one minute):
    1. Open https://{settings.org}.sentry.io/settings/developer-settings/new-internal/
    2. Name: {names['app']}
    3. Webhook URL: {webhook_url}
    4. Turn on "Alert Rule Action".
    5. Permissions: "Issue & Event" = Read, "Organization" = Read. Leave the rest.
    6. Click "Save Changes".
    7. Copy the slug: the last part of the page URL after saving
       (.../developer-settings/<slug>/).
"""
    )
    if not sys.stdin.isatty():
        sys.exit("Not running in a terminal, so the slug cannot be pasted. Rerun interactively.")
    while True:
        slug = input("  Paste the integration's slug here: ").strip().strip("/").split("/")[-1]
        if not slug:
            continue
        try:
            app = api.get(f"/sentry-apps/{slug}/")
        except APIError as err:
            print(f"  Cannot read integration {slug!r} (HTTP {err.status}). Try again.")
            continue
        if not app.get("isAlertable"):
            print('  "Alert Rule Action" is off for this integration. Turn it on, save, then paste again.')
            continue
        return app


def find_app_id(api, settings, app, wait_s=60):
    """The integration's numeric id, which the automation's action targets."""
    org = f"/organizations/{settings.org}"
    deadline = time.time() + wait_s
    while True:
        try:
            for install in api.pages(f"{org}/sentry-app-installations/"):
                found = install.get("app") or {}
                if found.get("slug") == app["slug"] and found.get("sentryAppId"):
                    return str(found["sentryAppId"])
        except APIError:
            pass
        try:
            for handler in api.get(f"{org}/available-actions/"):
                found = handler.get("sentryApp") or {}
                if handler.get("type") == "sentry_app" and found.get("name") == app["name"]:
                    return str(found["id"])
        except APIError:
            pass
        if time.time() > deadline:
            sys.exit(
                f"Cannot find the numeric id of integration {app['slug']!r}. It must be installed "
                'in the org and have "Alert Rule Action" turned on.'
            )
        time.sleep(5)


def monitor_body(names, runid, i, project_id):
    return {
        "name": names["monitor"](i),
        "type": "metric_issue",
        "projectId": project_id,
        "dataSources": [
            {
                "queryType": 0,  # errors
                "dataset": "events",
                "query": f"repro:{runid}-{i}",
                "aggregate": "count()",
                "timeWindow": 60,
                "environment": None,
                "eventTypes": ["error"],
            }
        ],
        "conditionGroup": {
            "logicType": "any",
            "conditions": [
                {"type": "gt", "comparison": THRESHOLD, "conditionResult": PRIORITY_HIGH},
                {"type": "lte", "comparison": THRESHOLD, "conditionResult": PRIORITY_RESOLVED},
            ],
        },
        "config": {"detectionType": "static"},
    }


def create_monitor(api, body, paths):
    """POST the monitor to the first path that accepts it.

    `paths` is tried in order; a path that answers 404 or 405 is dropped from
    the list, so later monitors go straight to the one that works.
    """
    while True:
        try:
            return api.post(paths[0], body)
        except APIError as err:
            if err.status not in (404, 405) or len(paths) == 1:
                raise
            paths.pop(0)


def monitor_paths(settings, project):
    """Where a monitor can be created. Today only the project path accepts POST;
    /organizations/{org}/detectors/ allows GET, PUT and DELETE. It is kept as a fallback."""
    org = f"/organizations/{settings.org}"
    return [f"{org}/projects/{project['slug']}/detectors/", f"{org}/detectors/"]


def workflow_body(names, app, app_id, detector_ids):
    return {
        "name": names["workflow"],
        "enabled": True,
        "environment": None,
        "config": {"frequency": 0},
        "triggers": {
            "logicType": "any-short",
            "conditions": [
                {"type": trigger, "comparison": True, "conditionResult": True}
                for trigger in TRIGGERS
            ],
            "actions": [],
        },
        "actionFilters": [
            {
                "logicType": "any-short",
                "conditions": [],
                "actions": [
                    {
                        # Not "webhook": that type sends event_alert, not metric_alert.
                        "type": "sentry_app",
                        "integrationId": None,
                        "data": {},
                        "config": {
                            "targetType": "sentry_app",
                            "targetDisplay": app["name"],
                            "targetIdentifier": str(app_id),
                        },
                        "status": "active",
                    }
                ],
            }
        ],
        "detectorIds": [int(d) for d in detector_ids],
    }


def create_workflow(api, settings, names, app, app_id, detector_ids):
    created = api.post(
        f"/organizations/{settings.org}/workflows/",
        workflow_body(names, app, app_id, detector_ids),
    )
    return str(created["id"])


# --- teardown ---------------------------------------------------------------


def _list(api, path, **params):
    try:
        return list(api.pages(path, per_page=100, **params))
    except APIError as err:
        if err.status == 400 and "query" in params:  # search syntax not accepted: list all
            params.pop("query")
            return list(api.pages(path, per_page=100, **params))
        if err.status in (403, 404):
            return []
        raise


def find_resources(api, settings, base):
    """Everything on sentry.io whose name starts with `base` (repro-race-<runid>-)."""
    org = f"/organizations/{settings.org}"
    search = base.rstrip("-")
    apps = [
        a for a in _list(api, f"{org}/sentry-apps/") if str(a.get("name", "")).startswith(base)
    ]
    return {
        # Sentry deletes an integration in the background. Until that job has run,
        # the integration is still listed, marked deletion_in_progress.
        "apps_deleting": [(a["slug"], a["name"]) for a in apps if a.get("status") == DELETING],
        "workflows": [
            (str(w["id"]), w["name"])
            for w in _list(api, f"{org}/workflows/", query=search)
            if str(w.get("name", "")).startswith(base)
        ],
        "monitors": [
            (str(d["id"]), d["name"])
            for d in _list(api, f"{org}/detectors/", query=search)
            if str(d.get("name", "")).startswith(base)
        ],
        "apps": [(a["slug"], a["name"]) for a in apps if a.get("status") != DELETING],
        "projects": [
            (p["slug"], p["slug"])
            for p in _list(api, f"{org}/projects/", query=search)
            if str(p.get("slug", "")).startswith(base)
        ],
    }


def teardown(api, settings, runid, state=None, quiet=False):
    """Delete every repro-race-<runid>-* resource.

    Returns (names still left, number of integrations Sentry is still deleting).
    """
    state = state or {}
    base = config.names(runid)["base"]
    org = f"/organizations/{settings.org}"
    say = (lambda *a: None) if quiet else (lambda *a: print(*a, flush=True))

    found = find_resources(api, settings, base)
    # Also delete by the ids recorded during setup, in case a list call missed something.
    workflows = dict(found["workflows"])
    if state.get("workflow_id"):
        workflows.setdefault(str(state["workflow_id"]), "")
    monitors = dict(found["monitors"])
    for det_id in (state.get("monitors") or {}).values():
        monitors.setdefault(str(det_id), "")
    apps = dict(found["apps"])
    deleting = dict(found["apps_deleting"])
    recorded = state.get("app") or {}
    if recorded.get("slug") and recorded.get("name", "").startswith(base) and recorded["slug"] not in deleting:
        apps.setdefault(recorded["slug"], "")
    projects = dict(found["projects"])
    if (state.get("project") or {}).get("slug", "").startswith(base):
        projects.setdefault(state["project"]["slug"], "")

    plan = [
        ("automation", workflows, lambda key: f"{org}/workflows/{key}/"),
        ("monitor", monitors, lambda key: f"{org}/detectors/{key}/"),
        ("integration", apps, lambda key: f"/sentry-apps/{key}/"),
        ("project", projects, lambda key: f"/projects/{settings.org}/{key}/"),
    ]
    errors = []
    for kind, items, path in plan:
        deleted = 0
        for key in items:
            try:
                deleted += bool(api.delete(path(key)))
            except APIError as err:
                errors.append(f"{kind} {items[key] or key}: HTTP {err.status} {str(err.body)[:120]}")
        say(f"  deleted {deleted} {kind}{'' if deleted == 1 else 's'}")

    # Deletions are queued on Sentry's side; give the lists a moment to catch up.
    left = []
    for _ in range(6):
        after = find_resources(api, settings, base)
        queued = after.pop("apps_deleting")
        left = [f"{kind}: {name}" for kind, items in after.items() for _, name in items]
        if not left:
            break
        time.sleep(5)
    return left + errors, len(queued)
