#!/usr/bin/env python3
"""logtidy watcher: finalize a container's log file when the container goes away.

Listens to Docker container events on the Docker socket and, for each container
that has a log file in LOG_DIR, moves  <name>.log  ->  archive/<name>_<UTC time>.log  when:

  * the container is removed ("destroy"), e.g. docker compose down     -> right away
  * the container stopped ("die") and did not start again within
    DOWN_WINDOW_SECONDS                                                -> after the window

The window absorbs restarts: a quick stop/start keeps writing to the same file.
Before renaming, it waits FLUSH_GRACE_SECONDS so the log processor can flush the last lines.

Standard library only. Configuration through environment variables:
  LOG_DIR=/logs  DOWN_WINDOW_SECONDS=10  FLUSH_GRACE_SECONDS=2  DOCKER_SOCK=/var/run/docker.sock
"""
import datetime
import http.client
import json
import os
import queue
import socket
import threading
import time
import urllib.parse

LOG_DIR = os.environ.get("LOG_DIR", "/logs")
DOWN_WINDOW = float(os.environ.get("DOWN_WINDOW_SECONDS", "10"))
FLUSH_GRACE = float(os.environ.get("FLUSH_GRACE_SECONDS", "2"))
DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")


def log(msg):
    print(f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M:%S} watcher | {msg}", flush=True)


# ---------------------------------------------------------------------------
# Decision logic, kept free of I/O so it can be unit-tested with a fake clock
# ---------------------------------------------------------------------------
class Finalizer:
    def __init__(self, finalize, down_window=DOWN_WINDOW, flush_grace=FLUSH_GRACE):
        self.finalize = finalize          # callback(name)
        self.down_window = down_window
        self.flush_grace = flush_grace
        self.due = {}                     # name -> time when it should be finalized

    def on_event(self, action, name, now):
        if action == "start":
            if self.due.pop(name, None) is not None:
                log(f"{name}: started again within the window, keeping the current file")
        elif action == "die":
            self.due[name] = now + self.down_window
            log(f"{name}: stopped, finalizing in {self.down_window:g}s unless it starts again")
        elif action == "destroy":
            self.due[name] = now + self.flush_grace
            log(f"{name}: removed, finalizing after a {self.flush_grace:g}s flush grace")

    def tick(self, now):
        for name, t in sorted(self.due.items(), key=lambda kv: kv[1]):
            if t <= now:
                del self.due[name]
                self.finalize(name)

    def next_deadline(self):
        return min(self.due.values()) if self.due else None


def rename_log(name, log_dir=LOG_DIR, now=None):
    """<name>.log -> archive/<name>_YYYY_MM_DD_HH_MM_SS.log ; returns the new path or None.

    Finalized files go to a subdirectory, so "*.log" in LOG_DIR always means "active files"
    (handy for logrotate and for shipping agents)."""
    src = os.path.join(log_dir, f"{name}.log")
    if not os.path.exists(src):
        return None
    archive = os.path.join(log_dir, "archive")
    os.makedirs(archive, exist_ok=True)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    dst = os.path.join(archive, f"{name}_{now:%Y_%m_%d_%H_%M_%S}.log")
    n = 1
    while os.path.exists(dst):            # two finalizations in the same second
        dst = os.path.join(archive, f"{name}_{now:%Y_%m_%d_%H_%M_%S}_{n}.log")
        n += 1
    os.rename(src, dst)
    log(f"{name}: finalized -> archive/{os.path.basename(dst)}")
    return dst


# ---------------------------------------------------------------------------
# Docker event stream over the unix socket
# ---------------------------------------------------------------------------
class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=None)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self.path)


def stream_events(out):
    """Push (action, name) for container events into the queue; reconnect forever."""
    filters = urllib.parse.quote(json.dumps({"type": ["container"], "event": ["start", "die", "destroy"]}))
    backoff = 1
    while True:
        try:
            conn = UnixHTTPConnection(DOCKER_SOCK)
            conn.request("GET", f"/events?filters={filters}")
            resp = conn.getresponse()
            if resp.status != 200:
                raise RuntimeError(f"docker API returned {resp.status}")
            log("connected to the Docker event stream")
            backoff = 1
            while True:
                line = resp.readline()
                if not line:
                    raise ConnectionError("event stream closed")
                ev = json.loads(line)
                name = ev.get("Actor", {}).get("Attributes", {}).get("name")
                action = ev.get("Action", ev.get("status", ""))
                if name and action in ("start", "die", "destroy"):
                    out.put((action, name))
        except Exception as e:  # noqa: BLE001 — keep the watcher alive whatever happens
            log(f"event stream error: {e}; reconnecting in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)


def main():
    log(f"watching {DOCKER_SOCK}; log dir {LOG_DIR}; down window {DOWN_WINDOW:g}s; flush grace {FLUSH_GRACE:g}s")
    events = queue.Queue()
    threading.Thread(target=stream_events, args=(events,), daemon=True).start()
    fin = Finalizer(rename_log)
    while True:
        deadline = fin.next_deadline()
        timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
        try:
            action, name = events.get(timeout=timeout)
            fin.on_event(action, name, time.monotonic())
        except queue.Empty:
            pass
        fin.tick(time.monotonic())


if __name__ == "__main__":
    main()
