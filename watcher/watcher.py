#!/usr/bin/env python3
"""logtidy watcher: finalize a log file when every container writing to it is gone.

A log file belongs to one container (<container name>.log) or, with the Docker label
logtidy.file=<group>, to every container carrying that label (<group>.log), e.g. replicas of
one service. The watcher follows Docker container events and moves the file to
archive/<file>_<UTC time>.log when:

  * the last container of the file is removed ("destroy"), e.g. docker compose down
                                                              -> after FLUSH_GRACE_SECONDS
  * the last running container of the file stopped ("die") and none started again
    within DOWN_WINDOW_SECONDS                                -> after the window

While at least one container of a file is running, the file stays open: stopping 3 of 4
replicas changes nothing, and when they start again they keep writing to the same file.

Restart vs. recreate: the same container (same ID) starting again within the window continues
the file. A NEW container starting while none of the file's containers runs and the file is
waiting to be finalized (docker compose up --force-recreate, a new image version) is a new
run: the old file is finalized at once, so two runs never end up in one file.

Safety rules:
  * right before finalizing, Docker is asked again whether a container of that file is
    running; if Docker can't be reached, the file is NOT finalized and the check is retried
    (an API error never counts as "stopped")
  * after (re)connecting to the event stream, the state is rebuilt from the container list,
    so events missed while disconnected can't leave a file open forever

Standard library only. Configuration through environment variables:
  LOG_DIR=/logs  DOWN_WINDOW_SECONDS=10  FLUSH_GRACE_SECONDS=2  DOCKER_SOCK=/var/run/docker.sock
"""
import collections
import datetime
import http.client
import json
import os
import queue
import re
import socket
import threading
import time
import urllib.parse

LOG_DIR = os.environ.get("LOG_DIR", "/logs")
DOWN_WINDOW = float(os.environ.get("DOWN_WINDOW_SECONDS", "10"))
FLUSH_GRACE = float(os.environ.get("FLUSH_GRACE_SECONDS", "2"))
DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
FILE_LABEL = "logtidy.file"


def log(msg):
    print(f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M:%S} watcher | {msg}", flush=True)


def file_for(name, labels=None):
    """The log file a container writes to. Must match the file logic in logtidy.lua."""
    base = (labels or {}).get(FILE_LABEL) or (name or "").lstrip("/")
    base = re.sub(r"[^A-Za-z0-9_.\-]", "_", base)
    return base if base.endswith(".log") else base + ".log"


# ---------------------------------------------------------------------------
# Decision logic, kept free of I/O so it can be unit-tested with a fake clock
# ---------------------------------------------------------------------------
class Finalizer:
    """Tracks which containers write to which file and when a file is due for finalization.

    finalize(file)      called when a file should be moved to the archive
    running_now(file)   asked right before finalizing: True if a container of the file is
                        running, False if none is, None if Docker could not be asked
    """

    def __init__(self, finalize, running_now=lambda f: False, down_window=DOWN_WINDOW, flush_grace=FLUSH_GRACE):
        self.finalize = finalize
        self.running_now = running_now
        self.down_window = down_window
        self.flush_grace = flush_grace
        self.running = collections.defaultdict(set)   # file -> ids of running containers
        self.members = collections.defaultdict(set)   # file -> ids of existing containers
        self.due = {}                                 # file -> time when it should be finalized
        self.file_of = {}                             # container id -> file, as first seen

    def on_event(self, action, cid, file, now):
        # A container keeps the file it was first seen with: Compose renames a container to
        # <id>_<name> before removing it on recreate, and that name must not pick another file.
        if action == "destroy":
            file = self.file_of.pop(cid, file)
        else:
            file = self.file_of.setdefault(cid, file)

        if action == "start":
            if cid not in self.members[file] and not self.running[file] and file in self.due:
                del self.due[file]
                log(f"{file}: a new container replaced the previous run, finalizing the old file now")
                self.finalize(file)
            self.members[file].add(cid)
            self.running[file].add(cid)
            if self.due.pop(file, None) is not None:
                log(f"{file}: a container started again within the window, keeping the file open")
        elif action == "die":
            self.members[file].add(cid)
            self.running[file].discard(cid)
            if self.running[file]:
                log(f"{file}: a container stopped, {len(self.running[file])} still running, file stays open")
            else:
                self.due[file] = now + self.down_window
                log(f"{file}: last running container stopped, finalizing in {self.down_window:g}s unless one starts again")
        elif action == "destroy":
            self.members[file].discard(cid)
            self.running[file].discard(cid)
            if self.running[file]:
                return
            if not self.members[file]:
                self.due[file] = min(self.due.get(file, float("inf")), now + self.flush_grace)
                log(f"{file}: last container removed, finalizing after a {self.flush_grace:g}s flush grace")
            elif file not in self.due:
                self.due[file] = now + self.down_window

    def sync(self, containers, now):
        """Rebuild the state from a full container list: iterable of (id, file, is_running)."""
        old_files = set(self.members)
        self.running = collections.defaultdict(set)
        self.members = collections.defaultdict(set)
        known, self.file_of = self.file_of, {}
        for cid, file, is_running in containers:
            file = known.get(cid, file)
            self.file_of[cid] = file
            self.members[file].add(cid)
            if is_running:
                self.running[file].add(cid)
        for file in list(self.due):
            if self.running[file]:
                del self.due[file]
        for file in set(self.members) | old_files:
            if file in self.due or self.running[file]:
                continue
            # a known file with no running container: stopped -> window, all removed -> grace
            self.due[file] = now + (self.down_window if self.members[file] else self.flush_grace)

    def tick(self, now):
        for file, t in sorted(self.due.items(), key=lambda kv: kv[1]):
            if t > now:
                continue
            running = self.running_now(file)
            if running is None:
                self.due[file] = now + self.down_window
                log(f"{file}: can't ask Docker whether it is still in use, not finalizing; retry in {self.down_window:g}s")
            elif running:
                del self.due[file]
                log(f"{file}: a container is running again, keeping the file open")
            else:
                del self.due[file]
                self.running.pop(file, None)
                if not self.members.get(file):
                    self.members.pop(file, None)
                self.finalize(file)

    def next_deadline(self):
        return min(self.due.values()) if self.due else None


def rename_log(file, log_dir=LOG_DIR, now=None):
    """<base>.log -> archive/<base>_YYYY_MM_DD_HH_MM_SS.log ; returns the new path or None.

    Finalized files go to a subdirectory, so "*.log" in LOG_DIR always means "active files"
    (handy for logrotate and for shipping agents)."""
    src = os.path.join(log_dir, file)
    if not os.path.exists(src):
        return None
    base = file[:-4] if file.endswith(".log") else file
    archive = os.path.join(log_dir, "archive")
    os.makedirs(archive, exist_ok=True)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    dst = os.path.join(archive, f"{base}_{now:%Y_%m_%d_%H_%M_%S}.log")
    n = 1
    while os.path.exists(dst):            # two finalizations in the same second
        dst = os.path.join(archive, f"{base}_{now:%Y_%m_%d_%H_%M_%S}_{n}.log")
        n += 1
    try:
        os.rename(src, dst)
    except FileNotFoundError:             # logrotate (or a person) moved it a moment ago
        return None
    log(f"{file}: finalized -> archive/{os.path.basename(dst)}")
    return dst


# ---------------------------------------------------------------------------
# Docker API over the unix socket
# ---------------------------------------------------------------------------
class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=None):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not None:
            self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def list_containers():
    """[(id, file, is_running)] for all containers; raises on any API problem."""
    conn = UnixHTTPConnection(DOCKER_SOCK, timeout=5)
    try:
        conn.request("GET", "/containers/json?all=1")
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise RuntimeError(f"docker API returned {resp.status}")
    finally:
        conn.close()
    out = []
    for c in json.loads(body):
        name = (c.get("Names") or [""])[0]
        out.append((c["Id"], file_for(name, c.get("Labels")), c.get("State") == "running"))
    return out


def running_now(file):
    """Is any container of this file running? None if Docker can't be asked."""
    try:
        return any(running for _, f, running in list_containers() if f == file)
    except Exception as e:  # noqa: BLE001
        log(f"docker API error: {e}")
        return None


def stream_events(out):
    """Push ("event", action, id, file) items into the queue, and ("sync",) after every
    (re)connect; reconnect forever."""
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
            out.put(("sync",))
            backoff = 1
            while True:
                line = resp.readline()
                if not line:
                    raise ConnectionError("event stream closed")
                ev = json.loads(line)
                actor = ev.get("Actor", {})
                attrs = actor.get("Attributes", {})   # container name and all its labels
                action = ev.get("Action", ev.get("status", ""))
                if actor.get("ID") and attrs.get("name") and action in ("start", "die", "destroy"):
                    out.put(("event", action, actor["ID"], file_for(attrs["name"], attrs)))
        except Exception as e:  # noqa: BLE001 — keep the watcher alive whatever happens
            log(f"event stream error: {e}; reconnecting in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)


def main():
    log(f"watching {DOCKER_SOCK}; log dir {LOG_DIR}; down window {DOWN_WINDOW:g}s; flush grace {FLUSH_GRACE:g}s")
    items = queue.Queue()
    threading.Thread(target=stream_events, args=(items,), daemon=True).start()
    fin = Finalizer(rename_log, running_now)
    while True:
        deadline = fin.next_deadline()
        timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
        try:
            item = items.get(timeout=timeout)
            if item[0] == "sync":
                try:
                    fin.sync(list_containers(), time.monotonic())
                    log("state synced with the container list")
                except Exception as e:  # noqa: BLE001
                    log(f"could not sync with the container list: {e}")
            else:
                _, action, cid, file = item
                fin.on_event(action, cid, file, time.monotonic())
        except queue.Empty:
            pass
        fin.tick(time.monotonic())


if __name__ == "__main__":
    main()
