"""Receiver and public tunnel: start, self-test, stop."""
import io
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import requests

from . import config

CLOUDFLARED_RELEASE = "https://github.com/cloudflare/cloudflared/releases/latest/download/"
TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def _port_open(host, port):
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def _alive(pid):
    if not pid:
        return False
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:  # our own child, already exited
            return False
    except OSError:
        pass  # not our child: fall through to the signal probe
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _command(pid):
    done = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    return done.stdout.strip()


def start_receiver():
    """Start receiver.py in the background. Returns its pid."""
    if _port_open(config.RECEIVER_HOST, config.RECEIVER_PORT):
        sys.exit(
            f"Port {config.RECEIVER_PORT} is already in use. If an earlier run is still up, "
            "stop it with ./run.sh teardown."
        )
    config.OUT.mkdir(parents=True, exist_ok=True)
    log = (config.OUT / "receiver.log").open("ab")
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("receiver.py"))],
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + 30
    while time.time() < deadline and proc.poll() is None:
        if _port_open(config.RECEIVER_HOST, config.RECEIVER_PORT):
            return proc.pid
        time.sleep(0.1)
    if proc.poll() is None:
        proc.kill()
    sys.exit("The receiver did not start; see out/receiver.log")


def ensure_cloudflared():
    """Return a path to cloudflared: from PATH, from .tools/, or freshly downloaded."""
    found = shutil.which("cloudflared")
    if found:
        return found
    target = config.TOOLS / "cloudflared"
    if target.exists():
        return str(target)

    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(machine)
    if system not in ("darwin", "linux") or not arch:
        sys.exit(
            f"No automatic cloudflared download for {system}/{machine}. Install cloudflared "
            "yourself, or set WEBHOOK_PUBLIC_URL to an HTTPS URL that forwards to "
            f"http://{config.RECEIVER_HOST}:{config.RECEIVER_PORT}."
        )
    asset = f"cloudflared-{system}-{arch}" + (".tgz" if system == "darwin" else "")
    print(f"  downloading {asset} ...", flush=True)
    resp = requests.get(CLOUDFLARED_RELEASE + asset, timeout=120)
    resp.raise_for_status()
    config.TOOLS.mkdir(parents=True, exist_ok=True)
    if asset.endswith(".tgz"):
        with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
            member = next(m for m in tar.getmembers() if Path(m.name).name == "cloudflared")
            target.write_bytes(tar.extractfile(member).read())
    else:
        target.write_bytes(resp.content)
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(target)


def start_tunnel():
    """Run a cloudflared quick tunnel to the receiver. Returns (pid, https URL)."""
    binary = ensure_cloudflared()
    waits = [30, 60, 120]  # Cloudflare limits how often quick tunnels can be requested
    while True:
        pid, url, problem = _try_tunnel(binary)
        if url:
            return pid, url
        if problem != "rate limited" or not waits:
            break
        pause = waits.pop(0)
        print(f"  Cloudflare is rate-limiting quick tunnels; trying again in {pause} s", flush=True)
        time.sleep(pause)
    hint = "set WEBHOOK_PUBLIC_URL to your own HTTPS URL, or try again later"
    if problem == "rate limited":
        sys.exit(f"Cloudflare keeps rate-limiting quick tunnels (HTTP 429): {hint}.")
    sys.exit(f"cloudflared {problem}; see out/cloudflared.log ({hint}).")


def _try_tunnel(binary):
    """One attempt. Returns (pid, url, None) or (None, None, what went wrong)."""
    log_path = config.OUT / "cloudflared.log"
    log_path.write_bytes(b"")
    log = log_path.open("ab")
    proc = subprocess.Popen(
        [
            binary,
            "tunnel",
            "--no-autoupdate",
            "--url",
            f"http://{config.RECEIVER_HOST}:{config.RECEIVER_PORT}",
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    url = None
    text = ""
    deadline = time.time() + 60
    while time.time() < deadline:
        text = log_path.read_text(encoding="utf-8", errors="replace")
        if url is None:
            match = TUNNEL_URL_RE.search(text)
            url = match.group(0) if match else None
        # Wait for an edge connection before the first lookup of the new hostname.
        if url and "Registered tunnel connection" in text:
            _wait_for_dns(url.split("//", 1)[1])
            return proc.pid, url, None
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    if proc.poll() is None:
        stop_pid(proc.pid)
    if "status 429" in text:
        return None, None, "rate limited"
    if url:
        return None, None, "printed a URL but never connected"
    return None, None, "did not print a tunnel URL"


def _wait_for_dns(host, wait_s=60):
    """Wait until a new quick-tunnel hostname exists in DNS.

    The name appears a few seconds after the tunnel is up. Asking the system
    resolver too early caches the miss and blocks the self-test for a minute or
    more, so ask a DNS-over-HTTPS resolver instead until the name is there.
    """
    deadline = time.time() + wait_s
    while time.time() < deadline:
        try:
            resp = requests.get(
                "https://cloudflare-dns.com/dns-query",
                params={"name": host, "type": "A"},
                headers={"accept": "application/dns-json"},
                timeout=5,
            )
            if resp.ok and resp.json().get("Answer"):
                time.sleep(2)
                return
        except (requests.RequestException, ValueError):
            pass
        time.sleep(1)


def _post(url, payload):
    """POST with curl (or requests when curl is missing). Returns the HTTP status or 0."""
    if shutil.which("curl"):
        done = subprocess.run(
            ["curl", "-sS", "-o", os.devnull, "-w", "%{http_code}", "-m", "10", "-X", "POST",
             "-H", "Content-Type: application/json", "-d", json.dumps(payload), url],
            capture_output=True,
            text=True,
        )
        return int(done.stdout.strip() or 0) if done.returncode == 0 else 0
    try:
        return requests.post(url, json=payload, timeout=10).status_code
    except requests.RequestException:
        return 0


def self_test(public_url, wait_s=90):
    """POST a marker through the public URL and find it in the receiver log."""
    marker = secrets.token_hex(8)
    deadline = time.time() + wait_s
    status = 0
    while time.time() < deadline:
        status = _post(public_url + "/selftest", {"selftest": marker})
        if status == 204 and _marker_logged(marker):
            return
        time.sleep(3)
    sys.exit(
        f"Self-test failed: POST {public_url}/selftest gave HTTP {status or 'no answer'} and the "
        "receiver did not log it. The public URL must forward to "
        f"http://{config.RECEIVER_HOST}:{config.RECEIVER_PORT}."
    )


def _marker_logged(marker):
    try:
        return f'"selftest":"{marker}"' in config.WEBHOOK_LOG.read_text(encoding="utf-8")
    except OSError:
        return False


def healthy(public_url):
    try:
        return requests.get(public_url + "/health", timeout=10).status_code == 204
    except requests.RequestException:
        return False


def stop_pid(pid, expect=""):
    """Stop a background process started by this tool. `expect` must appear in its
    command line, so a recycled pid from an old state file is never killed."""
    if not _alive(pid):
        return False
    if expect and expect not in _command(pid):
        return False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except OSError:
            try:
                os.kill(pid, sig)
            except OSError:
                return True
        for _ in range(30):
            if not _alive(pid):
                return True
            time.sleep(0.1)
    return not _alive(pid)
