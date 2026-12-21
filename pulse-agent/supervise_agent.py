r"""Pulse agent supervisor — auto-restarts agent.py if it crashes or is killed.

Run THIS instead of agent.py for unattended operation:

    python supervise_agent.py

Why: a bare `python agent.py` dies permanently on any unhandled crash until
someone notices. This supervisor restarts it with capped exponential backoff
(1s -> 10s; backoff resets after the agent ran >60s).

Logs go to supervisor.log — agent.log stays the agent's own audit trail.

STOPPING (important):
  - Graceful: send SIGTERM/SIGBREAK to the supervisor (it terminates the child).
  - Hard:     taskkill /F /T /PID <supervisor_pid>   (/T kills the whole tree,
              so no orphaned agent is left holding port 8770).
  Do NOT taskkill /F the supervisor alone — that orphans the agent child.

STARTING so it survives session cleanup, gateway restarts and reboots: a
hidden autostart entry lives in the user's Startup folder
(%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\PulseAgent.vbs ->
pythonw.exe supervise_agent.py), the same house pattern as the other
daemons on this PC. FIX_FIREWALL.bat additionally registers a logon task
(needs one run as admin); duplicate instances are safe — a supervisor
that finds the agent port already serving stands by (re-checked before
every spawn) and takes over if it ever goes quiet.
"""
import os
import signal
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SUP_LOG = os.path.join(HERE, "supervisor.log")
AGENT = os.path.join(HERE, "agent.py")
PYTHON = sys.executable

MIN_BACKOFF = 1.0
MAX_BACKOFF = 10.0
LONG_RUN_RESET = 60.0  # seconds the agent must run before backoff resets
STANDBY_POLL = 5.0     # seconds between port probes while standing by
LOG_MAX_BYTES = 2 * 1024 * 1024  # rotate supervisor.log once it reaches this size

# A system-wide proxy must never see (or break) the loopback probe.
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _agent_port():
    """Port the agent serves on (from config.json; default 8770). Token ignored."""
    try:
        import json
        with open(os.path.join(HERE, "config.json"), encoding="utf-8-sig") as f:
            return int(json.load(f).get("port", 8770))
    except Exception:
        return 8770


def port_serving(port):
    """True if something healthy answers /health on the agent port."""
    try:
        with _NO_PROXY_OPENER.open("http://127.0.0.1:%d/health" % port, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False

child = None
_stop = False


def _rotate_log_if_needed():
    """Size-based rotation: supervisor.log -> supervisor.log.1 (one backup)."""
    try:
        if os.path.exists(SUP_LOG) and os.path.getsize(SUP_LOG) >= LOG_MAX_BYTES:
            os.replace(SUP_LOG, SUP_LOG + ".1")
    except OSError:
        pass


def log(msg):
    line = "%s SUPERVISOR %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        _rotate_log_if_needed()
        with open(SUP_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def handle_stop(signum, frame):
    global _stop
    _stop = True
    if child is not None and child.poll() is None:
        try:
            child.terminate()
        except OSError:
            pass


def sleep_interruptible(seconds):
    """Sleep in small slices so a stop signal is noticed quickly."""
    deadline = time.time() + seconds
    while not _stop and time.time() < deadline:
        time.sleep(0.25)


def stand_by(port):
    """Wait while something else serves the port; return once it goes quiet."""
    log("port %d already serving — standing by (will take over if it goes quiet)" % port)
    while not _stop and port_serving(port):
        sleep_interruptible(STANDBY_POLL)
    if not _stop:
        log("port went quiet — taking over")


def main():
    # `child` MUST be the module-global (see handle_stop + final cleanup below).
    # Without this, `child = subprocess.Popen(...)` below is a LOCAL, so the
    # stop handler reads the still-None global (graceful stop can't terminate
    # the agent) and the final cleanup raises UnboundLocalError when no child
    # was ever spawned. Verified by sup_stop_test.py (Test A + Test B).
    global child
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)
    if hasattr(signal, "SIGBREAK"):  # Windows console break
        try:
            signal.signal(signal.SIGBREAK, handle_stop)
        except (OSError, ValueError):
            pass

    log("supervisor starting (watching %s)" % AGENT)
    port = _agent_port()
    # Single-instance guard: if an agent already serves the port (a second
    # supervisor was launched, or run_agent.bat was used), stand by instead of
    # spawning a duplicate that would just fail to bind. Take over the moment
    # the port goes quiet — so launching extra instances is always safe.
    if port_serving(port):
        stand_by(port)
    backoff = MIN_BACKOFF
    while not _stop:
        # Re-check before EVERY spawn: if the port is serving again (e.g. two
        # supervisors raced at logon and the other one won the bind), stand by
        # instead of crash-looping a duplicate agent that can never bind.
        if port_serving(port):
            stand_by(port)
        if _stop:  # signal may land during the port check/stand-by: never spawn after it
            break
        started = time.time()
        child = subprocess.Popen([PYTHON, AGENT], cwd=HERE)
        log("agent.py started as pid %d" % child.pid)
        rc = child.wait()
        if _stop:
            break
        uptime = time.time() - started
        log("agent.py exited rc=%s after %.1fs" % (rc, uptime))
        if uptime > LONG_RUN_RESET:
            backoff = MIN_BACKOFF
        sleep_interruptible(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF)

    # Final cleanup: make sure no orphan is left holding the port.
    if child is not None and child.poll() is None:
        try:
            child.terminate()
            child.wait(timeout=5)
        except Exception:
            try:
                child.kill()
            except OSError:
                pass
    log("supervisor stopping")


if __name__ == "__main__":
    main()