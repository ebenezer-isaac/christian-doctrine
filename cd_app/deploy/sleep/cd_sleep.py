#!/usr/bin/env python3
"""Puts the Christian Doctrine backend to sleep when nobody uses it.

nginx asks this helper before every /api/ request (auth_request, over wake.sock).
Asleep means: every container below is frozen (docker pause) and its memory is
pushed to swap by lowering its cap. A request lifts the caps and unfreezes them,
then nginx lets the request through. The web container never sleeps.

The awake caps belong to the compose files. They are copied to limits.json before
they are lowered, so a crash or a reboot while asleep can still restore them.
"""
import json
import logging
import os
import signal
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOCK, LIMITS = HERE / "wake.sock", HERE / "limits.json"
IDLE_SECONDS = float(os.environ.get("CD_IDLE_MINUTES", "30")) * 60
PARKED = "32m"
API = "christian-doctrine-api"
CONTAINERS = ["lexical-neo4j", "cultural-neo4j", "lexical-qdrant", "cultural-qdrant",
              "christian-doctrine-mongodb", "cd-mcp", API]

log = logging.getLogger("cd-sleep")
lock = threading.Lock()
last_request = time.monotonic()
asleep = False


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=120).stdout


def set_caps(caps: dict[str, str]) -> None:
    jobs = [subprocess.Popen(["docker", "update", "--memory", cap, name], stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, text=True) for name, cap in caps.items()]
    errors = [err.strip() for job in jobs if (err := job.communicate(timeout=120)[1]) and job.returncode]
    if errors:
        raise RuntimeError("; ".join(errors))


def ram_mb() -> int:
    ids = docker("inspect", "-f", "{{.Id}}", *CONTAINERS).split()
    return sum(int(Path(f"/sys/fs/cgroup/system.slice/docker-{i}.scope/memory.current").read_text()) for i in ids) >> 20


def wake() -> None:
    """Caller holds the lock. Safe to call in any state."""
    global asleep
    start = time.monotonic()
    if LIMITS.exists():
        set_caps(json.loads(LIMITS.read_text()))
    paused = docker("ps", "--filter", "status=paused", "--format", "{{.Names}}").split()
    if names := [c for c in CONTAINERS if c in paused]:
        docker("unpause", *names)
    LIMITS.unlink(missing_ok=True)
    asleep = False
    log.info("awake: unfroze %d containers in %d ms", len(names), (time.monotonic() - start) * 1000)


def sleep() -> None:
    """Caller holds the lock."""
    global asleep
    start, before = time.monotonic(), ram_mb()
    caps = dict(line.split() for line in
                docker("inspect", "-f", "{{slice .Name 1}} {{.HostConfig.Memory}}", *CONTAINERS).splitlines())
    if uncapped := [name for name, cap in caps.items() if cap == "0"]:
        raise RuntimeError(f"no memory cap set in compose for {uncapped}")
    asleep = True
    LIMITS.write_text(json.dumps(caps))
    docker("pause", *CONTAINERS)
    set_caps(dict.fromkeys(CONTAINERS, PARKED))
    log.info("asleep: %d MB to %d MB in %d ms", before, ram_mb(), (time.monotonic() - start) * 1000)


def answering() -> bool:
    """A question in progress runs a claude process inside the api container."""
    return "claude" in docker("top", API, "-eo", "pid,args")


class Wake(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        global last_request
        status = 204
        with lock:
            last_request = time.monotonic()
            if asleep:
                try:
                    wake()
                except Exception:
                    log.exception("wake failed")
                    status = 503
        self.send_response(status)
        self.end_headers()

    def address_string(self) -> str:
        return "nginx"

    def log_message(self, *_: object) -> None:
        pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main() -> None:
    global last_request
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with lock:
        wake()
    SOCK.unlink(missing_ok=True)
    server = Server(str(SOCK), Wake)
    SOCK.chmod(0o666)  # nginx workers run as their own user
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while True:
            time.sleep(min(30, IDLE_SECONDS / 4))
            with lock:
                if asleep or time.monotonic() - last_request < IDLE_SECONDS:
                    continue
                try:
                    if answering():
                        last_request = time.monotonic()
                    else:
                        sleep()
                except Exception:
                    log.exception("sleep failed, waking")
                    last_request = time.monotonic()
                    wake()
    finally:
        with lock:
            wake()


if __name__ == "__main__":
    main()
