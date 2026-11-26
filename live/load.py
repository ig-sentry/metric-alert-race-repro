"""Load loop: for each monitor, a burst of 4 error events every 150 s.

The monitors are staggered evenly across the 150 s cycle. Every burst is
logged to out/sends.jsonl so webhook times can be compared with send times.
"""
import json
import threading
import time

import sentry_sdk

from . import config


class ReproError(Exception):
    pass


class Load:
    def __init__(self, client_key, runid, monitors):
        self.runid = runid
        self.monitors = monitors
        self.stop = threading.Event()
        self.bursts = 0
        self._lock = threading.Lock()
        self._threads = []
        sentry_sdk.init(
            client_key,
            default_integrations=False,
            auto_enabling_integrations=False,
            traces_sample_rate=0,
            send_default_pii=False,
        )

    def start(self):
        for i in range(1, self.monitors + 1):
            thread = threading.Thread(target=self._worker, args=(i,), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _worker(self, i):
        # Spread the monitors evenly over one cycle.
        if self.stop.wait((i - 1) * config.CYCLE_S / self.monitors):
            return
        burst_no = 0
        while not self.stop.is_set():
            started = time.time()
            burst_no += 1
            for _ in range(config.BURST):
                with sentry_sdk.new_scope() as scope:
                    scope.set_tag("repro", f"{self.runid}-{i}")
                    scope.set_tag("burst", str(burst_no))
                    try:
                        raise ReproError(f"repro {self.runid}-{i}")
                    except ReproError as exc:
                        sentry_sdk.capture_exception(exc)
            sentry_sdk.flush(timeout=10)
            with self._lock:
                self.bursts += 1
                with config.SENDS_LOG.open("a", encoding="utf-8") as fh:
                    record = {"sent_at": started, "monitor": i, "burst": burst_no, "events": config.BURST}
                    fh.write(json.dumps(record, separators=(",", ":")) + "\n")
            if self.stop.wait(max(0.0, config.CYCLE_S - (time.time() - started))):
                return

    def halt(self):
        self.stop.set()
        for thread in self._threads:
            thread.join(timeout=15)
        sentry_sdk.flush(timeout=10)
