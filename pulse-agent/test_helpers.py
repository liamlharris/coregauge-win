"""Shared HTTP, instance-launcher, and dummy-process helpers for test batteries."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def req(port, path, *, token=None, body=None, method=None, timeout=5,
        raw_body=None, headers=None, content_type="application/json",
        host="127.0.0.1", empty_json=False, catch_errors=False):
    """Send an HTTP request and return (status, parsed_json_or_raw)."""
    url = f"http://{host}:{port}{path}"
    data = raw_body if raw_body is not None else (
        json.dumps(body).encode() if body is not None else None
    )
    req_method = method or ("POST" if data is not None else "GET")
    req_headers = dict(headers or {})
    if data is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = content_type
    if token is not None and "X-Pulse-Token" not in req_headers:
        req_headers["X-Pulse-Token"] = token
    r = urllib.request.Request(url, data=data, method=req_method, headers=req_headers)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return resp.status, ({} if empty_json else None)
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = e.read()
        e.close()
        if not raw:
            return e.code, ({} if empty_json else None)
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode("utf-8", "replace")
    except Exception as e:
        if catch_errors:
            return 0, f"{type(e).__name__}: {e}"
        raise


def start_instance(agent_src, port, token, *, prefix="pulse_test_",
                   config_overrides=None, patch_src=None,
                   wait_snapshot=True):
    """Copy agent.py into a fresh temp dir, launch it, and wait for /health
    (and, by default, the first 200 /snapshot)."""
    tmp = tempfile.mkdtemp(prefix=prefix)
    dst = os.path.join(tmp, "agent.py")
    shutil.copyfile(agent_src, dst)
    if patch_src is not None:
        with open(dst, encoding="utf-8") as f:
            src = f.read()
        src = patch_src(src)
        with open(dst, "w", encoding="utf-8") as f:
            f.write(src)
    cfg = {
        "port": port,
        "token": token,
        "enableKill": True,
        "enablePower": True,
        "sampleIntervalSeconds": 0.5,
        "relayEnabled": False, "discoveryEnabled": False,  # explicit: prod default is ON — tests must
                                # never ride the real relay by accident
    }
    if config_overrides:
        cfg.update(config_overrides)
    with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        raise RuntimeError(f"port {port} already in use — aborting")
    except (ConnectionRefusedError, socket.timeout, TimeoutError, OSError):
        pass
    proc = subprocess.Popen(
        [sys.executable, dst], cwd=tmp,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    deadline = time.time() + 20
    while time.time() < deadline:
        if proc.poll() is not None:
            err = proc.stderr.read()
            proc.stderr.close()
            raise RuntimeError(
                f"agent exited early rc={proc.returncode}: {err[-400:]}"
            )
        try:
            st, _ = req(port, "/health", timeout=1)
            if st == 200:
                if not wait_snapshot:
                    return tmp, proc
                d2 = time.time() + 15
                while time.time() < d2:
                    try:
                        st2, _ = req(port, "/snapshot", token=token, timeout=1)
                        if st2 == 200:
                            return tmp, proc
                    except OSError:
                        pass
                    time.sleep(0.2)
                raise RuntimeError(
                    f"agent healthy but /snapshot never ready on {port}"
                )
        except OSError:
            pass
        time.sleep(0.25)
    proc.terminate()
    raise RuntimeError(f"agent never became healthy on port {port}")


def spawn_dummy(kind="python"):
    """Spawn a harmless dummy process that sleeps 300 s."""
    cmd = (["ping", "-n", "300", "127.0.0.1"] if kind == "ping"
           else [sys.executable, "-c", "import time; time.sleep(300)"])
    return subprocess.Popen(
        cmd, creationflags=CREATE_NO_WINDOW,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
