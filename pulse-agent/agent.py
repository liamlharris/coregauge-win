#!/usr/bin/env python3
"""
Pulse Windows Agent — live PC stats + process/power control over LAN HTTP.

Part of the Pulse project (iPhone PC monitor). Protocol spec: PROTOCOL.md
Companion app: /Users/bill/Desktop/Pulse on the user's MacBook.

Run:  python agent.py            (or run_agent.bat)
Deps: psutil  (pip install psutil)

Security: binds 0.0.0.0 on the configured port (home LAN only — never port-forward).
Token auth on all endpoints except /health. Kill/power gated by config flags.
"""

import atexit
import base64
import ctypes
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import platform
import re
import secrets
import select
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
from collections import deque
from urllib.parse import parse_qs, quote, urlparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil

try:
    import win32pdh  # pywin32 — GPU usage counters (optional)
except ImportError:
    win32pdh = None  # absent: only NVIDIA cards, and no per-process GPU stats



def _store_data_dir():
    """Per-user data folder when running from a Microsoft Store (MSIX) install,
    else None. The install folder is read-only there. src/store.rs resolves the
    same folder, and Windows deletes it when the app is uninstalled."""
    if os.name != "nt":
        return None
    try:
        length = ctypes.c_uint32(0)
        # ERROR_INSUFFICIENT_BUFFER = there is a package name to return;
        # an unpackaged process gets APPMODEL_ERROR_NO_PACKAGE (15700).
        if ctypes.windll.kernel32.GetCurrentPackageFullName(
                ctypes.byref(length), None) != 122:
            return None
        path = os.path.join(os.environ["LOCALAPPDATA"], "PulseAgent")
        os.makedirs(path, exist_ok=True)
        return path
    except (AttributeError, KeyError, OSError):
        return None


STORE_DATA_DIR = _store_data_dir()
if STORE_DATA_DIR:
    HERE = STORE_DATA_DIR
elif getattr(sys, "frozen", False):
    # PyInstaller bundle: keep config/logs next to the .exe, NOT in the
    # temporary _MEI extraction dir (else the token regenerates every run).
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
LOG_PATH = os.path.join(HERE, "agent.log")

DEFAULT_CONFIG = {
    "port": 8770,
    "token": "",                    # generated (uuid4 hex) on first run if empty
    "enableKill": True,
    "enablePower": True,
    "powerDelaySeconds": 10,
    "sampleIntervalSeconds": 1.0,
    "processListCap": 100,
    "topPerMetric": 60,
    "liveWindowSeconds": 10.0,  # client-active window keeping the agent
                                # in live (~1 Hz) update mode
    "idleUpdateSeconds": 60.0,  # quiet-mode collect ceiling (phone app
                                # closed): snapshot refreshed lazily
    "historyEnabled": True,       # 15 s /history recording (PROTOCOL.md)
    "historyRetentionHours": 48,  # clamped 1..168 by NUMERIC_CONFIG
    "relayEnabled": True,          # outbound WSS to the relay; on by default — premium
                                   # gating is enforced server-side
    "relayUrl": "https://relay.coregauge.app",
    "discoveryEnabled": True,      # announce on the LAN so the phone app finds this PC
    "webViewer": True,             # GET / shows the readings in a browser, to who has the link
    "bindHost": "0.0.0.0",        # interface to bind (0.0.0.0 or 127.0.0.1)
}

# Numeric config fields: (min, max, cast). Sanitized ONCE at load so no
# handler/thread ever has to guard against a hand-edited config.json again:
# invalid values fall back to the DEFAULT_CONFIG value, out-of-range values
# are clamped — every correction is logged.
NUMERIC_CONFIG = {
    "port": (1, 65535, int),
    "sampleIntervalSeconds": (0.1, 60.0, float),
    "processListCap": (1, 1000, int),
    "topPerMetric": (1, 1000, int),
    "powerDelaySeconds": (0, 3600, int),
    "liveWindowSeconds": (1.0, 600.0, float),
    "idleUpdateSeconds": (5.0, 86400.0, float),
    "historyRetentionHours": (1, 168, int),
}
BOOL_CONFIG = ("enableKill", "enablePower", "historyEnabled", "relayEnabled",
               "discoveryEnabled", "webViewer")


def _coerce_bounded_num(raw, lo, hi, cast):
    """Coerce raw to a finite number clamped to [lo, hi]; returns (val, clamped)."""
    if isinstance(raw, bool):  # bool is an int subclass — not a number here
        raise ValueError("boolean is not a number")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError("non-finite number")
    val = cast(raw)
    if not math.isfinite(val):
        raise ValueError("non-finite number")
    if not (lo <= val <= hi):
        return min(max(val, lo), hi), True
    return val, False


def _sanitize_config(file_cfg: dict) -> dict:
    """Coerce the known numeric/bool keys of a config file to safe values.
    Unknown keys pass through untouched. Never raises."""
    out = dict(file_cfg)
    for key, (lo, hi, cast) in NUMERIC_CONFIG.items():
        if key not in file_cfg:
            continue
        raw = file_cfg[key]
        try:
            val, clamped = _coerce_bounded_num(raw, lo, hi, cast)
            if clamped:
                log(f"config: {key}={raw!r} out of range [{lo}, {hi}]; clamped to {val}")
        except (TypeError, ValueError, OverflowError):
            val = cast(DEFAULT_CONFIG[key])
            log(f"config: {key}={raw!r} invalid; using default {val}")
        out[key] = val
    for key in BOOL_CONFIG:
        if key not in file_cfg or isinstance(file_cfg[key], bool):
            continue
        raw = file_cfg[key]
        # bool("false") would be True — parse the common hand-edited forms
        # as intended instead of trusting Python truthiness.
        if isinstance(raw, str):
            val = raw.strip().lower() not in ("false", "0", "no", "off", "")
        elif isinstance(raw, (int, float)):
            val = bool(raw)
        else:
            val = bool(DEFAULT_CONFIG[key])
        log(f"config: {key}={raw!r} is not a boolean; using {val}")
        out[key] = val
    if "token" in out and not isinstance(out["token"], str):
        log("config: token is not a string; regenerating")
        out["token"] = ""
    if "bindHost" in out:
        bh = out["bindHost"]
        if not isinstance(bh, str) or not bh.strip():
            log(f"config: bindHost={bh!r} invalid; using default {DEFAULT_CONFIG['bindHost']!r}")
            out["bindHost"] = DEFAULT_CONFIG["bindHost"]
        else:
            out["bindHost"] = bh.strip()
    if "relayUrl" in out:
        ru = out["relayUrl"]
        if not isinstance(ru, str) or urlparse(ru.strip()).scheme not in ("http", "https"):
            log(f"config: relayUrl={ru!r} invalid; using default")
            out["relayUrl"] = DEFAULT_CONFIG["relayUrl"]
        else:
            out["relayUrl"] = ru.strip().rstrip("/")
    return out


# Processes that must never be killed via the API (critical Windows processes).
KILL_DENYLIST = {
    "system idle process", "system", "registry", "memory compression",
    "smss.exe", "csrss.exe", "wininit.exe", "services.exe", "lsass.exe",
    "winlogon.exe", "searchindexer.exe", "spoolsv.exe",
    "svchost.exe", "conhost.exe", "dllhost.exe", "explorer.exe",
    "dwm.exe",
}

# Names commonly associated with Windows system processes (for the isSystem flag).
SYSTEM_NAMES = KILL_DENYLIST | {
    "taskhostw.exe", "runtimebroker.exe",
    "sihost.exe", "fontdrvhost.exe", "lsaiso.exe", "securityhealthservice.exe",
    "msmpeng.exe", "nissrv.exe", "usersystemservice.exe",
}

# --- concurrent-kill guard --------------------------------------------------
# TerminateProcess on an already-dead process succeeds silently while any
# handle to it is still open, so two concurrent kills of one pid can BOTH
# report 200 (caught by test_stress.py's kill race). _kill_lock serializes
# the check-and-kill critical section; _recent_kills remembers pids we
# killed (pid -> (create_time, monotonic deadline)) so a duplicate kill
# within _RECENT_KILL_TTL answers 404 instead of a second 200. A pid the OS
# reused for a DIFFERENT process (different create_time) stays killable.
# Pinned by test_kill_race.py.
_kill_lock = threading.Lock()
_recent_kills: dict = {}
_RECENT_KILL_TTL = 5.0

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# ---- CPU temperature via the elevated sensor sidecar -----------------------
# Desktop Ryzen CPUs expose no user-mode temperature API on Windows (no ACPI
# thermal zones, no root\wmi classes, no perf-counter instances; psutil
# exports nothing on Windows). AMD's official route is its Ryzen Master
# driver stack, which only answers elevated processes — so sensor_sidecar.py
# runs elevated (Task Scheduler task "PulseSensorSidecar", installed once via
# tools\install-sidecar-task.ps1) and serves the reading on 127.0.0.1:8771.
# Agent side: 2 s cache + 0.5 s timeout, so a dead/absent sidecar never slows
# a sample. PULSE_SENSOR_URL env var overrides the URL (tests).
SIDECAR_SENSORS_URL = os.environ.get(
    "PULSE_SENSOR_URL", "http://127.0.0.1:8771/sensors")
_sidecar_cache = {"ts": 0.0, "temp": None}
# A system-wide proxy must never see (or break) loopback requests.
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_sidecar_lock = threading.Lock()


def _sensor_sidecar_temperature():
    """Last CPU temp from the sidecar (deg C) or None. Never raises."""
    now = time.time()
    with _sidecar_lock:
        if now - _sidecar_cache["ts"] < 2.0:
            return _sidecar_cache["temp"]
    temp = None
    try:
        req = urllib.request.Request(SIDECAR_SENSORS_URL,
                                     headers={"User-Agent": "pulse-agent"})
        with _NO_PROXY_OPENER.open(req, timeout=0.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        updated_at = data.get("updatedAt")
        if (not isinstance(updated_at, (int, float))
                or isinstance(updated_at, bool)
                or not math.isfinite(float(updated_at))
                or (now - float(updated_at)) > 10.0):
            temp = None
        else:
            t = data.get("cpuTempC")
            if (isinstance(t, (int, float)) and not isinstance(t, bool)
                    and math.isfinite(float(t)) and 0.0 < float(t) < 150.0):
                temp = round(float(t), 1)
    except Exception:
        temp = None
    with _sidecar_lock:
        _sidecar_cache["ts"] = now
        _sidecar_cache["temp"] = temp
    return temp


# ---- /history recording (PROTOCOL.md "GET /history") ----------------------
HISTORY_SCHEMA = 1
HISTORY_INTERVAL = 15        # seconds — the grid every sample t lands on
HISTORY_DIR_NAME = "history"
HISTORY_FSYNC_EVERY = 20     # lines between fsyncs (plus one at shutdown)
HISTORY_MAX_LIMIT = 2000
HISTORY_DEFAULT_LIMIT = 1000

AGENT_ID_PATH = os.path.join(HERE, "agent_id.json")


_helper_failures_logged = set()
_helper_failures_lock = threading.Lock()


def _log_helper_failure_once(name: str, exc) -> None:
    """Round-7 pointer 1: every counter helper hides failures behind an
    except — log the FIRST failure of each helper once, so a 'null
    forever' field gets noticed instead of silently degrading."""
    with _helper_failures_lock:
        if name in _helper_failures_logged:
            return
        _helper_failures_logged.add(name)
    log(f"history: {name}() failed ({exc!r}); its field stays null "
        "until the helper works again")


def _note_helper_ok(name: str) -> None:
    """Round-8 LOW: a brief failure at boot must not use up the only
    one-shot log line — clear the flag on success so a later, lasting
    failure gets reported again."""
    with _helper_failures_lock:
        _helper_failures_logged.discard(name)


# ---- power-user round: throttle vocabulary + per-core times + smi path ----
# NVML throttle bits do NOT follow the vocabulary order (review r16-N2).
# THROTTLE_BITS maps NVML bit values to names; this is the EXACT table the
# Linux agent uses (pulse-linux agent.py) — keep both in sync.
THROTTLE_VOCAB = [
    "gpu_idle",
    "sw_power_cap",
    "sw_thermal_slowdown",
    "hw_slowdown",
    "hw_thermal_slowdown",
    "hw_power_brake_slowdown",
    "sync_boost",
    "applications_clocks_setting",
    "display_clocks_setting",
]
THROTTLE_BITS = {
    0x001: "gpu_idle",
    0x002: "applications_clocks_setting",
    0x004: "sw_power_cap",
    0x008: "hw_slowdown",
    0x010: "sync_boost",
    0x020: "sw_thermal_slowdown",
    0x040: "hw_thermal_slowdown",
    0x080: "hw_power_brake_slowdown",
    0x100: "display_clocks_setting",
}
_NAME_TO_BIT = {name: bit for bit, name in THROTTLE_BITS.items()}


def _parse_throttle_reasons(raw):
    """nvidia-smi clocks_event_reasons.active hex bitmask -> active reason
    names in the PINNED vocabulary order (PROTOCOL.md), mapped via the NVML
    bit table (THROTTLE_BITS) -- bit POSITIONS do NOT follow the vocabulary
    order (review r16-N2). Unknown bits are SKIPPED (never invented
    strings); empty mask -> [] (not throttled); unparseable -> None (the
    field degrades to null)."""
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    try:
        mask = int(raw, 16)
    except ValueError:
        return None
    return [name for name in THROTTLE_VOCAB
            if mask & _NAME_TO_BIT.get(name, 0)]


def _cpu_times_per_core():
    """[(busy, total)] seconds per LOGICAL core, ordered by core index.
    Same busy/idle convention as _cpu_times (Windows: busy = user +
    system; interrupt/dpc time is inside kernel time — do NOT add, it
    would double-count). None when psutil raises or reports no usable
    cores."""
    try:
        cores = psutil.cpu_times(percpu=True)
        _note_helper_ok("_cpu_times_per_core")
    except Exception as e:
        _log_helper_failure_once("_cpu_times_per_core", e)
        return None
    out = []
    for c in cores or []:
        busy = c.user + c.system
        total = busy + c.idle
        if total > 0:
            out.append((busy, total))
    return out or None


# nvidia-smi path, resolved ONCE and cached (reviewer r22 pointer b). NEVER
# a bare name: Windows CreateProcess searches the application directory and
# cwd before PATH, so a bare "nvidia-smi" can be hijacked by a planted exe.
# DCH drivers ship System32\nvidia-smi.exe; pre-DCH drivers ship
# %ProgramFiles%\NVIDIA Corporation\NVSMI\. Any OSError (including
# PermissionError) at resolve time = unavailable for the process life.
_NVIDIA_SMI_PATH = None
_NVIDIA_SMI_RESOLVED = False


_NVIDIA_SMI_NEG_RECHECK = 600.0  # r23-Q3: recheck "not found" every 10 min
_NVIDIA_SMI_NEG_AT = None        # monotonic time when None was cached


def _reset_nvidia_smi_cache():
    """r23-Q3: a spawn raising FileNotFoundError means the cached path
    vanished — re-resolve on the next call."""
    global _NVIDIA_SMI_PATH, _NVIDIA_SMI_RESOLVED, _NVIDIA_SMI_NEG_AT
    _NVIDIA_SMI_PATH = None
    _NVIDIA_SMI_RESOLVED = False
    _NVIDIA_SMI_NEG_AT = None


def _resolve_nvidia_smi():
    """Absolute nvidia-smi path or None (cached; see _NVIDIA_SMI_PATH).
    r23-Q3: a FOUND path caches for the process lifetime (driver updates
    replace the file at the same path); a "not found" result is rechecked
    every _NVIDIA_SMI_NEG_RECHECK seconds — isfile only, NO spawn, so the
    sweep rates are unchanged — a driver installed mid-session is picked
    up within 10 minutes."""
    global _NVIDIA_SMI_PATH, _NVIDIA_SMI_RESOLVED, _NVIDIA_SMI_NEG_AT
    if _NVIDIA_SMI_RESOLVED:
        if _NVIDIA_SMI_PATH is not None:
            return _NVIDIA_SMI_PATH
        if (_NVIDIA_SMI_NEG_AT is not None
                and time.monotonic() - _NVIDIA_SMI_NEG_AT
                < _NVIDIA_SMI_NEG_RECHECK):
            return None
    _NVIDIA_SMI_RESOLVED = True
    _NVIDIA_SMI_NEG_AT = time.monotonic()
    candidates = []
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidates.append(os.path.join(system_root, r"System32", "nvidia-smi.exe"))
    program_files = os.environ.get("ProgramFiles") or r"C:\Program Files"
    candidates.append(os.path.join(
        program_files, r"NVIDIA Corporation", "NVSMI", "nvidia-smi.exe"))
    for path in candidates:
        # os.path.isfile never raises (OSError -> False), r23-Q3.
        if os.path.isfile(path):
            _NVIDIA_SMI_PATH = path
            break
    if _NVIDIA_SMI_PATH is None:
        log("nvidia-smi: not found at any known location — GPU fields stay null")
    return _NVIDIA_SMI_PATH


def _cpu_times():
    """(busy_seconds, total_seconds) system-wide since boot, via psutil.
    Windows-shaped (round-7 pointer 1): psutil's Windows cpu_times has
    (user, system, idle, interrupt, dpc) — NO irq/softirq/steal (those
    are Linux-only; reading them raised AttributeError into the except
    and made this return None on EVERY Windows tick). psutil's system
    already excludes idle, and interrupt/dpc time is inside kernel time
    (GetSystemTimes), so busy = user + system; adding interrupt/dpc
    would double-count kernel time."""
    try:
        times = psutil.cpu_times()
        busy = times.user + times.system
        total = busy + times.idle
        _note_helper_ok("_cpu_times")
        return busy, total
    except Exception as e:
        _log_helper_failure_once("_cpu_times", e)
        return None


def _net_counters_by_dev():
    """{iface: (rx_bytes, tx_bytes)} per non-loopback interface."""
    try:
        counters = psutil.net_io_counters(pernic=True) or {}
        out = {}
        for name, c in counters.items():
            low = name.lower()
            if name == "lo" or low.startswith("loopback") \
                    or "loopback" in low or "pseudo" in low:
                continue
            out[name] = (c.bytes_recv, c.bytes_sent)
        _note_helper_ok("_net_counters_by_dev")
        return out
    except Exception as e:
        _log_helper_failure_once("_net_counters_by_dev", e)
        return {}


def _disk_counters_by_dev():
    """{device: (read_bytes, write_bytes)} per physical disk."""
    try:
        counters = psutil.disk_io_counters(perdisk=True) or {}
        _note_helper_ok("_disk_counters_by_dev")
        return {dev: (c.read_bytes, c.write_bytes)
                for dev, c in counters.items()}
    except Exception as e:
        _log_helper_failure_once("_disk_counters_by_dev", e)
        return {}


def _mem_counters():
    """(total_bytes, available_bytes) from virtual memory."""
    try:
        mem = psutil.virtual_memory()
        _note_helper_ok("_mem_counters")
        return mem.total, mem.available
    except Exception as e:
        _log_helper_failure_once("_mem_counters", e)
        return 0, 0


def _swap_counters():
    """(total_bytes, free_bytes); (0, 0) when no pagefile/swap."""
    try:
        swap = psutil.swap_memory()
        _note_helper_ok("_swap_counters")
        return swap.total, swap.free
    except Exception as e:
        _log_helper_failure_once("_swap_counters", e)
        return 0, 0


def _cpu_temperature():
    """Sidecar-first CPU temp chain (Sampler._cpu_temperature)."""
    return Sampler._cpu_temperature()


def _reject_constant(name):
    """json.loads accepts NaN/Infinity tokens by default; the writer uses
    allow_nan=False, so such a token in a day file is foreign corruption.
    Reject it (ValueError -> the line is skipped like any unparseable
    line) instead of letting it poison the deque or abort a repair
    (round-8 LOW)."""
    raise ValueError(f"non-finite constant in history file: {name}")


def _rfc3339(epoch: float) -> str:
    """The wire timestamp form: RFC 3339 UTC with the Z designator."""
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_rfc3339(value):
    """epoch seconds for the wire form (RFC 3339 UTC with Z, optional
    fractional seconds — amendment 10), or None. Deliberately strict: a
    numeric offset or anything else is a 400, not a guess."""
    if not isinstance(value, str) or not value.endswith("Z"):
        return None
    body = value[:-1]
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(body, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        return dt.timestamp()
    return None


def _finite_or_none(x):
    """Amendment 4: one NaN/inf token makes the app's whole page fail to
    decode. Non-finite numbers become null; _write_sample's
    allow_nan=False is the belt-and-braces behind this guard."""
    if x is None:
        return None
    try:
        val = float(x)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _round_or_none(val, ndigits):
    """round(_finite_or_none(val), ndigits); None passes through."""
    val = _finite_or_none(val)
    return None if val is None else round(val, ndigits)


def _dev_delta(prev, cur, idx):
    """(total, reset) for one counter family (amendment 3): sum the
    per-device deltas across devices present in BOTH snapshots; a device
    whose counters went backwards (interface down/up, hotplug, 32-bit
    wrap) is excluded and flags a reset — the caller nulls that field for
    this window instead of clamping to 0. New devices join at the next
    tick; vanished ones drop out. (None, False) when a snapshot is
    missing."""
    if prev is None or cur is None:
        return None, False
    total = 0
    reset = False
    for dev, pair in cur.items():
        old = prev.get(dev)
        if old is None:
            continue  # new device: joins at the next tick
        delta = pair[idx] - old[idx]
        if delta < 0:
            reset = True
            continue
        total += delta
    return total, reset


def _load_agent_id() -> str:
    """Stable per-install identity (PROTOCOL.md /history). uuid4 on first
    run, saved next to config.json, never changes — the app keys its
    per-PC history store by it, because host:port changes with DHCP. A
    corrupt file is regenerated LOUDLY: silently minting a new identity
    every boot would orphan every stored history."""
    try:
        with open(AGENT_ID_PATH, "r", encoding="utf-8") as f:
            val = json.load(f)
        aid = val.get("agentId") if isinstance(val, dict) else None
        if isinstance(aid, str) and aid:
            return aid
        log("agent_id.json is corrupt; regenerating the agent identity")
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log(f"agent_id.json unreadable ({e}); regenerating the agent identity")
    aid = str(uuid.uuid4())
    try:
        tmp = AGENT_ID_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"agentId": aid}, f)
        os.replace(tmp, AGENT_ID_PATH)
    except OSError as e:
        log(f"could not save agent_id.json ({e}); identity is session-only")
    return aid


class MalformedBody(Exception):
    """Request body was fully read (per Content-Length) but is not parseable
    JSON. Answered 400 — PROTOCOL.md promises a uniform 400 for malformed
    bodies on every route, checked after auth and before routing."""


class MalformedContentLength(Exception):
    """Content-Length is present but unparseable, empty, or ambiguous
    (duplicate headers with different values) — a framing error. Answered
    400 with the connection CLOSED: the real body extent is unknown, so
    nothing left on the socket can be trusted for keep-alive."""


LOG_MAX_BYTES = 2 * 1024 * 1024  # rotate agent.log once it reaches this size

def _rotate_log_if_needed() -> None:
    """Size-based rotation for unattended operation: agent.log -> agent.log.1
    (one backup kept). Never raises — a rotation failure must not kill the
    agent; worst case the log just keeps growing until the next attempt."""
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) >= LOG_MAX_BYTES:
            backup = LOG_PATH + ".1"
            if os.path.exists(backup):
                os.remove(backup)
            os.replace(LOG_PATH, backup)
    except OSError:
        pass

def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        _rotate_log_if_needed()
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# Two threads load the config on startup. Unguarded on a first run, each made
# its own token, and the agent then refused the one saved in config.json.
_config_lock = threading.Lock()


def load_config(path: str = None) -> dict:
    if path is None:
        path = CONFIG_PATH
    with _config_lock:
        return _load_config(path)


def _load_config(path: str) -> dict:
    """Load config; generate a token if none is set.

    Preservation rule: an existing-but-unreadable config.json is NEVER
    overwritten — it may hold the token the app stores, or user settings
    recoverable by hand. In that case run on defaults + an in-memory token.
    """
    cfg = dict(DEFAULT_CONFIG)
    readable = False
    if os.path.exists(path):
        try:
            # utf-8-sig: Notepad / PowerShell 5 may save the file with a BOM.
            with open(path, "r", encoding="utf-8-sig") as f:
                file_cfg = json.load(f)
            if not isinstance(file_cfg, dict):
                raise TypeError("config root must be a JSON object")
            cfg.update(_sanitize_config(file_cfg))
            readable = True
        except (OSError, ValueError, TypeError) as e:
            log(f"config.json unreadable ({e}); running with defaults, file left intact")
    if not cfg.get("token"):
        cfg["token"] = uuid.uuid4().hex
        if readable or not os.path.exists(path):
            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2)
                os.chmod(path, 0o600)
                log(f"generated new token -> {path}")
            except OSError as e:
                log(f"could not persist token ({e}); using in-memory token")
        else:
            log("config.json exists but is unreadable — using in-memory token; "
                "fix the file and restart for a stable token")
    return cfg


def get_os_version() -> str:
    """e.g. 'Windows 11 Pro' via the registry; falls back to platform info."""
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
            )
            product = winreg.QueryValueEx(key, "ProductName")[0]
            disp = ""
            try:
                disp = winreg.QueryValueEx(key, "DisplayVersion")[0]
            except OSError:
                pass
            try:
                build = int(winreg.QueryValueEx(key, "CurrentBuildNumber")[0])
            except (OSError, ValueError):
                build = 0
            return _windows_name(product, disp, build)
        except OSError:
            pass
    return platform.platform()


def _windows_name(product: str, display: str, build: int) -> str:
    """Windows 11 still reports ProductName "Windows 10 ..." in the registry;
    the build number (22000+) is what tells the two apart."""
    if build >= 22000 and product.startswith("Windows 10"):
        product = "Windows 11" + product[len("Windows 10"):]
    return f"{product} {display}".strip()


def _system32(exe: str) -> str:
    """Absolute System32 path of a Windows tool. Never a bare name: Windows
    searches the application directory and cwd before PATH, so a planted exe
    could run instead. Elsewhere (tests on POSIX) the bare command name."""
    if os.name != "nt":
        return exe.removesuffix(".exe")
    return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", exe)


def _gpu_sort_key(entry: dict):
    """Sort key for GPU memory: null (no GPU context) sorts last."""
    val = entry.get("gpuMemoryMB")
    return (val is not None, val if val is not None else 0.0)


def _gpu_util_sort_key(entry: dict):
    """Sort key for GPU utilization %: null (no GPU context) sorts last."""
    val = entry.get("gpuUtilPercent")
    return (val is not None, val if val is not None else 0.0)


def _round_gpu_mb(val):
    return round(val, 1) if val is not None else None


def _round_gpu_util(val):
    """Clamp 0-100, 1 decimal; None passes through (no GPU context)."""
    if val is None:
        return None
    return round(min(100.0, max(0.0, float(val))), 1)


# ---- r23-B1: ONE bounded spawn shape for every nvidia-smi call ----
# subprocess.run(timeout=6) is NOT bounded on the timeout path: CPython
# kills the child, then waits forever (Windows: process.communicate();
# POSIX: process.wait()). An NVML kernel hang therefore wedges the
# calling thread (sampler or history recorder) forever, and a hung
# driver costs the full timeout every cycle because the extras backoff
# never covered the main 5-field query.
_GPU_QUERY_FIELDS = ("name,temperature.gpu,utilization.gpu,"
                     "memory.used,memory.total")
_GPU_MAIN_TIMEOUT = 6.0      # main 5-field query (sampler + history)
_GPU_HISTORY_FIELDS = (_GPU_QUERY_FIELDS + ",power.draw")
                            # r25-Q2: the history recorder's own fallback
                            # query — power.draw is valid on every driver
                            # (unsupported prints [N/A]), so idle rows
                            # carry gpuPowerW without extra spawns.
_GPU_WEDGE_COOLDOWN = 600.0  # r23-B1 wedge latch: a process that survives
                             # kill() = driver stuck in the kernel
_gpu_wedge_until = 0.0       # monotonic deadline; 0.0 = no latch
_gpu_wedge_logged = False


def _parse_power_w(s):
    """Tolerant power.draw parse (r25-Q2): '[N/A]', empty or garbage ->
    None; a bare wattage float -> float. Never raises."""
    if s is None:
        return None
    s = s.strip().strip("[]").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_nvidia_rows(out) -> list:
    """One /snapshot GPU per nvidia-smi row (_GPU_QUERY_FIELDS, plus an
    optional power.draw). Strict: a row with any unparseable field becomes
    None, which keeps the other rows' positions (and readings) intact."""
    rows = []
    for row in (out or "").strip().splitlines():
        try:
            name, temp, util, m_used, m_total, *power = [
                s.strip() for s in row.split(",")]
            gpu = {
                "usage": float(util),
                "temperature": float(temp),
                "memoryUsedGB": round(float(m_used) / 1024.0, 2),
                "memoryTotalGB": round(float(m_total) / 1024.0, 2),
                "name": name,
            }
        except ValueError:
            rows.append(None)
            continue
        if power:
            gpu["powerW"] = _parse_power_w(power[0])
        rows.append(gpu)
    return rows


def _gpu_spawn(query_fields, timeout, clock=None):
    """Bounded Popen spawn for nvidia-smi (r23-B1). NEVER raises, NEVER
    wedges the caller: Popen + communicate(timeout); on timeout kill()
    then communicate(timeout=1) in its OWN try — an NVML kernel hang can
    block TerminateProcess. If the killed process STILL won't exit, the
    wedge latch stops all spawning for _GPU_WEDGE_COOLDOWN and logs ONCE
    (otherwise every retry leaks a stuck process + 2 reader threads).
    Returns (status, stdout_or_None, diagnostic_or_None); status is
    "ok" | "error" | "timeout" (latched calls report "timeout" without
    spawning). The diagnostic is stdout+stderr: real nvidia-smi prints
    the invalid-field message to STDOUT with rc=2 and leaves stderr
    empty (verified on Linux 620.85.02), so a stderr-only diagnostic
    can never settle power_only on a real driver."""
    global _gpu_wedge_until, _gpu_wedge_logged
    smi = _resolve_nvidia_smi()
    if smi is None:
        return "error", None, None
    now = clock() if clock is not None else time.monotonic()
    if now < _gpu_wedge_until:
        return "timeout", None, None  # latched: driver stuck in kernel
    try:
        proc = subprocess.Popen(
            [smi, f"--query-gpu={query_fields}",
             "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        _reset_nvidia_smi_cache()  # r23-Q3: cached path vanished
        return "error", None, None
    except (OSError, subprocess.SubprocessError):
        return "error", None, None
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass  # an already-exited child raises PermissionError (OSError)
        try:
            proc.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            # r23-B1 wedge latch: kill() did not finish — driver stuck in
            # the kernel. Stop spawning for the cooldown; log ONCE.
            _gpu_wedge_until = now + _GPU_WEDGE_COOLDOWN
            if not _gpu_wedge_logged:
                _gpu_wedge_logged = True
                log("nvidia-smi: killed process did NOT exit (kernel-stuck?) "
                    "— GPU spawning paused for 10 min (wedge latch)")
        except (OSError, ValueError):
            pass  # stream-closed race — the child is gone
        return "timeout", None, None
    except (OSError, ValueError):
        return "error", None, None
    if proc.returncode == 0 and (out or "").strip():
        if _gpu_wedge_logged:
            # r25: per-episode wedge log — the latch expired and spawns
            # work again; say so once (otherwise a second wedge episode
            # hours later logs nothing).
            _gpu_wedge_logged = False
            log("nvidia-smi: recovered — GPU spawning resumed")
        return "ok", out, None
    diag = ((out or "") + "\n" + (err or "")).strip()
    return "error", None, (diag or None)


# ---- AMD and Intel GPUs ----
# Windows itself knows every GPU: D3DKMT (user mode, gdi32.dll) lists them with
# their memory and temperature, and the "GPU Engine" counters say how busy they
# are, the same sources as Task Manager. No vendor tool, no extra driver, and
# it works in the Store package. nvidia-smi knows more about NVIDIA cards, so
# they only come from here when it is missing.
_GIB = 1024 ** 3


class _AdapterInfo(ctypes.Structure):  # D3DKMT_ADAPTERINFO
    _fields_ = [("hAdapter", ctypes.c_uint32),
                ("LuidLow", ctypes.c_uint32), ("LuidHigh", ctypes.c_uint32),
                ("NumOfSources", ctypes.c_uint32),
                ("bPrecisePresentRegionsPreferred", ctypes.c_int32)]


class _EnumAdapters2(ctypes.Structure):  # D3DKMT_ENUMADAPTERS2
    _fields_ = [("NumAdapters", ctypes.c_uint32),
                ("pAdapters", ctypes.POINTER(_AdapterInfo))]


class _QueryAdapterInfo(ctypes.Structure):  # D3DKMT_QUERYADAPTERINFO
    _fields_ = [("hAdapter", ctypes.c_uint32), ("Type", ctypes.c_int32),
                ("pPrivateDriverData", ctypes.c_void_p),
                ("PrivateDriverDataSize", ctypes.c_uint32)]


class _SegmentSizeInfo(ctypes.Structure):  # D3DKMT_SEGMENTSIZEINFO
    TYPE = 3
    _fields_ = [("DedicatedVideoMemorySize", ctypes.c_uint64),
                ("DedicatedSystemMemorySize", ctypes.c_uint64),
                ("SharedSystemMemorySize", ctypes.c_uint64)]


class _AdapterAddress(ctypes.Structure):  # D3DKMT_ADAPTERADDRESS
    TYPE = 6
    _fields_ = [("BusNumber", ctypes.c_uint32),
                ("DeviceNumber", ctypes.c_uint32),
                ("FunctionNumber", ctypes.c_uint32)]


class _AdapterRegistryInfo(ctypes.Structure):  # D3DKMT_ADAPTERREGISTRYINFO
    TYPE = 8
    _fields_ = [(name, ctypes.c_uint16 * 260) for name in (
        "AdapterString", "BiosString", "DacType", "ChipType")]


class _AdapterType(ctypes.Structure):  # D3DKMT_ADAPTERTYPE
    TYPE = 15
    _fields_ = [("Value", ctypes.c_uint32)]
    RENDER, SOFTWARE = 1 << 0, 1 << 2
    DISCRETE, INTEGRATED = 1 << 4, 1 << 5  # only set on hybrid laptops
    INDIRECT_DISPLAY = 1 << 6


class _DeviceIds(ctypes.Structure):  # D3DKMT_QUERY_DEVICE_IDS
    TYPE = 31
    _fields_ = [(name, ctypes.c_uint32) for name in (
        "PhysicalAdapterIndex", "VendorID", "DeviceID", "SubVendorID",
        "SubSystemID", "RevisionID", "BusType")]


class _AdapterPerfData(ctypes.Structure):  # D3DKMT_ADAPTER_PERFDATA
    TYPE = 62
    _fields_ = [("PhysicalAdapterIndex", ctypes.c_uint32),
                ("MemoryFrequency", ctypes.c_uint64),
                ("MaxMemoryFrequency", ctypes.c_uint64),
                ("MaxMemoryFrequencyOC", ctypes.c_uint64),
                ("MemoryBandwidth", ctypes.c_uint64),
                ("PCIEBandwidth", ctypes.c_uint64),
                ("FanRPM", ctypes.c_uint32),
                ("Power", ctypes.c_uint32),        # 0.1 % of the limit, not watts
                ("Temperature", ctypes.c_uint32),  # 0.1 deg C
                ("PowerStateOverride", ctypes.c_uint8)]


_GPU_MAKERS = {0x10DE: "NVIDIA", 0x1002: "AMD", 0x8086: "Intel"}


class _D3dkmt:
    """The D3DKMT calls DxGpus needs."""

    def __init__(self):
        self._dll = ctypes.WinDLL("gdi32")

    def _query(self, handle, kind):
        """A filled-in `kind` struct, or None when the driver won't say."""
        data = kind()
        arg = _QueryAdapterInfo(handle, kind.TYPE,
                                ctypes.cast(ctypes.pointer(data), ctypes.c_void_p),
                                ctypes.sizeof(data))
        failed = self._dll.D3DKMTQueryAdapterInfo(ctypes.byref(arg))
        return None if failed else data

    def adapters(self):
        """Every GPU that can render, software ones left out. close() them."""
        arg = _EnumAdapters2()
        if self._dll.D3DKMTEnumAdapters2(ctypes.byref(arg)):
            return []
        infos = (_AdapterInfo * max(1, arg.NumAdapters))()
        arg.pAdapters = infos
        if self._dll.D3DKMTEnumAdapters2(ctypes.byref(arg)):
            return []
        found = []
        for info in infos[:arg.NumAdapters]:
            flags = self._query(info.hAdapter, _AdapterType)
            flags = flags.Value if flags else _AdapterType.RENDER
            if (not flags & _AdapterType.RENDER
                    or flags & (_AdapterType.SOFTWARE | _AdapterType.INDIRECT_DISPLAY)):
                self.close(info.hAdapter)
                continue
            text = self._query(info.hAdapter, _AdapterRegistryInfo)
            size = self._query(info.hAdapter, _SegmentSizeInfo)
            where = self._query(info.hAdapter, _AdapterAddress)
            ids = self._query(info.hAdapter, _DeviceIds)
            found.append({
                "handle": info.hAdapter,
                "luid": (info.LuidHigh, info.LuidLow),
                "maker": _GPU_MAKERS.get(ids.VendorID if ids else 0, ""),
                "name": (bytes(text.AdapterString).decode("utf-16-le", "replace")
                         .split("\0")[0] if text else ""),
                "vram": size.DedicatedVideoMemorySize if size else 0,
                "address": ((where.BusNumber, where.DeviceNumber, where.FunctionNumber)
                            if where else (1 << 32,)),
                "flags": flags,
            })
        return found

    def temperature(self, handle):
        perf = self._query(handle, _AdapterPerfData)
        t = perf.Temperature / 10.0 if perf else 0.0
        return round(t, 1) if 0.0 < t < 150.0 else None  # 0 = no sensor

    def close(self, handle):
        self._dll.D3DKMTCloseAdapter(ctypes.byref(ctypes.c_uint32(handle)))


# "pid_4242_luid_0x00000000_0x0000D3A1_phys_0_eng_3_engtype_VideoDecode";
# adapter counters stop after "phys_0" and have no pid.
_PDH_GPU_INSTANCE = re.compile(
    r"(?:pid_(\d+)_)?luid_0x([0-9A-Fa-f]+)_0x([0-9A-Fa-f]+)"
    r"(?:_phys_(\d+))?(?:_eng_(\d+))?(?:_engtype_(\w+))?")


class DxGpus:
    """Every AMD and Intel GPU, plus which processes use any GPU. The sampler
    and the history recorder share ONE instance: usage is a rate, so they need
    a common baseline. Thread-safe; read() never raises."""

    _CACHE = 0.5          # the sampler and the recorder may ask back to back
    _RESCAN = 60.0        # look for added or removed GPUs this often
    _KEEP_USAGE = 10.0    # bridge a counter read that fails now and then
    _MIN_VRAM = _GIB      # less is an integrated GPU's token share

    # GPU Process Memory Dedicated+Shared Usage (bytes) SUM per pid = the
    # Task-Manager-style GPU memory column; GPU Engine "Utilization
    # Percentage" (0-100 per engine instance) follows the AGENT_GPU.md
    # contract: SUM each engine type's instances per pid, then report the
    # LARGEST of those sums (clamped 0-100 on the wire). PDH computes the
    # percentage over the real interval between CollectQueryData calls: an
    # instantaneous rate at the ~1 Hz live cadence, a window average at the
    # idle cadence.
    # A program's own part is the smaller of Dedicated and Local Usage. Windows
    # can count far too much as dedicated: on an RTX 5070 Ti the programs added
    # up to 18.3 GB with 13.3 GB in use, and an overlay with 76 MB on the card
    # showed 3.2 GB. Local Usage fits the card, but on a GPU that shares the
    # PC's RAM it counts that RAM too.
    _COUNTERS = (
        (r"\GPU Process Memory(*)\Dedicated Usage", "own"),
        (r"\GPU Process Memory(*)\Local Usage", "local"),
        (r"\GPU Process Memory(*)\Shared Usage", "mem"),
        (r"\GPU Engine(*)\Utilization Percentage", "util"),
        (r"\GPU Adapter Memory(*)\Dedicated Usage", "vram"),
    )

    def __init__(self, clock=None, d3dkmt=None):
        self._clock = clock or time.monotonic
        self._d3dkmt = d3dkmt
        self._lock = threading.Lock()  # PDH handles are not thread-safe
        self._result = ([], {}, {}, {})
        self._read_at = None
        self._adapters = []
        self._scanned_at = None
        self._failed = False
        self._usage = None      # {luid: busiest engine %} of the last good read
        self._usage_at = 0.0
        # PDH query state (opened lazily, retried every 60 s on failure):
        self._pdh_query = None
        self._pdh_counters = []
        self._pdh_retry_at = 0.0
        self._pdh_failing = False
        self._pdh_logged = set()  # first-failure log keys (mode, handle/path)

    def read(self):
        """(gpus, {pid: MiB}, {pid: busiest engine-type utilization %}, {pid: MiB
        on a card}); gpus in the /snapshot shape, cards before integrated GPUs,
        in a fixed order."""
        with self._lock:
            now = self._clock()
            if self._read_at is not None and now - self._read_at < self._CACHE:
                return self._result
            mem, util, vram, own = self._read_counters(now)
            try:
                gpus = self._read_gpus(now, vram)
            except Exception as e:  # a driver quirk must not stop the sampler
                gpus = []
                if not self._failed:
                    self._failed = True
                    log(f"AMD/Intel GPU read failed ({e!r}); those GPUs are left out")
            small = {g["luid"] for g in self._adapters if g["vram"] < self._MIN_VRAM}
            on_card = {}
            for (pid, luid), mb in own.items():
                if luid not in small:
                    on_card[pid] = on_card.get(pid, 0.0) + mb
            self._result = (gpus, mem, util, on_card)
            self._read_at = self._clock()
            return self._result

    def _read_counters(self, now):
        """({pid: MiB}, {pid: %}, {luid: bytes of its own memory in use},
        {(pid, luid): MiB of that}); refreshes _usage. The query is opened once and reused. GPU Engine's
        percentage is delta-style: the opening collect only establishes the
        base, so the first cycle returns empty and the next (~1 s later) reads
        real values. Counters that cannot be added (missing set) or whose read
        transiently fails (instance churn) are skipped PER COUNTER and degrade
        independently; only a total query failure disables them all."""
        if win32pdh is None or now < self._pdh_retry_at:
            return {}, {}, {}, {}
        try:
            opened_now = False
            if self._pdh_query is None:
                opened_now = True
                self._pdh_query = win32pdh.OpenQuery()
                self._pdh_counters = []
                # The plain AddCounter wants the names in Windows' own language.
                add = getattr(win32pdh, "AddEnglishCounter", win32pdh.AddCounter)
                for path, mode in self._COUNTERS:
                    try:
                        self._pdh_counters.append((mode, add(self._pdh_query, path)))
                    except Exception as e:
                        key = (mode, path)
                        if key not in self._pdh_logged:
                            self._pdh_logged.add(key)
                            log(f"gpu stats: counter unavailable "
                                f"({path}): {e}; that GPU field stays null")
                if not self._pdh_counters:
                    raise RuntimeError("no GPU PDH counters available")
            win32pdh.CollectQueryData(self._pdh_query)
            self._pdh_failing = False
            self._pdh_retry_at = 0.0
            if opened_now:
                # Base collect only: delta-style counters (GPU Engine
                # Utilization Percentage) have no valid formatted value
                # until a SECOND collect establishes the base. This cycle
                # returns empty; the next (~1 s later) reads real values.
                return {}, {}, {}, {}
            mem_out, util_out, vram_out, own_out, local = {}, {}, {}, {}, {}
            type_sums = {}  # (pid, engine type) -> summed utilization %
            engines = {}    # (luid, physical adapter, engine) -> summed %
            for mode, handle in self._pdh_counters:
                try:
                    values = win32pdh.GetFormattedCounterArray(
                        handle, win32pdh.PDH_FMT_DOUBLE)
                except Exception as e:
                    # Transient PDH flakiness (e.g. a GPU-context process
                    # churning between collect and read): skip this counter
                    # this cycle — never take the whole query down.
                    key = (mode, id(handle))
                    if key not in self._pdh_logged:
                        self._pdh_logged.add(key)
                        log(f"gpu stats: {mode} read failed "
                            f"({e}); will retry next cycle")
                    continue
                if mode == "util":
                    self._usage, self._usage_at = {}, now
                for item, val in values.items():
                    m = _PDH_GPU_INSTANCE.match(str(item))
                    if not m:
                        continue
                    pid, high, low, phys, engine, engtype = m.groups()
                    luid = (int(high, 16), int(low, 16))
                    val = float(val or 0.0)
                    if mode == "vram":
                        vram_out[luid] = vram_out.get(luid, 0.0) + val
                    elif pid is None:
                        continue
                    elif mode == "local":
                        key = (int(pid), luid)
                        local[key] = local.get(key, 0.0) + val / 1048576.0
                    elif mode in ("own", "mem"):
                        pid = int(pid)
                        mem_out[pid] = mem_out.get(pid, 0.0) + val / 1048576.0
                        if mode == "own":
                            key = (pid, luid)
                            own_out[key] = own_out.get(key, 0.0) + val / 1048576.0
                    else:
                        key = (int(pid), engtype or "?")
                        type_sums[key] = type_sums.get(key, 0.0) + val
                        key = (luid, phys, engine)
                        engines[key] = engines.get(key, 0.0) + val
            for (pid, _et), total in type_sums.items():
                if total > util_out.get(pid, 0.0):
                    util_out[pid] = total
            for (luid, _phys, _engine), total in engines.items():
                self._usage[luid] = max(self._usage.get(luid, 0.0), total)
            own_out = {key: min(mb, local.get(key, mb)) for key, mb in own_out.items()}
            return mem_out, util_out, vram_out, own_out
        except Exception as e:
            if self._pdh_query is not None:
                try:
                    win32pdh.CloseQuery(self._pdh_query)
                except Exception:
                    pass
                self._pdh_query = None
                self._pdh_counters = []
            self._pdh_retry_at = now + 60.0
            if not self._pdh_failing:
                self._pdh_failing = True
                log(f"gpu stats: PDH query unavailable ({e}); no AMD or Intel "
                    "GPU and no per-process GPU data (retrying in 60s)")
            return {}, {}, {}, {}

    def _scan(self, now):
        """Refresh the list of GPUs."""
        self._scanned_at = now
        if self._d3dkmt is None:
            self._d3dkmt = _D3dkmt()
        old, self._adapters = self._adapters, []
        for gpu in old:
            self._d3dkmt.close(gpu["handle"])
        self._adapters = self._d3dkmt.adapters()
        for gpu in self._adapters:
            flags, address = gpu["flags"], gpu["address"]
            gpu["integrated"] = bool(flags & _AdapterType.INTEGRATED) or (
                not flags & _AdapterType.DISCRETE
                and (address[0] == 0 or gpu["vram"] < self._MIN_VRAM))
            gpu["name"] = " ".join(
                re.sub(r"\((?:R|TM|C)\)", " ", gpu["name"], flags=re.I).split()
            ) or f"{gpu['maker']} GPU".strip()
        self._adapters.sort(key=lambda g: (g["integrated"], g["address"]))

    def _read_gpus(self, now, vram):
        if self._usage is None or now - self._usage_at > self._KEEP_USAGE:
            return []  # no reading (yet) is not 0 %
        if self._scanned_at is None or now - self._scanned_at >= self._RESCAN:
            self._scan(now)
        gpus = []
        for gpu in self._adapters:
            if gpu["maker"] == "NVIDIA" and _resolve_nvidia_smi():
                continue
            luid = gpu["luid"]
            # An idle GPU may have no engine in use at all, but it keeps its
            # memory counter. Without either it is gone (a driver update gives
            # it a new LUID): leave it out and look again soon.
            if vram and luid not in vram and luid not in self._usage:
                self._scanned_at = min(self._scanned_at, now - self._RESCAN + 10.0)
                continue
            has_vram = gpu["vram"] >= self._MIN_VRAM
            gpus.append({
                "usage": round(min(100.0, max(0.0, self._usage.get(luid, 0.0))), 1),
                "temperature": self._d3dkmt.temperature(gpu["handle"]),
                "memoryUsedGB": (round(min(vram.get(luid, 0.0), gpu["vram"]) / _GIB, 2)
                                 if has_vram else 0.0),
                "memoryTotalGB": round(gpu["vram"] / _GIB, 2) if has_vram else 0.0,
                "name": gpu["name"],
                "powerW": None,
                "throttleReasons": None,
            })
        return gpus


class Sampler(threading.Thread):
    """1 Hz collector; caches the latest snapshot for HTTP handlers."""

    def __init__(self, config: dict, clock=None, wall=None):
        super().__init__(daemon=True, name="pulse-sampler")
        self.config = config
        self.snapshot = None
        self._wall = wall or time.time
        self.started = self._wall()
        self._proc_map = {}
        self._last_net = psutil.net_io_counters()
        self._last_disk = psutil.disk_io_counters()
        # power-user round (exact mirror of pulse-linux r18-r22):
        self._clock = clock or time.monotonic  # injectable (sweep tests)
        self._last_tick = self._clock()
        self._gpus = []               # every GPU, NVIDIA first, then DxGpus
        self._gpu = None              # the main one: _gpus[0]
        self._dx = DxGpus(clock)      # AMD + Intel; shared with the recorder
        self._last_gpu_poll = 0.0
        self._gpu_power_unsupported = False  # power.draw "[N/A]": stop
        self._smi_style = None          # nvidia-smi field spelling that
                                        # worked; None until discovered
        self._smi_backoff_until = None  # skip extras this long after a timeout
        self._gpu_main_backoff_until = None  # r25-B2: main-query timeout backoff (monotonic) — gates ONLY the main query; extras keeps _smi_backoff_until
        self._power_only_set_at = None  # when power_only settled (reprobe clock)
        self._combined_fails = 0        # consecutive probe-phase failures
        self._combined_retry_at = None  # when to retry the probe phase
        self._last_cpu_per_core = _cpu_times_per_core() or []
        self._os_version = get_os_version()
        self._pc_name = platform.node()
        psutil.cpu_percent(interval=None)  # baseline for delta semantics
        # Adaptive live/idle update mode (see run() + note_activity()):
        self._last_activity = self._wall()  # last authenticated client req
        self._collect_lock = threading.Lock()  # loop vs on-demand collect
        self._last_collect_mono = self._clock()

    # ---- Adaptive update mode (live vs idle) ----
    # "Live" = a client made an authenticated request within
    # liveWindowSeconds (phone app open / PulseWin polling): collect at
    # sampleIntervalSeconds. "Idle" = clients quiet (phone closed): collect
    # at most every idleUpdateSeconds — the snapshot keeps being served but
    # refreshes lazily. The FIRST /snapshot after idle pulls a synchronous
    # on-demand collect (handler thread, under _collect_lock, ~1 s) so a
    # reopened app sees fresh data immediately. /health pings do NOT count
    # as activity (monitoring loops must not keep the agent live).
    def note_activity(self) -> None:
        self._last_activity = self._wall()

    def _is_live(self) -> bool:
        return (self._wall() - self._last_activity) <= self._cfg_num(
            "liveWindowSeconds", 10.0, 1.0, 600.0)

    def _cfg_num(self, key: str, default: float, lo: float, hi: float) -> float:
        """Validated config read — a hand-edited bad value never raises."""
        raw = self.config.get(key, default)
        try:
            val, _ = _coerce_bounded_num(raw, lo, hi, float)
            return val
        except (TypeError, ValueError, OverflowError):
            return float(default)

    def snapshot_age(self) -> float:
        if self.snapshot is None:
            return float("inf")
        return self._clock() - self._last_collect_mono

    def collect_now(self) -> None:
        """On-demand synchronous collect (handler thread). Serialized with
        the sampler loop by _collect_lock; replaces the cached snapshot."""
        with self._collect_lock:
            if self.snapshot_age() <= 2.0:
                return
            self.snapshot = self._collect()
            self._last_collect_mono = self._clock()

    def _gpu_process_stats(self):
        """({pid: GPU MiB}, {pid: busiest engine-type utilization %}, {pid: MiB
        on a card})."""
        return self._dx.read()[1:]

    # ---- GPUs (polled every ~2 s, cached) ----
    def _poll_gpu(self, now: float) -> None:
        """Refresh _gpus / _gpu. The first entry is the main GPU: the one the
        "gpu" key carries for clients that predate "gpus"."""
        if now - self._last_gpu_poll < 2.0:
            return
        self._last_gpu_poll = now
        self._gpus = self._poll_nvidia(now) + self._dx.read()[0]
        self._gpu = self._gpus[0] if self._gpus else None

    def _poll_nvidia(self, now: float) -> list:
        """Every NVIDIA GPU, one per nvidia-smi row; [] when there is none or
        the driver hangs."""
        # r23-B1: a hung driver must not cost a 6 s spawn every cycle.
        # r25-B2: the main query gets its OWN deadline field in the
        # sampler clock domain — sharing _smi_backoff_until with extras
        # meant one main timeout (wall clock, pre-r25) blocked extras
        # for ~56 years (monotonic never reaches wall+30).
        if (self._gpu_main_backoff_until is not None
                and now < self._gpu_main_backoff_until):
            return []  # r25-Q3 rule: gated => never the old readings
        status, out, _err = _gpu_spawn(_GPU_QUERY_FIELDS, _GPU_MAIN_TIMEOUT,
                                       self._clock)
        if status == "timeout":
            # Hung driver (or wedge latch): back off, drop the readings.
            self._gpu_main_backoff_until = now + self._SMI_EXTRAS_BACKOFF
            return []
        if status != "ok":
            return []  # no NVIDIA GPU / nvidia-smi unavailable
        rows = _parse_nvidia_rows(out)
        if not any(rows):
            return []
        # Power-user extras: tolerant power.draw + throttle bitmask. A
        # SEPARATE query on purpose — the strict 5-field parse above must
        # not degrade on old drivers missing clocks_event_reasons. Both
        # fields degrade independently to null.
        extras = self._poll_gpu_extras()
        for i, gpu in enumerate(rows):
            if gpu is not None:
                gpu["powerW"], gpu["throttleReasons"] = (
                    extras[i] if i < len(extras) else (None, None))
        return [gpu for gpu in rows if gpu is not None]

    # nvidia-smi extras state machine — EXACT mirror of pulse-linux
    # r18-r22 (the Linux machine is the reference implementation; do not
    # branch on platform).
    _SMI_EXTRAS_BACKOFF = 30.0  # seconds; a hung driver must not cost
                                # an extras timeout every cycle
    _POWER_ONLY_REPROBE = 600.0  # power_only may be a misread of a
                                 # transient first-probe error — re-probe
                                 # the combined spellings every 10 min
    _SMI_COMBINED_RETRY = 30.0   # degraded mode retries the combined
                                 # query this often (power-only meanwhile)

    @staticmethod
    def _is_invalid_field(err):
        """True when nvidia-smi reports the FIELD NAME as unknown (not a
        transient busy/driver error). The only evidence that justifies
        settling on power_only: a boot-time "NVML busy" must not lock out
        throttle data for the whole run."""
        return bool(err) and "is not a valid field" in err.lower()

    def _parse_extras(self, out):
        """[(power_w, throttle)], one per card, from an ok query. Without a
        second column (the power-only query) throttle is None."""
        rows = [[s.strip() for s in line.split(",")]
                for line in out.strip().splitlines()]
        if rows and all(r[0].startswith("[") for r in rows):
            # A bracket placeholder ("[N/A]", "[Not Supported]", ...) on every
            # card: power is unsupported here, so stop retrying it.
            self._gpu_power_unsupported = True
        return [(self._power_value(r[0]),
                 _parse_throttle_reasons(r[1]) if len(r) >= 2 else None)
                for r in rows]

    @staticmethod
    def _power_value(raw):
        """power.draw field -> watts (1 dp), or None ("[N/A]", garbage)."""
        try:
            return round(float(raw), 1)
        except ValueError:
            return None

    def _smi(self, query_fields):
        """nvidia-smi --query-gpu=<query_fields> --format=csv,noheader,nounits
        -> ("ok"|"error"|"timeout", stdout-or-None, diagnostic-or-None);
        never raises. Thin wrapper over the shared bounded spawn shape
        _gpu_spawn (r23-B1: ONE Popen shape for every nvidia-smi spawn —
        kill()+communicate(timeout=1) in its own try, plus the wedge
        latch for a kernel-stuck driver); 2 s timeout. The status lets
        callers tell "field name wrong" (fall back once) from "driver
        hung" (stop this cycle). Windows specifics live in _gpu_spawn:
        absolute RESOLVED path (never bare — CreateProcess searches the
        app directory and cwd before PATH, so a bare "nvidia-smi" can be
        hijacked), CREATE_NO_WINDOW (mandatory under pythonw), and
        text=True with errors="replace" (an OEM codepage can break
        text decoding)."""
        return _gpu_spawn(query_fields, 2.0, self._clock)

    def _poll_gpu_extras(self):
        """[(powerW, throttleReasons)], one per card, from tolerant nvidia-smi
        queries; [] when nothing can be read.
        Never raises; fields degrade to None independently. Runs inside
        the same 2 s gate as _poll_gpu. Subprocess timeout is 2 s.
        Spelling memory (_smi_style: None|modern|legacy|power_only): the
        first spelling that works is remembered. power_only settles ONLY
        when BOTH spellings come back invalid-field AND re-probes the
        combined spellings every _POWER_ONLY_REPROBE seconds; ANY failing
        query (error or timeout) puts extras on the 30 s backoff; a probe
        phase failing 3x in a row degrades to power-only per cycle with
        the probe phase retried every _SMI_COMBINED_RETRY seconds; a
        bracket placeholder in power.draw on every card sets
        _gpu_power_unsupported and the power-only branches stop spawning
        entirely.
        EXACT mirror of pulse-linux r22 (reviewer Q1: keep the single
        counter; settle only when both spellings are invalid)."""
        rows = []
        now = self._clock()
        if (self._smi_backoff_until is not None
                and now < self._smi_backoff_until):
            return []
        style = self._smi_style
        if style == "power_only":
            if now - (self._power_only_set_at or 0.0) >= self._POWER_ONLY_REPROBE:
                # r20-Q2b: stamp the reprobe start — if it fails transiently
                # the style stays power_only and the next reprobe waits
                # another 10 min (was: the reprobe fired EVERY cycle until
                # it settled — 3 spawns/cycle).
                self._power_only_set_at = now
                self._combined_fails = 0        # r21: fresh discovery attempt
                self._combined_retry_at = None
                style = None  # r19-Q1b: re-probe the combined spellings
            else:
                if self._gpu_power_unsupported:
                    return []  # r21-A: [N/A] power — nothing to gain
                status, out, _err = self._smi("power.draw")
                if status == "timeout":
                    self._smi_backoff_until = now + self._SMI_EXTRAS_BACKOFF
                    return []
                if status == "ok" and out:
                    rows = self._parse_extras(out)
                return rows
        # r20-Q2a + r21-Q2: degraded mode — a probe phase that keeps failing
        # (a settled spelling, or undetermined discovery) drops to power-only
        # per cycle (1 spawn) and retries the probe phase every
        # _SMI_COMBINED_RETRY seconds. Undetermined keeps style None so a
        # real answer can still settle it (path D was: 3 spawns per cycle
        # forever — 90 spawns/60 s, reviewer-measured).
        if (self._combined_fails >= 3
                and now < (self._combined_retry_at or 0.0)):
            if self._gpu_power_unsupported:
                return []  # r21-A: nothing useful to spawn
            status, out, _err = self._smi("power.draw")
            if status == "timeout":
                self._smi_backoff_until = now + self._SMI_EXTRAS_BACKOFF
                return []
            if status == "ok" and out:
                rows = self._parse_extras(out)
            else:
                self._smi_backoff_until = now + self._SMI_EXTRAS_BACKOFF
            return rows
        legacy = style == "legacy"
        fields = ("power.draw,clocks_throttle_reasons.active" if legacy
                  else "power.draw,clocks_event_reasons.active")
        status, out, err = self._smi(fields)
        if status == "timeout":
            self._smi_backoff_until = now + self._SMI_EXTRAS_BACKOFF
            return []
        if status == "ok":
            self._combined_fails = 0
            if style is None:
                self._smi_style = "legacy" if legacy else "modern"
            return self._parse_extras(out)
        # status == "error" (driver responsive; spelling wrong or driver busy):
        if style in ("modern", "legacy"):
            # r20-Q2a: count settled-spelling failures; after 3 in a row
            # degraded mode kicks in (above).
            self._combined_fails += 1
            if self._combined_fails >= 3:
                self._combined_retry_at = now + self._SMI_COMBINED_RETRY
        invalid = self._is_invalid_field(err)
        legacy_invalid = False  # r22: settle needs BOTH spellings invalid
        if style is None and not legacy:
            # undetermined: try the legacy spelling (< ~530 drivers) once
            status, out, _err = self._smi("power.draw,clocks_throttle_reasons.active")
            if status == "timeout":
                self._smi_backoff_until = now + self._SMI_EXTRAS_BACKOFF
                return []
            if status == "ok":
                self._smi_style = "legacy"
                self._combined_fails = 0
                return self._parse_extras(out)
            # r21-Q2: BOTH spellings failed (power may still work) — count
            # the discovery failure so path D degrades instead of spawning
            # 3x per cycle forever.
            legacy_invalid = self._is_invalid_field(_err)  # r22 settle gate
            self._combined_fails += 1
            if self._combined_fails >= 3:
                self._combined_retry_at = now + self._SMI_COMBINED_RETRY
        # combined spellings unusable: power alone...
        if not self._gpu_power_unsupported:
            status, out, _err = self._smi("power.draw")
            if status == "timeout":
                self._smi_backoff_until = now + self._SMI_EXTRAS_BACKOFF
                return []
            if status == "ok" and out:
                rows = self._parse_extras(out)
                if self._smi_style is None and invalid and legacy_invalid:
                    # settle ONLY when BOTH spellings came back invalid-field
                    # (r22, reviewer Q1: modern-invalid + legacy-busy used to
                    # settle on modern's evidence alone — a <530 driver with
                    # a busy legacy query at boot lost 10 min of throttle
                    # data until the reprobe; now: counted discovery fail).
                    self._smi_style = "power_only"
                    self._power_only_set_at = now
            else:
                # r19-Q1a: every query failed (driver mismatch etc.) — put
                # the error case on the same 30 s backoff
                self._smi_backoff_until = now + self._SMI_EXTRAS_BACKOFF
        else:
            # power known unsupported AND combined unusable: stop re-probing
            # every cycle too (r19-Q1a)
            self._smi_backoff_until = now + self._SMI_EXTRAS_BACKOFF
        return rows

    # ---- CPU temperature ----
    # Chain (investigated 2026-12-13, Ryzen 7 5700X3D desktop):
    #  1. Elevated sensor sidecar (sensor_sidecar.py, 127.0.0.1:8771) bridging
    #     AMD's Ryzen Master SDK — desktop Ryzen exposes NO OS-level temp API
    #     (no ACPI thermal zones, no root\wmi classes, no perf-counter
    #     instances; psutil exports nothing on Windows), and AMD's driver
    #     only answers elevated processes, hence the sidecar.
    #  2. psutil sensors (Linux/FreeBSD; some Windows laptops report here).
    #  3. None — correct when no source exists; the phone shows "n/a".
    @staticmethod
    def _cpu_temperature():
        t = _sensor_sidecar_temperature()
        if t is not None:
            return t
        try:
            for sensors in psutil.sensors_temperatures().values():
                for entry in sensors:
                    if entry.current is not None and entry.current > 0:
                        return round(entry.current, 1)
        except Exception:
            pass
        return None

    def _collect_processes(self):
        now = time.time()
        cores = max(1, psutil.cpu_count(logical=True) or 1)
        gpu_mem, gpu_util, vram = self._gpu_process_stats()  # all {} if absent
        entries = []
        seen = set()
        for p in psutil.process_iter(["pid", "name"]):
            pid = None
            try:
                pid = int(p.info["pid"])
                name = p.info["name"] or "?"
                if pid <= 0:
                    continue
                seen.add(pid)
                proc = self._proc_map.get(pid)
                if proc is None:
                    proc = psutil.Process(pid)
                    proc.cpu_percent(None)  # baseline tick -> 0 this round
                    self._proc_map[pid] = proc
                    cpu_raw = 0.0
                else:
                    cpu_raw = proc.cpu_percent(None)
                mem_mb = proc.memory_info().rss / 1e6
                # Task-Manager-style normalization: 100% = all cores busy.
                cpu = min(100.0, cpu_raw / cores)
                entries.append({
                    "pid": pid,
                    "name": name,
                    "cpuUsage": round(cpu, 1),
                    "memoryMB": round(mem_mb, 1),
                    "gpuMemoryMB": _round_gpu_mb(gpu_mem.get(pid)),
                    "vramMB": _round_gpu_mb(vram.get(pid, 0.0 if pid in gpu_mem else None)),
                    "gpuUtilPercent": _round_gpu_util(gpu_util.get(pid)),
                    "isSystem": pid <= 4 or name.lower() in SYSTEM_NAMES,
                })
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                if pid is not None:
                    self._proc_map.pop(pid, None)
                continue
        # prune dead pids
        self._proc_map = {pid: p for pid, p in self._proc_map.items() if pid in seen}

        cap = int(self.config.get("processListCap", 100))
        top = int(self.config.get("topPerMetric", 60))
        by_cpu = sorted(entries, key=lambda e: e["cpuUsage"], reverse=True)[:top]
        by_mem = sorted(entries, key=lambda e: e["memoryMB"], reverse=True)[:top]
        lists = [by_cpu, by_mem]
        if any(e.get("gpuMemoryMB") is not None for e in entries):
            lists.append(sorted(entries, key=_gpu_sort_key, reverse=True)[:top])
        if any(e.get("gpuUtilPercent") is not None for e in entries):
            lists.append(sorted(entries, key=_gpu_util_sort_key, reverse=True)[:top])
        union, ids = [], set()
        # Interleave active top lists round-robin up to cap so every active
        # metric keeps its top entries even when total processes > cap.
        for i in range(max((len(lst) for lst in lists), default=0)):
            for lst in lists:
                if i >= len(lst):
                    continue
                e = lst[i]
                if e["pid"] not in ids:
                    ids.add(e["pid"])
                    union.append(e)
                    if len(union) >= cap:
                        return union
        return union

    def _collect(self) -> dict:
        now = self._clock()
        elapsed = max(0.001, now - self._last_tick)
        self._last_tick = now

        cpu_pct = psutil.cpu_percent(interval=None)
        try:
            freq = psutil.cpu_freq()
            clock = round(freq.current, 1) if freq and freq.current else None
        except Exception:
            clock = None

        # Per-core deltas (power-user round): same convention as the
        # aggregate. Delta-based on (busy, total) seconds per logical
        # core; no baseline yet (or a core-count change) -> null for this
        # cycle, then re-baselined.
        per_core = None
        cur_pc = _cpu_times_per_core()
        if cur_pc:
            if len(cur_pc) == len(self._last_cpu_per_core):
                vals = []
                for (b1, t1), (b0, t0) in zip(cur_pc, self._last_cpu_per_core):
                    dt = t1 - t0
                    # r23-Q4: clamp to 0..100 like the aggregate — Windows
                    # per-CPU idle counters can step slightly backwards,
                    # giving -0.3 or 100.4 without the clamp.
                    vals.append(min(100.0, max(0.0, round(
                        (b1 - b0) / dt * 100.0, 1)))
                        if dt > 0 else 0.0)
                per_core = vals
            self._last_cpu_per_core = cur_pc

        mem = psutil.virtual_memory()
        swap_total, swap_free = _swap_counters()
        net = psutil.net_io_counters()
        disk = psutil.disk_io_counters()
        if net is not None and self._last_net is not None:
            net_dkb = max(0.0, (net.bytes_recv - self._last_net.bytes_recv) / elapsed / 1024.0)
            net_ukb = max(0.0, (net.bytes_sent - self._last_net.bytes_sent) / elapsed / 1024.0)
        else:
            net_dkb = net_ukb = 0.0
        if net is not None:
            self._last_net = net
        if disk is not None and self._last_disk is not None:
            d_r = max(0.0, (disk.read_bytes - self._last_disk.read_bytes) / elapsed / 1e6)
            d_w = max(0.0, (disk.write_bytes - self._last_disk.write_bytes) / elapsed / 1e6)
        else:
            d_r = d_w = 0.0
        if disk is not None:
            self._last_disk = disk

        try:
            du = psutil.disk_usage("C:\\")
            disk_used_gb, disk_total_gb = du.used / 1e9, du.total / 1e9
        except OSError:
            disk_used_gb = disk_total_gb = 0.0

        self._poll_gpu(self._clock())  # r25-B2: one clock domain (monotonic — extras compares against self._clock())

        return {
            # Snapshot shape version (PROTOCOL.md "Snapshot schema versioning"):
            # additive fields never bump it; removals, renames and semantic
            # changes do. Old clients ignore the field; new clients treat a
            # missing value as 1.
            "schema": 1,
            # RFC 3339 UTC with the Z designator, exactly as PROTOCOL.md documents
            # (kit clients parse this canonically; "+00:00" was the deviation).
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pcName": self._pc_name,
            "osVersion": self._os_version,
            "uptime": round(time.time() - psutil.boot_time(), 1),
            "cpu": {
                "usage": round(cpu_pct, 1),
                "temperature": self._cpu_temperature(),
                "clockSpeed": clock,
                "cores": psutil.cpu_count(logical=True) or 0,
                "perCore": per_core,
            },
            "gpu": self._gpu,    # the main GPU, for clients without "gpus"
            "gpus": self._gpus,
            "memory": {
                "usedGB": round((mem.total - mem.available) / 1e9, 2),
                "totalGB": round(mem.total / 1e9, 2),
                # power-user round: null when no pagefile/swap configured
                # (total 0) — same null-means-unavailable convention as
                # cpu.temperature (PROTOCOL.md).
                "swap": ({"usedGB": round(max(0.0, swap_total - swap_free) / 1e9, 2),
                          "totalGB": round(swap_total / 1e9, 2)}
                         if swap_total > 0 else None),
            },
            "disk": {
                "readMBs": round(d_r, 2),
                "writeMBs": round(d_w, 2),
                "usedGB": round(disk_used_gb, 1),
                "totalGB": round(disk_total_gb, 1),
            },
            "network": {
                "downloadKBs": round(net_dkb, 1),
                "uploadKBs": round(net_ukb, 1),
            },
            # power-user round: PSI is Linux-only; the Windows agent emits
            # null (PROTOCOL.md) — the null-means-unavailable convention.
            "pressure": None,
            "processes": self._collect_processes(),
        }

    def run(self):
        # Interval is validated EVERY tick: a bad config value must never kill
        # the sampler thread. A dead sampler means permanent 503s that the
        # supervisor cannot see (the process itself stays healthy).
        interval = float(DEFAULT_CONFIG["sampleIntervalSeconds"])
        fails = 0
        was_live = True  # quiet startup log; transitions get logged
        while True:
            tick_start = self._clock()
            # Adaptive cadence: live (client active) -> every interval;
            # idle (clients quiet) -> at most every idleUpdateSeconds.
            live = self._is_live()
            target = interval if live else self._cfg_num(
                "idleUpdateSeconds", 60.0, 5.0, 86400.0)
            if live is not was_live:
                log(f"sampler update mode: {'live' if live else 'idle'} "
                    f"(collect every {target:g}s)")
                was_live = live
            age = self._clock() - self._last_collect_mono
            collected = False
            try:
                raw = self.config.get("sampleIntervalSeconds", 1.0)
                if (isinstance(raw, (int, float)) and not isinstance(raw, bool)
                        and math.isfinite(float(raw))
                        and 0.1 <= float(raw) <= 60.0):
                    interval = float(raw)
                if self.snapshot is None or live or age >= target:
                    with self._collect_lock:
                        self.snapshot = self._collect()
                        self._last_collect_mono = self._clock()
                    collected = True
                    fails = 0
            except Exception as e:  # keep serving the last good snapshot
                fails += 1
                log(f"sampler error ({e})" + (f" x{fails}" if fails > 2 else ""))
                if fails > 5:
                    time.sleep(5)
                    continue
            # PERIOD discipline (PROTOCOL.md promises a ~1 Hz update rate):
            # _collect() itself costs 0.6-1.0 s on real hardware (nvidia-smi
            # poll + full process scan + temp sensors). Sleeping the full
            # interval AFTER a slow collect stretched the period to ~2 s.
            # Sleep only the remainder; if a collect outlives the interval
            # the loop simply runs back-to-back (period = collect time, the
            # best achievable at that interval). Pinned by
            # test_sampler_period.py.
            elapsed = self._clock() - tick_start
            if collected:
                remaining = target - elapsed
            else:
                # idle + fresh enough: skip; wake within 1 s to notice a
                # mode flip (or at the deadline to collect).
                remaining = min(1.0,
                                (self._last_collect_mono + target)
                                - self._clock())
            if not live:
                # cap idle sleeps at 2 s so a client arriving mid-sleep
                # flips the loop back to live cadence promptly
                remaining = min(remaining, 2.0)
            if remaining > 0.0:
                time.sleep(remaining)


# ---- Smart Alerts (PROTOCOL.md "Alert events") ----
# The limits are the app's own (SmartAlerts.swift). The PC checks too, because
# iOS decides when a closed app may.
HEAT_LIMIT = 80.0       # degrees C, for 2 minutes
MEMORY_LIMIT = 95.0     # %, for 2 minutes
CPU_LIMIT = 90.0        # %, for 10 minutes
FREE_DISK_LIMIT = 10.0  # % free on the system drive
ALERT_REPEAT_S = 600    # reported again this often while it lasts
# Not acked by the relay for this long = dropped. The others are repeated.
ALERT_KEEP_S = {"job": 6 * 3600, "restart": 24 * 3600}
JOB_MIN_S = 600       # shorter work is not a job
JOB_QUIET_S = 180     # this long quiet = over
JOB_LULL_S = 900      # this long without real load = over, even if not quiet
JOB_GAP_S = 120       # this long without a sample = unknown, start again
JOB_QUIET_PCT = 15.0


class _PartWatch:
    """The load of one part. A job starts when 10 minutes average `busy` % or
    more. It is over when 3 minutes average under 15 %, or under a third of
    what the job used: a PC with a video playing never gets near 0."""

    def __init__(self, busy: float):
        self.busy = busy
        self.reset()

    def reset(self) -> None:
        self.recent = deque()        # (t, pct), the last JOB_MIN_S
        self.start = self.end = None  # first and last busy sample of the job
        self._sum = self._n = 0
        self.usage = 0.0             # average from start to end

    def _mean(self, seconds: float):
        """None while the samples cover less than 80 % of `seconds`."""
        last = self.recent[-1][0]
        window = [(t, p) for t, p in self.recent if t >= last - seconds]
        if last - window[0][0] < seconds * 0.8:
            return None
        return sum(p for _, p in window) / len(window)

    def _add(self, t: float, pct: float) -> None:
        self._sum += pct
        self._n += 1
        if pct >= self.busy:
            self.end, self.usage = t, self._sum / self._n

    def step(self, t: float, pct):
        """Feed one sample. Returns (start, end, usage) when a job is over."""
        if pct is None:
            return None  # no reading is not idle
        if self.recent and not 0 < t - self.recent[-1][0] <= JOB_GAP_S:
            self.reset()
        self.recent.append((t, pct))
        while self.recent[0][0] < t - JOB_MIN_S:
            self.recent.popleft()
        if self.start is None:
            mean = self._mean(JOB_MIN_S)
            if mean is None or mean < self.busy:
                return None
            for at, p in self.recent:
                if self.start is None and p >= self.busy:
                    self.start = at
                if self.start is not None:
                    self._add(at, p)
        else:
            self._add(t, pct)
        quiet = self._mean(JOB_QUIET_S)
        if quiet is None or (quiet >= max(JOB_QUIET_PCT, self.usage / 3)
                             and t - self.end < JOB_LULL_S):
            return None
        job = (self.start, self.end, self.usage)
        self.reset()
        return job


class JobWatch:
    """Notices when a long GPU or CPU job (a render, a training run, a local
    LLM) has ended, from the 15 s history samples. A job that uses both is
    reported once, as the GPU's."""

    def __init__(self):
        self.gpu = _PartWatch(30.0)
        self.cpu = _PartWatch(50.0)  # a desktop in use keeps a CPU busier

    def feed(self, sample: dict):
        """One history sample. Returns a "job" event when a job is over."""
        t = _parse_rfc3339(sample.get("t", ""))
        if t is None:
            return None
        part, job = "gpu", self.gpu.step(t, sample.get("gpuUsage"))
        if job:
            self.cpu.reset()
        else:
            part, job = "cpu", self.cpu.step(t, sample.get("cpuUsage"))
            if self.gpu.start is not None:
                return None  # the GPU is still at it
        if not job:
            return None
        start, end, usage = job
        seconds = end - start + HISTORY_INTERVAL  # t is the END of its window
        if seconds < JOB_MIN_S:
            return None
        return {"event": "job", "at": _rfc3339(end), "part": part,
                "seconds": int(seconds), "usage": round(usage, 1)}


def _lasting(samples, key: str, seconds: float):
    """The average of `key` over the last `seconds`, or None when the samples
    don't cover that long: a spike is not an alert."""
    newest, values = None, []
    for s in reversed(samples):
        t = _parse_rfc3339(s["t"])
        newest = newest or t
        if t < newest - seconds:
            break
        if s.get(key) is not None:
            values.append((t, s[key]))
    if len(values) < 3 or newest - values[-1][0] < seconds * 0.8:
        return None
    return sum(v for _, v in values) / len(values)


def smart_alerts(samples, mem_total_gb: float, disk, processes) -> list:
    """The events for what is wrong right now. `disk` is (used, total) in GB,
    `processes` the snapshot's list."""
    at, found = samples[-1]["t"], []

    def add(event, **values):
        found.append({"event": event, "at": at, **values})

    hot = {}
    for key in ("cpuTemp", "gpuTemp"):
        value = _lasting(samples, key, 120)
        if value is not None and value > HEAT_LIMIT:
            hot[key] = round(value, 1)
    if hot:
        add("heat", **hot)
    used = _lasting(samples, "memUsedGB", 120)
    if used is not None and mem_total_gb > 0 and used / mem_total_gb * 100 >= MEMORY_LIMIT:
        top = max((p for p in processes if not p["isSystem"]),
                  key=lambda p: p["memoryMB"], default=None)
        add("memory", usedGB=round(used, 1), totalGB=round(mem_total_gb, 1),
            **({"app": top["name"], "appMB": top["memoryMB"]} if top else {}))
    cpu = _lasting(samples, "cpuUsage", 600)
    if cpu is not None and cpu >= CPU_LIMIT:
        top = max(processes, key=lambda p: p["cpuUsage"], default=None)
        add("cpu", **({"app": top["name"]} if top else {}))
    disk_used, disk_total = disk
    if 0 < disk_used <= disk_total:  # an unreadable drive is 0 of 0
        free = disk_total - disk_used
        if free / disk_total * 100 < FREE_DISK_LIMIT:
            add("disk", freeGB=round(free, 1), totalGB=round(disk_total, 1))
    return found


class HistoryRecorder(threading.Thread):
    """Dedicated 15 s-grid recorder with its OWN counter baselines.

    The spec's flagged trap: sharing the sampler's _last_* baselines would
    corrupt BOTH delta sets (each consumer advances the counters). This
    thread does a lightweight collect (no process walk) on the UTC 15 s
    grid; t is the END of each window. The first tick only establishes
    baselines and writes nothing — the agent never writes synthetic or
    interpolated samples, so downtime shows as a gap.

    Persistence: history-YYYYMMDD.jsonl (UTC day), compact separators,
    append+flush per line, fsync every HISTORY_FSYNC_EVERY lines and at
    shutdown. The in-memory deque (loaded at startup, capped at the
    retention) serves GET /history; JSONL is only for persistence.
    """

    def __init__(self, sampler, config: dict, agent_id: str, directory=None,
                 wall=None, mono=None):
        super().__init__(daemon=True, name="pulse-history")
        # Injectable clocks (amendment 11): tests drive wall + monotonic
        # together and never sleep 15 s. Defaults are the real clocks.
        self._wall = wall or time.time
        self._mono = mono or time.monotonic
        self.sampler = sampler
        self.config = config
        self.agent_id = agent_id
        self.enabled = bool(config.get("historyEnabled", True))
        hours = config.get("historyRetentionHours", 48)
        try:
            hours = min(max(int(hours), 1), 168)
        except (TypeError, ValueError):
            hours = 48
        self.retention_s = hours * 3600
        self.sample_cap = max(1, int(self.retention_s // HISTORY_INTERVAL))
        self.dir = directory if directory is not None else os.path.join(HERE, HISTORY_DIR_NAME)
        self.samples: deque = deque(maxlen=self.sample_cap)
        self.load_error = False
        self._lock = threading.Lock()
        self._last_cpu = None
        self._last_net = None         # {iface: (rx, tx)} — per-device (amendment 3)
        self._last_disk = None        # {dev: (read, write)} — per-device (amendment 3)
        self._last_grid = None        # grid boundary the baselines belong to
        self._last_t = None           # newest written/loaded t (epoch), monotonic guard
        self._last_collect_mono = None  # mono time of the last _collect_light call
        self._last_tick_mono = self._mono()  # liveness for /health history.stale
        self._lines_since_sync = 0
        self._last_written_path = None
        self._stopped = threading.Event()
        self._next_prune = self._wall() + 3600.0
        self._gpu_absent = False
        self._gpu_absent_at = 0.0  # r25-Q4: re-arm the absent latch every 600 s
        self._gpu_history_fields = None  # r25-Q2: remembered 5-field fallback
        self._clock_behind_logged = False  # round-7 P7: log once per episode
        self._tick_error = None            # last _tick_once failure (run logging)
        # Smart Alerts: called with every event, must not block (RelayClient.notify)
        self.on_event = None
        self._jobs = JobWatch()
        self._restart = None               # the "restart" event, until it is reported
        self._reported = {}                # event -> when (mono) it was last reported

    def _set_baselines(self, cpu, net_by, disk_by, grid, mono_now):
        """Advance EVERY baseline together (amendment 1): each skip path
        re-baselines, so the next measured window starts clean instead of
        spanning the skipped gap."""
        self._last_cpu = cpu
        self._last_net = net_by
        self._last_disk = disk_by
        self._last_grid = grid
        self._last_collect_mono = mono_now

    def is_stale(self) -> bool:
        """Amendment 6: /health reports history.stale when the newest tick
        is older than 3 x interval while enabled — a wedged recorder loop
        must not keep advertising healthy recording."""
        if not self.enabled:
            return False
        return (self._mono() - self._last_tick_mono) > 3 * HISTORY_INTERVAL

    # ---- persistence ----
    def _day_path(self, epoch: float) -> str:
        day = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y%m%d")
        return os.path.join(self.dir, f"history-{day}.jsonl")

    def _memorize_sample(self, sample: dict) -> str:
        """Serialise FIRST with allow_nan=False (amendment 4), then append
        to the deque. Caller holds self._lock. One NaN token makes the
        app's whole page fail to decode, so a non-finite value must never
        enter the deque or the file — the raise lands in the tick guard
        and the tick is honestly lost."""
        line = json.dumps(sample, separators=(",", ":"), allow_nan=False)
        self.samples.append(sample)
        return line

    def _persist_sample(self, sample: dict, line: str) -> None:
        """File I/O for one sample — NO lock held (round-7 pointer 6): a
        slow disk or fsync must never stall the /history readers. Only the
        recorder thread calls this, so the fsync counters need no lock."""
        epoch = _parse_rfc3339(sample.get("t", ""))
        path = self._day_path(epoch if epoch is not None else self._wall())
        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
                f.flush()
                self._lines_since_sync += 1
                self._last_written_path = path
                if self._lines_since_sync >= HISTORY_FSYNC_EVERY:
                    os.fsync(f.fileno())
                    self._lines_since_sync = 0
        except OSError as e:
            log(f"history: append failed ({e}); sample stays in memory only")

    def _write_sample(self, sample: dict) -> None:
        """One-call form (tests + direct callers): memorise under the
        caller's lock, then persist. run() calls the two phases separately
        so disk I/O happens OUTSIDE the reader lock (round-7 pointer 6)."""
        self._persist_sample(sample, self._memorize_sample(sample))

    def _iter_day_files(self):
        """(path, day_epoch) for every history day file, oldest first.
        Foreign files in the directory are left alone."""
        try:
            names = sorted(os.listdir(self.dir))
        except OSError:
            return
        for name in names:
            if not (name.startswith("history-") and name.endswith(".jsonl")):
                continue
            day = name[len("history-"):-len(".jsonl")]
            try:
                day_epoch = datetime.strptime(day, "%Y%m%d").replace(
                    tzinfo=timezone.utc).timestamp()
            except ValueError:
                continue
            yield os.path.join(self.dir, name), day_epoch

    def _load_existing(self) -> None:
        """Fill the deque from day files inside the retention window and
        delete whole day files older than it. Torn tails (a line not
        ending in a newline) and unparseable lines are skipped — a crash
        mid-append must never poison the store."""
        now = self._wall()
        cutoff = now - self.retention_s
        # Amendment 2: a bad RTC before NTP can leave future-dated samples
        # in the store. Without quarantining them the monotonic rule would
        # block EVERY write until the wall clock catches up (hours).
        future_horizon = now + 3600
        future_dropped = 0
        repaired = 0  # day files rewritten after dropped lines (pointer 3)
        loaded = []  # (t, sample) pairs awaiting the locked extend
        try:
            os.listdir(self.dir)
        except FileNotFoundError:
            return
        except OSError as e:
            self.load_error = True
            log(f"history: store unreadable ({e}); /history answers 503")
            return
        for path, day_epoch in self._iter_day_files():
            if day_epoch + 86400 < cutoff:
                try:
                    os.remove(path)
                    log(f"history: pruned {os.path.basename(path)} (older than retention)")
                except OSError:
                    pass
                continue
            if day_epoch > future_horizon:
                # Whole day file starts > 1 h in the future: quarantine it
                # (*.future) instead of loading it — and instead of letting
                # it poison the monotonic guard.
                try:
                    os.replace(path, path + ".future")
                    log(f"history: discarding future samples "
                        f"({os.path.basename(path)} quarantined as *.future)")
                except OSError:
                    pass
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw_lines = f.readlines()
            except OSError:
                log(f"history: could not read {os.path.basename(path)}; "
                    "skipping it")
                continue
            kept = []  # (t, sample) surviving every filter, in FILE order
            bad_drops = 0  # corruption/future drops — a rewrite reason
            for line in raw_lines:
                if not line.endswith("\n"):
                    bad_drops += 1
                    continue  # torn tail — repaired away below
                try:
                    sample = json.loads(line, parse_constant=_reject_constant)
                except ValueError:
                    bad_drops += 1
                    continue
                if not isinstance(sample, dict):
                    bad_drops += 1
                    continue
                t = _parse_rfc3339(sample.get("t", ""))
                if t is None:
                    bad_drops += 1
                    continue
                if t <= cutoff:
                    # Expired: filtered on every load and read — NOT a
                    # rewrite reason (round-8 LOW: a straddling day file
                    # would otherwise be rewritten on every startup).
                    continue
                if t > future_horizon:
                    future_dropped += 1  # amendment 2, line level
                    bad_drops += 1
                    continue
                kept.append((t, sample))
            # Round-7 pointer 3: dropped lines must NOT stay in the file —
            # new appends land behind them, and once the clock passes a
            # dropped future timestamp the monotonic load guard discards
            # every real line after it (hours of loss). Sort survivors by
            # t (out-of-order lines heal in memory too) and rewrite the
            # file atomically whenever the kept set differs from the read
            # set or the order was wrong.
            file_order = [t for (t, _) in kept]
            kept.sort(key=lambda k: k[0])  # stable
            out_of_order = file_order != [t for (t, _) in kept]
            if bad_drops or out_of_order:
                tmp = path + ".tmp"
                try:
                    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                        for (_, sample) in kept:
                            f.write(json.dumps(sample, separators=(",", ":"),
                                               allow_nan=False) + "\n")
                        f.flush()
                        os.fsync(f.fileno())  # durable BEFORE the swap
                    os.replace(tmp, path)
                    repaired += 1
                    try:  # best effort: make the rename itself durable
                        dfd = os.open(self.dir, os.O_RDONLY)
                        try:
                            os.fsync(dfd)
                        finally:
                            os.close(dfd)
                    except OSError:
                        pass
                except (OSError, ValueError):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    log(f"history: could not repair {os.path.basename(path)}; "
                        "stale lines stay (re-filtered on every load)")
            for (t, sample) in kept:
                loaded.append((t, sample))  # locked extend happens below
        # Round-8 LOW: extend the deque UNDER the lock in one go — the
        # HTTP server is already serving during the boot load, and
        # list(deque) in /history can raise "deque mutated during
        # iteration" against per-sample appends.
        if loaded:
            with self._lock:
                for (t, sample) in loaded:
                    if self._last_t is not None and t <= self._last_t:
                        continue  # the monotonic guard applies to loads too
                    self.samples.append(sample)
                    self._last_t = t
        if future_dropped:
            log(f"history: discarding future samples "
                f"({future_dropped} lines beyond now + 1h)")
        if repaired:
            log(f"history: repaired {repaired} day file(s) — dropped or "
                "out-of-order lines removed so later loads cannot lose "
                "real samples")

    def _prune(self) -> None:
        """Hourly (and at startup, via _load_existing): drop day files
        wholly older than the retention, and deque entries that aged out."""
        cutoff = self._wall() - self.retention_s
        for path, day_epoch in list(self._iter_day_files()):
            if day_epoch + 86400 < cutoff:
                try:
                    os.remove(path)
                    log(f"history: pruned {os.path.basename(path)} (older than retention)")
                except OSError:
                    pass
        # Round-8 LOW: leftover repair temps (crash between write and
        # replace) and quarantined *.future files are never touched
        # otherwise — drop them once older than the retention window.
        try:
            for name in os.listdir(self.dir):
                if name.endswith(".tmp") or name.endswith(".future"):
                    fpath = os.path.join(self.dir, name)
                    try:
                        if (self._wall() - os.path.getmtime(fpath)
                                > self.retention_s):
                            os.remove(fpath)
                            log(f"history: pruned {name}")
                    except OSError:
                        pass
        except OSError:
            pass
        with self._lock:
            while self.samples:
                t = _parse_rfc3339(self.samples[0].get("t", ""))
                if t is None or t > cutoff:
                    break
                self.samples.popleft()

    def stop(self) -> None:
        """Signal the loop and fsync anything not yet durable (best effort;
        SIGKILL leaves the last few lines to the torn-tail readers)."""
        self._stopped.set()
        if self._lines_since_sync and self._last_written_path:
            try:
                fd = os.open(self._last_written_path, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                self._lines_since_sync = 0
            except OSError:
                pass

    # ---- GPUs (spec: reuse the sampler's poll when <15 s old, else poll) ----
    def _gpu_snapshot(self):
        """Every GPU, the main one first; [] when there is none."""
        sam = self.sampler
        # r25-B2: _last_gpu_poll is SAMPLER-CLOCK (monotonic) — the
        # freshness check must read the same domain.
        if sam._gpus and (sam._clock()
                - getattr(sam, "_last_gpu_poll", 0.0)) < HISTORY_INTERVAL:
            return sam._gpus
        return self._nvidia_snapshot() + sam._dx.read()[0]

    def _nvidia_snapshot(self):
        """The recorder's own nvidia-smi poll: every NVIDIA GPU."""
        if self._gpu_absent:
            # r25-Q4: re-arm every 600 s — a driver installed mid-session
            # must reach history too (matches the sampler resolver's
            # negative-cache recheck window; a permanent latch would keep
            # history null forever while the sampler recovers).
            if time.monotonic() - self._gpu_absent_at < 600.0:
                return []
            self._gpu_absent = False
        # r23-B1: shared bounded spawn shape (same wedge latch as the
        # sampler) — the history thread must not wedge either.
        # r25-Q2: the recorder's OWN fallback also carries power.draw —
        # valid on every driver (unsupported cards print [N/A], not an
        # invalid-field error), so idle-mode rows get gpuPowerW with no
        # extra spawns. A driver rejecting the 6th field falls back to
        # 5 fields and remembers that.
        fields = self._gpu_history_fields or _GPU_HISTORY_FIELDS
        status, out, _err = _gpu_spawn(fields, _GPU_MAIN_TIMEOUT,
                                       getattr(self.sampler, "_clock", None))
        if status == "ok":
            return [gpu for gpu in _parse_nvidia_rows(out) if gpu is not None]
        if (status == "error" and _err
                and "not a valid field" in _err
                and self._gpu_history_fields is None):
            # r25-Q2 safety net: driver rejects power.draw — 5 fields
            # and remember it (never re-probe every tick).
            self._gpu_history_fields = _GPU_QUERY_FIELDS
        elif _resolve_nvidia_smi() is None:
            # nvidia-smi not found at all: stop spawning every tick.
            self._gpu_absent = True
            self._gpu_absent_at = time.monotonic()
            log("history: nvidia-smi not found; no NVIDIA GPU is recorded")
        return []

    # ---- one grid tick ----
    def _collect_light(self, now=None):
        """The sample for the 15 s grid boundary at `now` (wall + mono
        injectable — amendment 11), or None when the tick only establishes
        baselines, wakes twice on one boundary, or a guard skips. Window
        averages come from THIS recorder's own PER-DEVICE counter baselines
        (never the sampler's), divided by the MEASURED monotonic elapsed
        time (amendment 1: a suspend gap writes nothing and re-baselines —
        a 6-hour sleep must never be stored as one 15 s average). A device
        whose counters went backwards nulls its field for this window
        (amendment 3 — never clamp to 0). Non-finite values become null
        (amendment 4). Temps/memory/VRAM are instant readings at the tick."""
        now = self._wall() if now is None else now
        mono_now = self._mono()
        grid = int(now // HISTORY_INTERVAL) * HISTORY_INTERVAL
        cpu = _cpu_times()
        net_by = _net_counters_by_dev()
        disk_by = _disk_counters_by_dev()
        if self._last_cpu is None or self._last_grid is None:
            self._set_baselines(cpu, net_by, disk_by, grid, mono_now)
            return None  # first tick: baselines only, nothing written
        if grid == self._last_grid:
            return None  # double wake on one boundary — never rewrite t
        if grid < self._last_grid:
            # Clock stepped backwards: skip AND re-baseline, so the
            # recovery tick measures from here instead of spanning the
            # backwards step with deltas from before it.
            if not self._clock_behind_logged:   # round-7 pointer 7
                log("history: clock behind last sample; tick skipped")
                self._clock_behind_logged = True
            self._set_baselines(cpu, net_by, disk_by, grid, mono_now)
            return None
        wall_jump = grid - self._last_grid
        if wall_jump > 2 * HISTORY_INTERVAL:
            # Round-7 pointer 2: CLOCK_MONOTONIC STOPS during suspend on
            # Linux, so the measured-mono gap guard below never fires on a
            # real sleep (elapsed looks like ~15 s after a 6 h suspend).
            # The WALL grid jump catches suspends and forward clock steps
            # on every platform: write nothing, re-baseline, let the gap
            # show in the timeline.
            log(f"history: wall-clock jump of {wall_jump:.0f}s (> 2 "
                "intervals; suspend or clock step); tick skipped, "
                "re-baselined")
            self._set_baselines(cpu, net_by, disk_by, grid, mono_now)
            return None
        mono_elapsed = mono_now - self._last_collect_mono
        if mono_elapsed <= 0:
            return None  # same instant twice — nothing measurable
        if mono_elapsed > 2 * HISTORY_INTERVAL:
            # Amendment 1: suspend / stalled thread. Never store a
            # multi-hour delta as one 15 s average: write nothing,
            # re-baseline, and let the gap show in the timeline.
            log(f"history: gap of {mono_elapsed:.0f}s (> 2 intervals); "
                "tick skipped, re-baselined")
            self._set_baselines(cpu, net_by, disk_by, grid, mono_now)
            return None
        prev_cpu, prev_net, prev_disk = self._last_cpu, self._last_net, self._last_disk
        self._set_baselines(cpu, net_by, disk_by, grid, mono_now)
        # CPU: aggregate counters — a backwards step nulls the field.
        if cpu is None or prev_cpu is None:
            cpu_pct = None
        elif cpu[0] < prev_cpu[0] or cpu[1] < prev_cpu[1]:
            cpu_pct = None  # counter reset — null, never clamp (amendment 3)
        else:
            dbusy = cpu[0] - prev_cpu[0]
            dtotal = cpu[1] - prev_cpu[1]
            cpu_pct = (dbusy / dtotal * 100.0) if dtotal > 0 else None
        # Net + disk: per-device deltas; a reset nulls that direction only.
        rx, rx_reset = _dev_delta(prev_net, net_by, 0)
        tx, tx_reset = _dev_delta(prev_net, net_by, 1)
        dr, dr_reset = _dev_delta(prev_disk, disk_by, 0)
        dw, dw_reset = _dev_delta(prev_disk, disk_by, 1)
        mem_total, mem_avail = _mem_counters()
        swap_total, swap_free = _swap_counters()
        gpus = self._gpu_snapshot()
        gpu = gpus[0] if gpus else None
        # Monotonic writes (spec): never write t <= last t. A clock that
        # went backwards skips the tick and says so in the log.
        if self._last_t is not None and grid <= self._last_t:
            if not self._clock_behind_logged:   # round-7 pointer 7
                log("history: clock behind last sample; tick skipped")
                self._clock_behind_logged = True
            return None
        self._last_t = grid
        self._clock_behind_logged = False  # clock caught up; episode over
        down = None if (rx_reset or rx is None) else \
            _round_or_none(rx / mono_elapsed / 1024.0, 1)
        up = None if (tx_reset or tx is None) else \
            _round_or_none(tx / mono_elapsed / 1024.0, 1)
        d_r = None if (dr_reset or dr is None) else \
            _round_or_none(dr / mono_elapsed / 1e6, 2)
        d_w = None if (dw_reset or dw is None) else \
            _round_or_none(dw / mono_elapsed / 1e6, 2)
        return {
            "t": _rfc3339(grid),
            "cpuUsage": _round_or_none(cpu_pct, 1),
            "cpuTemp": _finite_or_none(_cpu_temperature()),
            # Usage and temperature: the highest across all GPUs, so a job on
            # the second card shows (and heat on any card counts). Memory and
            # power stay the main GPU's.
            "gpuUsage": _round_or_none(max(
                (g["usage"] for g in gpus), default=None), 1),
            "gpuTemp": _round_or_none(max(
                (g["temperature"] for g in gpus
                 if g["temperature"] is not None), default=None), 1),
            "gpuMemUsedGB": _finite_or_none(gpu["memoryUsedGB"]) if gpu else None,
            # power-user round: the snapshot's gpu.powerW (tolerant
            # power.draw parsing) now feeds this key; null when the GPU is
            # absent or power.draw is unsupported. The spec makes every
            # history key nullable (HISTORY schema unchanged: the key
            # already existed, it was simply always null).
            # r25-Q2: a stale sampler GPU falls back to the recorder's own
            # dict, which carries power.draw from its OWN 6-field query —
            # gpuPowerW stays null only when power is truly unavailable
            # ([N/A] / garbage / no GPU).
            "gpuPowerW": _finite_or_none(gpu.get("powerW")) if gpu else None,
            "memUsedGB": _round_or_none((mem_total - mem_avail) / 1e9, 2),
            "swapUsedGB": _round_or_none(max(0.0, swap_total - swap_free) / 1e9, 2),
            "downKBs": down,
            "upKBs": up,
            "diskReadMBs": d_r,
            "diskWriteMBs": d_w,
        }

    def _tick_once(self) -> bool:
        """One grid tick: collect, memorise under the lock, persist OUTSIDE
        it (round-7 pointer 6 — a slow disk must never stall /history
        readers). Liveness is stamped only after a tick COMPLETES without
        an exception (pointer 4: a recorder throwing every tick must go
        stale instead of advertising healthy recording). Returns True on
        success; the exception (if any) lands in self._tick_error."""
        try:
            sample = self._collect_light()
            if sample is not None:
                with self._lock:
                    line = self._memorize_sample(sample)
                self._persist_sample(sample, line)
                self._watch(sample)
            self._last_tick_mono = self._mono()  # completed-tick stamp
            return True
        except Exception as e:  # the recorder thread must survive any tick
            self._tick_error = e
            return False

    # ---- Smart Alerts ----
    def _watch(self, sample: dict) -> None:
        """Report what this sample means (PROTOCOL.md "Alert events")."""
        try:
            events = [self._jobs.feed(sample)]
            if self.on_event is None:
                return
            snap = self.sampler.snapshot if self.sampler.snapshot_age() < 120 else None
            events += [self._restart] + smart_alerts(
                self.samples, _mem_counters()[0] / 1e9,
                (snap["disk"]["usedGB"], snap["disk"]["totalGB"]) if snap else (0, 0),
                snap["processes"] if snap else [])
            self._restart = None
            for event in filter(None, events):
                kind, now = event["event"], self._mono()
                last = self._reported.get(kind)
                if kind == "job" or last is None or now - last >= ALERT_REPEAT_S:
                    self._reported[kind] = now
                    if kind == "job" or last is None or now - last > 2 * ALERT_REPEAT_S:
                        log(f"alert: {json.dumps(event)}")  # a repeat isn't news
                    self.on_event(event)
        except Exception as e:  # an alert must never stop the recording
            log(f"alert check failed ({e})")

    def _power_asked_path(self) -> str:
        return os.path.join(self.dir, "power-asked")

    def note_power(self, action: str) -> None:
        """A restart that was asked for in the app is not an unexpected one."""
        try:
            if action == "cancel":
                os.remove(self._power_asked_path())
            else:
                with open(self._power_asked_path(), "w"):
                    pass  # its time is what counts
        except OSError:
            pass

    def _boot_time(self) -> float:
        return psutil.boot_time()

    def _find_restart(self):
        """The event for a PC that was still recording shortly before it
        started. Off overnight is not a restart."""
        boot = self._boot_time()
        if self._last_t is None or not boot - 600 < self._last_t < boot:
            return None
        try:
            if abs(os.path.getmtime(self._power_asked_path()) - boot) < 1800:
                return None
        except OSError:
            pass
        return {"event": "restart", "at": _rfc3339(boot)}

    def run(self):
        if not self.enabled:
            return
        self._load_existing()
        try:
            for sample in self.samples:
                self._jobs.feed(sample)  # a job from before an agent restart goes on
            self._restart = self._find_restart()
        except Exception as e:  # a damaged file must never stop the recording
            log(f"alert check failed ({e})")
        log(f"history: recording every {HISTORY_INTERVAL}s (retention "
            f"{self.retention_s // 3600}h, {len(self.samples)} samples loaded)")
        fails = 0
        next_grid = None
        while not self._stopped.is_set():
            now = self._wall()
            # Round-8 BLOCKER fix: KEEP the grid target across loop
            # passes. Recomputing it from the fresh `now` on every wake
            # moves the target to the NEXT boundary the moment one is
            # crossed, so the loop waited forever and _tick_once was
            # never reached (the recorder wrote nothing). Re-anchor only
            # on the first pass, or when the clock stepped back by more
            # than one interval.
            if next_grid is None or next_grid - now > HISTORY_INTERVAL:
                next_grid = (int(now // HISTORY_INTERVAL) + 1) * HISTORY_INTERVAL
            rem = next_grid - now
            if rem > 0:
                # Round-7 pointer 5: wait in slices but NEVER fall through
                # to a collect before the grid point — the first sample
                # covers a full window, not a part-window.
                if self._stopped.wait(min(rem, 5.0)):
                    break  # shutdown while waiting for the boundary
                continue
            if self._tick_once():
                fails = 0
            else:
                fails += 1
                log(f"history tick failed ({self._tick_error})"
                    + (f" x{fails}" if fails > 2 else ""))
                if fails > 5:
                    self._stopped.wait(5)  # interruptible backoff (round-8 LOW)
            next_grid = None  # re-anchor from the post-tick time
            if self._wall() >= self._next_prune:
                self._next_prune = self._wall() + 3600.0
                try:
                    self._prune()
                except Exception as e:
                    log(f"history prune failed ({e})")
        self.stop()  # idempotent: shutdown fsync


def _history_response(rec, pc_name: str, query: str, now=None):
    """GET /history logic, socket-free — tests drive it directly. Returns
    (status, payload). Query params, every one optional: since (EXCLUSIVE
    RFC 3339 Z), limit (1..2000, default 1000), cursor (opaque base64url
    of the last returned t; cursor+since together is a 400)."""
    if rec is None or not rec.enabled:
        return 404, {"error": "history is disabled"}
    if rec.load_error:
        return 503, {"error": "history store unreadable"}
    params = parse_qs(query or "", keep_blank_values=True)
    if "cursor" in params and "since" in params:
        return 400, {"error": "cursor and since are mutually exclusive"}
    since_e = None
    if "since" in params:
        since_e = _parse_rfc3339(params["since"][0].strip())
        if since_e is None:
            return 400, {"error": "since must be RFC 3339 UTC ending in Z (optional fractional seconds)"}
    limit = HISTORY_DEFAULT_LIMIT
    if "limit" in params:
        try:
            limit = int(params["limit"][0].strip())
        except ValueError:
            return 400, {"error": "limit must be an integer"}
        if not 1 <= limit <= HISTORY_MAX_LIMIT:
            return 400, {"error": f"limit must be 1..{HISTORY_MAX_LIMIT}"}
    now = time.time() if now is None else now
    cutoff = now - rec.retention_s
    with rec._lock:
        samples_snapshot = list(rec.samples)
    cutoff_iso = _rfc3339(math.floor(cutoff)) if cutoff >= 0 else None
    retained = []
    for sample in samples_snapshot:
        ts = sample.get("t", "")
        if (cutoff_iso is not None and isinstance(ts, str)
                and len(ts) == 20 and ts[10] == "T" and ts[19] == "Z"
                and ts >= "1970-01-01T00:00:00Z"):
            if ts <= cutoff_iso:
                continue
            retained.append((ts, sample))
        else:
            t = _parse_rfc3339(ts)
            if t is None or t <= cutoff:
                continue
            retained.append((t, sample))
    if "cursor" in params:
        raw_cursor = params["cursor"][0].strip()
        try:
            pad = "=" * (-len(raw_cursor) % 4)
            decoded = base64.urlsafe_b64decode(raw_cursor + pad).decode("utf-8")
        except ValueError:
            return 400, {"error": "cursor is not a valid opaque cursor"}
        cursor_t = _parse_rfc3339(decoded)
        if cursor_t is None:
            return 400, {"error": "cursor is not a valid opaque cursor"}
        since_e = cursor_t  # a cursor IS a since: exclusive, same semantics
    if since_e is None:
        page = retained
    else:
        since_iso = _rfc3339(math.floor(since_e)) if since_e >= 0 else None
        page = []
        for tk, s in retained:
            if isinstance(tk, str) and since_iso is not None:
                if tk > since_iso:
                    page.append((tk, s))
            else:
                t = _parse_rfc3339(tk) if isinstance(tk, str) else tk
                if t is not None and t > since_e:
                    page.append((tk, s))
    out = [s for (_, s) in page[:limit]]
    next_cursor = None
    if len(page) > limit and out:
        next_cursor = base64.urlsafe_b64encode(
            out[-1]["t"].encode("utf-8")).decode("ascii").rstrip("=")
    oldest = retained[0][1]["t"] if retained else None
    return 200, {
        "schema": HISTORY_SCHEMA,
        "agentId": rec.agent_id,
        "pcName": pc_name,
        "intervalSeconds": HISTORY_INTERVAL,
        "retentionSeconds": rec.retention_s,
        "oldest": oldest,
        "samples": out,
        "nextCursor": next_cursor,
    }


SAMPLER_WATCHDOG_INTERVAL = 15.0  # seconds between sampler liveness checks


def sampler_watchdog(is_alive, restart, sleep=time.sleep, interval=15.0,
                     stop_check=None):
    """Restart the sampler thread if it ever dies — defence in depth. The
    sampler loop is already crash-proof, but an unforeseen thread death would
    otherwise mean permanent 503s while the process looks healthy to the
    supervisor. Injectable sleep/stop_check so unit tests can drive it.
    Never raises: a failed restart is logged and retried next tick."""
    while True:
        if stop_check is not None and stop_check():
            return
        sleep(interval)
        if not is_alive():
            log("sampler thread died — restarting")
            try:
                restart()
            except Exception as e:
                log(f"sampler restart failed ({e}); will retry next tick")


class Handler(BaseHTTPRequestHandler):
    server_version = "PulseAgent/1"
    protocol_version = "HTTP/1.1"
    timeout = 30          # slow-client protection: idle socket timeout per request
    MAX_BODY = 65536      # cap request body size

    # ---- helpers ----
    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # Client (e.g. the iPhone app) went away mid-response, or a
            # stalled socket timed out on the write — neither is an error
            # worth a traceback (which would be invisible under pythonw).
            self.close_connection = True

    def _client_ip(self) -> str:
        try:
            return self.client_address[0]
        except Exception:
            return "?"

    def _local_endpoint(self):
        """Return (normalized_local_ip, local_port) of the accepted socket."""
        try:
            sockname = self.connection.getsockname()
            local_ip = normalize_pair_ip(sockname[0])
            local_port = int(sockname[1])
            if local_ip and local_port > 0:
                return local_ip, local_port
        except Exception:
            pass
        try:
            addr = self.server.server_address
            return normalize_pair_ip(addr[0]), int(addr[1])
        except Exception:
            return "", 0

    def _hdr_all(self, name: str) -> list:
        """Every value of a request header as a list. HTTP/0.9 requests get a
        plain dict for self.headers (Python 3.14 stdlib: 'headers are not
        expected at all'), which has no get_all() — treat those as empty."""
        getter = getattr(self.headers, "get_all", None)
        if getter is None:
            return []
        return getter(name) or []

    def _te_unsafe(self) -> bool:
        """True if the request announces a Transfer-Encoding this handler
        cannot honour (anything other than absent/identity). Checked on EVERY
        verb: an announced-but-unread body desyncs the keep-alive connection
        (request-smuggling class), and chunked decoding is out of scope.
        Duplicate/comma-joined headers are all inspected — any non-identity
        coding anywhere in the list refuses the request."""
        for value in self._hdr_all("Transfer-Encoding"):
            for piece in value.split(","):
                piece = piece.strip().lower()
                if piece and piece != "identity":
                    return True
        return False

    def _content_length(self) -> int:
        """Resolve the request body length per RFC 9110 §8.6.

        Returns the byte count: absent -> 0, negative -> clamped to 0 (legacy
        behaviour, pinned by adversarial test #7). Raises MalformedContentLength
        when the extent is not one unambiguous value: an unparseable or empty
        token, or MULTIPLE Content-Length field values that disagree (a classic
        request-smuggling vector — .get() would silently trust the first).
        Duplicate headers carrying the SAME value, and the comma-joined
        identical form, are accepted as one length."""
        values = self._hdr_all("Content-Length")
        if not values:
            return 0
        parts = []
        for value in values:
            for piece in value.split(","):
                piece = piece.strip()
                if not piece:
                    raise MalformedContentLength() from None
                try:
                    parts.append(int(piece))
                except ValueError:
                    raise MalformedContentLength() from None
        if len(set(parts)) > 1:
            # Disagreeing values: the real extent is ambiguous -> framing error.
            raise MalformedContentLength() from None
        return parts[0] if parts[0] > 0 else 0

    def _body_pending(self) -> bool:
        """True if the request announces a body this handler will not read
        (Content-Length present and nonzero, unparseable, or ambiguous). Any
        response that leaves such a body unread MUST close the connection:
        the leftover bytes would otherwise be parsed as the next request on a
        keep-alive connection — a framing desync (self-smuggling class)."""
        try:
            return self._content_length() > 0
        except MalformedContentLength:
            return True

    def _authorized(self) -> bool:
        # compare_digest on str rejects non-ASCII; a crafted header must 401,
        # not crash — so compare utf-8 bytes on both sides. OWS around the
        # field value is not part of it (RFC 9110 §5.5): strip leading and
        # trailing whitespace so a sloppily formatted client still auths.
        # (Stripping cannot weaken the check — a forgery would still need the
        # exact token bytes in the middle.)
        self._auth_device_id = None
        raw = (self.headers.get("X-Pulse-Token") or "").strip()
        sent = raw.encode("utf-8", "surrogatepass")
        expected = str(self.server.config["token"]).encode("utf-8")
        if hmac.compare_digest(sent, expected):
            return True
        paired = getattr(self.server, "paired_devices", None)
        if paired is not None and raw:
            via_relay = bool(self._hdr_all(_VIA_RELAY_HDR))
            ip = None if via_relay else self._client_ip()
            if ip == "?":
                ip = None
            dev_id = paired.match_id(raw, ip=ip)
            if dev_id is not None:
                self._auth_device_id = dev_id
                return True
        return False

    def _view_authorized(self) -> bool:
        """True for the browser page's key. It only ever opens the two routes
        that read: do_GET asks for it there, and do_POST never does."""
        sent = (self.headers.get(_VIEW_KEY_HDR) or "").strip().encode("utf-8", "surrogateescape")
        if not sent or not self.server.config.get("webViewer", True):
            return False
        key = _view_key()
        return key is not None and hmac.compare_digest(sent, key.encode("utf-8"))

    def _view_page(self) -> None:
        body, csp = _VIEW_PAGE_BYTES, _VIEW_PAGE_CSP
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")  # an updated agent brings its own page
            self.send_header("Content-Security-Policy", csp)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def _reject_unauthorized(self):
        log(f"AUDIT 401 unauthorized {self.command} "
            f"{self.path.split('?', 1)[0]} from {self._client_ip()}")
        if self._body_pending():
            # Announced body stays unread (auth runs before body parsing) ->
            # close, or the leftover bytes desync the keep-alive connection.
            self.close_connection = True
        return self._send(401, {"error": "unauthorized"})

    def _send_err(self, code: int, msg: str, pair: bool = False) -> None:
        if pair:
            return self._send(code, {"ok": False, "error": msg})
        return self._send(code, {"error": msg})

    def _agent_id(self) -> str:
        aid = getattr(self.server, "agent_id", None)
        if isinstance(aid, str) and aid:
            return aid
        rec = getattr(self.server, "history", None)
        if rec is not None and isinstance(getattr(rec, "agent_id", None), str) and rec.agent_id:
            return rec.agent_id
        relay = getattr(self.server, "relay", None)
        if relay is not None and isinstance(getattr(relay, "agent_id", None), str) and relay.agent_id:
            return relay.agent_id
        return _load_agent_id()

    _BODY_ABORTED = object()

    def _read_json(self, pair_error: bool = False):
        """Consume and parse the request body. Returns the parsed JSON value,
        or _BODY_ABORTED when the body was oversized/timed out — in that case a
        413/408 has already been sent and the connection must be closed (caller
        should just return). Uses a distinct sentinel rather than None so JSON
        `null` is rejected as non-object (400) instead of silently hanging.
        Raises MalformedBody when the body is not parseable JSON (caller: 400)."""
        # Raises MalformedContentLength on unparseable or ambiguous (duplicate
        # headers, different values) framing — caller: 400 + close.
        length = self._content_length()
        if length > self.MAX_BODY:
            # Drain is unsafe (unbounded); close instead so keep-alive can't be
            # desynced by leftover body bytes.
            self.close_connection = True
            self._send_err(413, "body too large", pair_error)
            return self._BODY_ABORTED
        try:
            raw = self.rfile.read(length)
        except OSError:  # socket.timeout/TimeoutError: stalled or truncated body
            # Flaky-Wi-Fi client sent fewer bytes than Content-Length and went
            # quiet. Answer 408 and close — never let the handler die on an
            # uncaught exception (stderr is a null device under pythonw).
            self.close_connection = True
            try:
                self._send_err(408, "request timeout", pair_error)
            except OSError:
                pass
            return self._BODY_ABORTED
        try:
            return json.loads(raw or b"{}")
        except (ValueError, RecursionError):
            # Malformed JSON is bad input, not an empty object: PROTOCOL.md
            # promises a uniform 400 on every route. RecursionError is caught
            # too: deeply nested bodies (arrays nest at 2 bytes/level, so the
            # ~17k-level scanner limit is reachable well under MAX_BODY) blow
            # the parser stack — bad input, not a crash. The body was fully
            # consumed per Content-Length, so the connection stays clean for
            # keep-alive (unlike the 413/408 paths, which must close).
            raise MalformedBody() from None

    def log_message(self, fmt, *args):  # quiet default access log
        pass

    # ---- routes ----
    def do_GET(self):
        # Framing checks FIRST (mirror do_POST): Transfer-Encoding is never
        # supported, and a GET never reads a body — announce one and the
        # connection must close, or leftover bytes desync the keep-alive
        # stream (self-smuggling class).
        path, _, query = self.path.partition("?")
        is_pair = path in ("/pair/discover", "/pair/devices")
        if self._te_unsafe():
            self.close_connection = True
            return self._send_err(400, "transfer-encoding not supported", is_pair)
        try:
            length = self._content_length()
        except MalformedContentLength:
            # Unparseable/ambiguous framing: uniform 400 + close (same family
            # as the POST path), never a normal route answer.
            self.close_connection = True
            return self._send_err(400, "invalid content-length", is_pair)
        if length > 0:
            self.close_connection = True
        if path == "/pair/discover":
            return self._pair_discover()
        if path == "/pair/devices":
            return self._pair_devices()
        if path == "/health":
            payload = {
                "ok": True, "version": 1,
                "pcName": self.server.sampler._pc_name,
            }
            rec = getattr(self.server, "history", None)
            if rec is not None:
                # Additive identity advertisement (PROTOCOL.md /history):
                # the app keys its per-PC history store by agentId. The
                # features/history keys appear only when recording is on —
                # their absence is the app's cue to never call /history.
                payload["agentId"] = rec.agent_id
                if rec.enabled:
                    payload["features"] = ["history"]
                    payload["history"] = {
                        "schema": HISTORY_SCHEMA,
                        "intervalSeconds": HISTORY_INTERVAL,
                        "retentionSeconds": rec.retention_s,
                        # Amendment 6: true when the newest tick is older
                        # than 3 x interval — recording must not look
                        # healthy once it has stalled.
                        "stale": rec.is_stale(),
                    }
            relay = getattr(self.server, "relay", None)
            if relay is not None:
                if "features" in payload and relay.takes_alerts:
                    payload["features"].append("alertEvents")
                # Additive relay advertisement (PROTOCOL.md): the key is
                # present only when relayEnabled — its absence is the
                # client's cue that relay is off.
                payload["relay"] = {"connected": relay.is_connected()}
                ent = relay.entitlement()
                if ent is not None:
                    # Additive: last Premium state the relay pushed (display
                    # only — the relay enforces, the agent never gates).
                    payload["relay"]["premium"] = dict(ent)
            return self._send(200, payload)
        if self.server.config.get("webViewer", True):
            if path == "/":
                return self._view_page()  # holds no readings, so it needs no key
            if path in _BROWSER_ICONS:  # browsers ask by themselves: not worth an audit line
                return self._send(404, {"error": "not found"})
        if not self._authorized() and not (path in _VIEW_ROUTES and self._view_authorized()):
            return self._reject_unauthorized()
        if path == "/snapshot":
            return self._snapshot(query)
        if path == "/history":
            return self._history(query)
        return self._send(404, {"error": "not found"})

    def _snapshot(self, query: str):
        """GET /snapshot — optional ?sort=cpu|memory|gpu|gpu_util
        (case-insensitive).

        Activity + freshness contract (PROTOCOL.md 'Update rate'): any
        authenticated data/control request marks the agent live; the FIRST
        /snapshot after an idle period pulls a synchronous on-demand collect
        (under _collect_lock, ~1 s) so a reopened app sees fresh data instead
        of a snapshot up to idleUpdateSeconds old.
        """
        sam = self.server.sampler
        was_idle = not sam._is_live()
        sam.note_activity()
        sort = None
        if query:
            values = parse_qs(query, keep_blank_values=True).get("sort")
            if values is not None:
                sort = values[0].strip().lower()
                if sort not in ("cpu", "memory", "gpu", "gpu_util"):
                    return self._send(
                        400, {"error": "sort must be cpu, memory, gpu or gpu_util"})
        snap = sam.snapshot
        if snap is None:
            return self._send(503, {"error": "snapshot not ready yet"})
        if was_idle and sam.snapshot_age() > 2.0:
            try:
                sam.collect_now()
                snap = sam.snapshot
            except Exception as e:
                log(f"on-demand refresh failed ({e}); serving last good snapshot")
                snap = sam.snapshot
        if sort is None:
            return self._send(200, snap)
        procs = list(snap.get("processes") or [])
        if sort == "gpu":
            procs.sort(key=_gpu_sort_key, reverse=True)
        elif sort == "gpu_util":
            procs.sort(key=_gpu_util_sort_key, reverse=True)
        elif sort == "memory":
            procs.sort(key=lambda e: e.get("memoryMB") or 0.0, reverse=True)
        else:
            procs.sort(key=lambda e: e.get("cpuUsage") or 0.0, reverse=True)
        cap = int(self.server.config.get("processListCap", 100))
        payload = dict(snap)
        payload["processes"] = procs[:cap]
        return self._send(200, payload)

    def _history(self, query: str):
        """GET /history — retained samples. The logic lives in the
        module-level _history_response so tests can drive it without a
        socket; this only adapts it to the wire. An authenticated data
        request marks the agent live, same contract as /snapshot."""
        rec = getattr(self.server, "history", None)
        if rec is None:
            return self._send(404, {"error": "not found"})
        self.server.sampler.note_activity()
        code, payload = _history_response(rec, self.server.sampler._pc_name, query)
        return self._send(code, payload)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        is_pair = path in ("/pair", "/pair/start", "/pair/revoke")
        # Unsafe request framing FIRST, before auth: a chunked (or otherwise
        # unknown) body left unread would desync the keep-alive connection —
        # the classic request-smuggling vector. Refuse uniformly (no route
        # info leaks to unauthenticated clients) and close the connection.
        # _te_unsafe() inspects EVERY TE header (duplicates/comma-joined).
        if self._te_unsafe():
            self.close_connection = True
            return self._send_err(400, "transfer-encoding not supported", is_pair)
        if is_pair:
            return self._handle_pair_post(path)
        if not self._authorized():
            return self._reject_unauthorized()
        # An authenticated control request means a client is active: keep
        # the agent in live update mode (same contract as /snapshot).
        self.server.sampler.note_activity()
        try:
            body = self._read_json()
        except MalformedContentLength:
            # Framing error: real body extent unknown -> 400 + close, so no
            # leftover bytes can desync the connection.
            self.close_connection = True
            return self._send(400, {"error": "invalid content-length"})
        except MalformedBody:
            # Uniform bad-input answer BEFORE routing (no route info leaks,
            # matches PROTOCOL.md). Body was consumed -> keep-alive stays valid.
            return self._send(400, {"error": "malformed JSON"})
        if body is self._BODY_ABORTED:  # oversized/stalled: 413/408 already sent, connection closing
            return
        if not isinstance(body, dict):
            return self._send(400, {"error": "body must be a JSON object"})

        if path == "/processes/kill":
            return self._kill(body)
        if path == "/power":
            return self._power(body)
        if path == "/relay/device-token":
            return self._relay_device_token(body)
        if path == "/view-link":
            return self._view_link(body)
        return self._send(404, {"error": "not found"})

    def _pair_discover(self):
        """GET /pair/discover (unauthenticated, LAN-only, no note_activity).
        Never exposes the active pairing code; exposes pairNonce only while active."""
        if self._hdr_all(_VIA_RELAY_HDR):
            return self._send(403, {"ok": False, "error": "pairing is LAN-only"})
        sam = getattr(self.server, "sampler", None)
        pc_name = sam._pc_name if sam is not None else socket.gethostname()
        session = getattr(self.server, "pairing_session", None)
        if session is not None:
            pairing, expires_in, pair_nonce = session.status()
        else:
            pairing, expires_in, pair_nonce = False, 0, None
        payload = {
            "ok": True,
            "version": 1,
            "pcName": pc_name,
            "agentId": self._agent_id(),
            "pairing": bool(pairing),
            "expiresIn": int(expires_in),
        }
        if pairing and isinstance(pair_nonce, str):
            payload["pairNonce"] = pair_nonce
        return self._send(200, payload)

    def _handle_pair_post(self, path: str):
        """POST /pair and POST /pair/start: framing + JSON first, then relay
        403 guard. All /pair* errors carry ok:false and error."""
        try:
            body = self._read_json(pair_error=True)
        except MalformedContentLength:
            self.close_connection = True
            return self._send(400, {"ok": False, "error": "invalid content-length"})
        except MalformedBody:
            return self._send(400, {"ok": False, "error": "malformed JSON"})
        if body is self._BODY_ABORTED:  # 413 or 408 already sent, connection closing
            return
        if not isinstance(body, dict):
            return self._send(400, {"ok": False, "error": "body must be a JSON object"})
        if self._hdr_all(_VIA_RELAY_HDR):
            return self._send(403, {"ok": False, "error": "pairing is LAN-only"})
        if path == "/pair/start":
            return self._pair_start()
        if path == "/pair/revoke":
            return self._pair_revoke(body)
        return self._pair_redeem(body)

    def _pair_devices(self):
        """GET /pair/devices: loopback-only, authenticated via X-Pulse-Token.
        Returns public paired-device metadata (never token hashes) without
        calling note_activity()."""
        if self._hdr_all(_VIA_RELAY_HDR):
            return self._send(403, {"ok": False, "error": "pairing is LAN-only"})
        ip = self._client_ip()
        if not _is_loopback_ip(ip):
            log(f"AUDIT 403 non-loopback GET /pair/devices from {ip}")
            return self._send(403, {"ok": False, "error": "loopback only"})
        if not self._authorized():
            log(f"AUDIT 401 unauthorized GET /pair/devices from {ip}")
            return self._send(401, {"ok": False, "error": "unauthorized"})
        paired = getattr(self.server, "paired_devices", None)
        if paired is None:
            return self._send(503, {"ok": False, "error": "pairing unavailable"})
        return self._send(200, {"ok": True, "devices": paired.list()})

    def _pair_revoke(self, body: dict):
        """POST /pair/revoke: loopback-only, authenticated via X-Pulse-Token.
        Revokes a paired device by id in memory and on disk, best-effort revokes
        any recorded relay device tokens, and rotates view_key.json if present."""
        ip = self._client_ip()
        if not _is_loopback_ip(ip):
            log(f"AUDIT 403 non-loopback POST /pair/revoke from {ip}")
            return self._send(403, {"ok": False, "error": "loopback only"})
        if not self._authorized():
            log(f"AUDIT 401 unauthorized POST /pair/revoke from {ip}")
            return self._send(401, {"ok": False, "error": "unauthorized"})
        raw_id = body.get("id")
        device_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not device_id or len(device_id) > 128:
            return self._send(400, {"ok": False, "error": "invalid device id"})
        paired = getattr(self.server, "paired_devices", None)
        if paired is None:
            return self._send(503, {"ok": False, "error": "pairing unavailable"})
        removed = paired.pop(device_id)
        if removed is None:
            return self._send(404, {"ok": False, "error": "device not found"})

        relay_revoked = False
        relay_token_ids = removed.get("relayDeviceTokenIds") or []
        cfg = getattr(self.server, "config", None) or {}
        if relay_token_ids:
            if cfg.get("relayEnabled") and _relay_secret() is not None:
                all_ok = True
                for tid in relay_token_ids:
                    try:
                        try:
                            ok_r, detail = relay_revoke_device_token(
                                cfg, tid, timeout=PAIR_RELAY_REVOKE_TIMEOUT,
                                agent_id=self._agent_id(),
                            )
                        except TypeError:
                            ok_r, detail = relay_revoke_device_token(cfg, tid)
                    except Exception as e:
                        ok_r, detail = False, type(e).__name__
                    if not ok_r:
                        all_ok = False
                        log(f"relay revoke failed for deviceTokenId={tid} "
                            f"(clientId={device_id}): {detail}")
                relay_revoked = all_ok
            else:
                log(f"relay revoke skipped for clientId={device_id} "
                    f"(relay disabled or unregistered; tokenIds={relay_token_ids})")

        view_link_invalidated = False
        if _view_key() is not None:
            try:
                make_view_key(renew=True)
                view_link_invalidated = True
            except OSError as e:
                log(f"view key rotation failed on revoke (clientId={device_id}): "
                    f"{type(e).__name__}")

        log(f"AUDIT PAIR revoke id={device_id} relayRevoked={relay_revoked} "
            f"viewLinkInvalidated={view_link_invalidated} from {ip}")
        return self._send(200, {
            "ok": True,
            "id": device_id,
            "relayRevoked": relay_revoked,
            "viewLinkInvalidated": view_link_invalidated,
        })

    def _pair_start(self):
        """POST /pair/start: loopback-only, authenticated via X-Pulse-Token."""
        ip = self._client_ip()
        if not _is_loopback_ip(ip):
            log(f"AUDIT 403 non-loopback POST /pair/start from {ip}")
            return self._send(403, {"ok": False, "error": "loopback only"})
        if not self._authorized():
            log(f"AUDIT 401 unauthorized POST /pair/start from {ip}")
            return self._send(401, {"ok": False, "error": "unauthorized"})
        session = getattr(self.server, "pairing_session", None)
        if session is None:
            return self._send(503, {"ok": False, "error": "pairing unavailable"})
        code, expires_in = session.start()
        log(f"AUDIT PAIR session started ({expires_in}s) from {ip}")
        return self._send(200, {"ok": True, "code": code, "expiresIn": expires_in})

    def _pair_redeem(self, body: dict):
        """POST /pair (unauthenticated, LAN-only): verify host-bound PBKDF2
        pairing proof and mint a 64-hex scoped token."""
        if "code" in body:
            return self._send(400, {"ok": False, "error": "host-bound pairing proof required"})
        label = _normalize_pair_label(body.get("label"))
        if label is None:
            return self._send(400, {"ok": False, "error": "invalid pairing proof format"})
        proof = body.get("proof")
        nonce = body.get("nonce")
        session = getattr(self.server, "pairing_session", None)
        paired = getattr(self.server, "paired_devices", None)
        if session is None:
            if (not isinstance(proof, str) or not _HEX64_LOWER_RE.fullmatch(proof)
                    or not isinstance(nonce, str) or not _HEX32_LOWER_RE.fullmatch(nonce)):
                return self._send(400, {"ok": False, "error": "invalid pairing proof format"})
            return self._send(503, {"ok": False, "error": "pairing unavailable"})
        ip = self._client_ip()
        local_ip, local_port = self._local_endpoint()
        status, res = session.verify_proof(
            proof, nonce, local_ip, local_port, client_ip=ip
        )
        if status != 200:
            return self._send(status, res)
        if paired is None:
            return self._send(503, {"ok": False, "error": "pairing unavailable"})
        token = secrets.token_hex(32)
        client_id = str(uuid.uuid4())
        paired.add(token, label=label, ip="" if ip == "?" else ip, device_id=client_id)
        log(f"AUDIT PAIR ok clientId={client_id} label={label!r} from {ip}")
        sam = getattr(self.server, "sampler", None)
        pc_name = sam._pc_name if sam is not None else socket.gethostname()
        resp = {
            "ok": True,
            "version": 1,
            "token": token,
            "clientId": client_id,
            "pcName": pc_name,
            "agentId": self._agent_id(),
        }
        # Best-effort inline relay deviceToken mint (~3 s timeout, non-fatal).
        cfg = self.server.config
        relay = getattr(self.server, "relay", None)
        if cfg.get("relayEnabled") and relay is not None:
            m_status, m_res = _mint_relay_device_token(
                cfg, relay, label, timeout=PAIR_RELAY_MINT_TIMEOUT,
                agent_id=self._agent_id(),
            )
            if m_status == 200 and m_res.get("relayUrl") and m_res.get("deviceToken"):
                resp["relayUrl"] = m_res["relayUrl"]
                resp["deviceToken"] = m_res["deviceToken"]
                tid = m_res.get("deviceTokenId")
                if type(tid) is int and tid > 0:
                    paired.add_relay_device_token_id(client_id, tid)
                log(f"AUDIT relay device token minted id={tid} label={label!r} from {ip}")
            elif m_status != 409:
                log(f"pair: inline relay deviceToken mint failed ({m_res.get('error', m_status)}); continuing LAN-only")
        return self._send(200, resp)

    def _view_link(self, body: dict):
        """POST /view-link — the key for the browser page's link (PROTOCOL.md
        "Browser page"). {"renew": true} replaces it, which ends every link
        handed out before. LAN only, like the page itself."""
        if self._hdr_all(_VIA_RELAY_HDR):
            return self._send(403, {"error": "the browser page is LAN-only"})
        if not self.server.config.get("webViewer", True):
            return self._send(409, {"error": "the browser page is turned off on this PC"})
        renew = body.get("renew") is True
        try:
            key = make_view_key(renew)
        except OSError as e:
            return self._send(503, {"error": f"could not save the view key ({e.strerror or e})"})
        log(f"AUDIT VIEW-LINK {'renewed' if renew else 'shown'} from {self._client_ip()}")
        return self._send(200, {"key": key})

    def _relay_device_token(self, body: dict):
        """POST /relay/device-token (LAN only): mint a relay deviceToken for a
        phone that already holds the LAN token, so a LAN-paired phone gets
        remote access without re-pairing (PROTOCOL.md). Same relay call as
        --relay-pair. Refused when the request came through the relay tunnel:
        RelayClient stamps every replayed frame with _VIA_RELAY_HDR, and frame
        headers can't set it (only _RELAY_HDRS are forwarded)."""
        if self._hdr_all(_VIA_RELAY_HDR):
            return self._send(403, {"error": "relay pairing is LAN-only"})
        name = body.get("name") if "name" in body else body.get("label")
        label = "".join(ch for ch in name if ch.isprintable()).strip()[:64] \
            if isinstance(name, str) else ""
        label = label or "Phone"
        status, res = _mint_relay_device_token(
            self.server.config, getattr(self.server, "relay", None), label,
            agent_id=self._agent_id(),
        )
        if status != 200:
            return self._send(status, res)
        tid = res.get("deviceTokenId")
        dev_id = getattr(self, "_auth_device_id", None)
        paired = getattr(self.server, "paired_devices", None)
        if dev_id is not None and paired is not None and type(tid) is int and tid > 0:
            paired.add_relay_device_token_id(dev_id, tid)
        log(f"AUDIT relay device token minted id={tid} label={label!r} from {self._client_ip()}")
        return self._send(200, res)

    def _kill(self, body: dict):
        cfg = self.server.config
        if not cfg.get("enableKill", True):
            return self._send(403, {"error": "kill is disabled in config"})
        pid = body.get("pid")
        if not isinstance(pid, int) or pid <= 4:
            return self._send(400, {"error": "invalid pid"})
        if pid == os.getpid():
            log(f"AUDIT KILL self-refused pid={pid} from {self._client_ip()}")
            return self._send(403, {"error": "cannot kill the agent itself"})
        # Check-and-kill is serialized (see _kill_lock above); the HTTP
        # response is sent OUTSIDE the lock so a slow client can never hold
        # it. Returns (status, payload).
        with _kill_lock:
            status, payload = self._kill_locked(pid)
        return self._send(status, payload)

    def _kill_locked(self, pid: int):
        """Critical section of _kill — MUST be called with _kill_lock held.

        Returns (status, payload). Guards against the concurrent-kill race:
        TerminateProcess on an already-dead process succeeds silently while
        any handle to it is open, so without the _recent_kills registry two
        simultaneous kills of one pid would BOTH answer 200.
        """
        # Prune expired duplicate-kill guards.
        now_mono = time.monotonic()
        for stale in [p for p, (_, dl) in _recent_kills.items() if now_mono >= dl]:
            del _recent_kills[stale]
        try:
            proc = psutil.Process(pid)
            name = proc.name()
        except psutil.NoSuchProcess:
            return 404, {"error": "no such process"}
        except psutil.AccessDenied:
            return 403, {"error": "access denied"}
        # Duplicate-kill guard: a process we killed moments ago can still be
        # enumerable by psutil while handles to it are open, and killing it
        # again would "succeed" -> a second bogus 200. Same create_time as
        # our recorded kill (or unreadable) => already gone => 404. A pid the
        # OS reused for a DIFFERENT process (different create_time) stays
        # killable.
        prev = _recent_kills.get(pid)
        if prev is not None:
            try:
                cur_ct = proc.create_time()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                cur_ct = None
            if cur_ct is None or abs(cur_ct - prev[0]) < 1e-6:
                return 404, {"error": "no such process"}
        # Never kill our own supervision chain: the supervisor process itself
        # (matched by script name in the cmdline) or the direct parent (the
        # agent normally runs as the supervisor's child). A buggy client must
        # not be able to defeat auto-restart by targeting the wrong pid.
        protected = pid == os.getppid()
        if not protected:
            try:
                cl = proc.cmdline() or []
                protected = any("supervise_agent.py" in c for c in cl)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                protected = False
        if protected:
            log(f"AUDIT KILL DENIED (supervision chain): pid={pid} name={name} from {self._client_ip()}")
            return 403, {"error": "the agent's supervisor is protected"}
        if name.lower() in KILL_DENYLIST:
            log(f"AUDIT KILL DENIED (denylist): pid={pid} name={name} from {self._client_ip()}")
            return 403, {"error": f"{name} is a protected system process"}
        try:
            killed_ct = proc.create_time()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            killed_ct = None
        try:
            proc.kill()
            if killed_ct is not None:
                _recent_kills[pid] = (killed_ct, now_mono + _RECENT_KILL_TTL)
            log(f"AUDIT KILL ok: pid={pid} name={name} from {self._client_ip()}")
            return 200, {"ok": True, "killed": {"pid": pid, "name": name}}
        except psutil.NoSuchProcess:
            return 404, {"error": "no such process"}
        except psutil.AccessDenied:
            return 403, {"error": "access denied"}

    def _power(self, body: dict):
        cfg = self.server.config
        if not cfg.get("enablePower", True):
            return self._send(403, {"error": "power actions are disabled in config"})
        action = body.get("action")
        if action not in ("shutdown", "restart", "cancel"):
            return self._send(400, {"error": "action must be shutdown|restart|cancel"})
        history = getattr(self.server, "history", None)
        if history is not None:
            history.note_power(action)
        delay = int(cfg.get("powerDelaySeconds", 10))
        exe = _system32("shutdown.exe")
        if action == "cancel":
            args = [exe, "/a"]
        elif action == "shutdown":
            args = [exe, "/s", "/t", str(delay)]
        else:
            args = [exe, "/r", "/t", str(delay)]
        try:
            # errors="replace": localized Windows prints in the OEM codepage,
            # which the default (ANSI) decoder can reject.
            res = subprocess.run(args, capture_output=True, text=True,
                                 errors="replace", timeout=10,
                                 creationflags=CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            return self._send(500, {"error": f"power command failed: {e}"})
        log(f"AUDIT POWER {action} from {self._client_ip()}: "
            f"rc={res.returncode} {(res.stderr or '').strip()}")
        if res.returncode != 0:
            # e.g. 'cancel' with nothing pending (rc 1116) — report, don't crash
            return self._send(200, {"ok": False, "action": action,
                                    "returncode": res.returncode,
                                    "detail": (res.stderr or res.stdout or "").strip()})
        return self._send(200, {"ok": True, "action": action,
                                "delaySeconds": delay if action != "cancel" else 0})


class PulseServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that routes request-handling errors to agent.log.

    socketserver's default handle_error prints a full traceback to stderr —
    a null device under pythonw, so benign client disconnects (probe/garbage
    connections closing mid-response) and real handler bugs are equally
    invisible. Here: connection-level hiccups get one log line; anything
    else gets the full traceback in agent.log (log rotation caps growth).
    """

    allow_reuse_address = False  # r22-d: Windows port-hijack guard

    def server_bind(self):
        # SO_EXCLUSIVEADDRUSE (Windows-only constant): a second process
        # binding the same port FAILS even with SO_REUSEADDR set — the
        # classic Windows hijack pitfall. allow_reuse_address stays False
        # so socketserver never sets SO_REUSEADDR (the two conflict).
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        ip = client_address[0] if client_address else "?"
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError, TimeoutError)):
            log(f"connection closed early by {ip} ({type(exc).__name__})")
        else:
            import traceback
            log(f"handler error from {ip}: {exc!r}\n{traceback.format_exc()}")


# ---- LAN discovery (mDNS / DNS-SD, RFC 6762 + 6763) ------------------------
# Announces this agent as _coregauge._tcp so the phone app lists it by itself.
# Hand-rolled because the agent ships without pip dependencies, and kept in this
# file because that is what installs and self-update replace. It shares UDP 5353
# with the system's own responder (avahi / Windows DNS client).
_MDNS_ADDR = ("224.0.0.251", 5353)
_MDNS_SERVICE = ("_coregauge", "_tcp", "local")
_MDNS_META = ("_services", "_dns-sd", "_udp", "local")  # "which services exist?"
_DNS_A, _DNS_PTR, _DNS_TXT, _DNS_SRV, _DNS_ANY = 1, 12, 16, 33, 255


def _dns_name(labels) -> bytes:
    out = b""
    for label in labels:
        raw = label.encode("utf-8")[:63].decode("utf-8", "ignore").encode("utf-8")
        out += bytes([len(raw)]) + raw
    return out + b"\0"


def _dns_read_name(data: bytes, off: int):
    """(lower-cased labels, offset after the name); follows compression."""
    labels, end = [], None
    for _ in range(128):  # bounds pointer loops
        n = data[off]
        if n >= 0xC0:
            end = off + 2 if end is None else end
            off = ((n & 0x3F) << 8) | data[off + 1]
        elif n == 0:
            return tuple(labels), (off + 1 if end is None else end)
        else:
            labels.append(data[off + 1:off + 1 + n].decode("utf-8", "replace").lower())
            off += 1 + n
    raise ValueError("bad DNS name")


def _dns_parse(data: bytes):
    """(id, is_response, [(name, type, wants_unicast)], [(name, type, srv_target)])."""
    qid, flags, nq, na, _ns, _ar = struct.unpack_from(">6H", data)
    off, questions, answers = 12, [], []
    for _ in range(nq):
        name, off = _dns_read_name(data, off)
        qtype, qclass = struct.unpack_from(">2H", data, off)
        off += 4
        questions.append((name, qtype, bool(qclass & 0x8000)))
    for _ in range(na):
        name, off = _dns_read_name(data, off)
        rtype, _cls, _ttl, size = struct.unpack_from(">2HIH", data, off)
        off += 10
        target = _dns_read_name(data, off + 6)[0] if rtype == _DNS_SRV else None
        answers.append((name, rtype, target))
        off += size
    return qid, bool(flags & 0x8000), questions, answers


def _lan_interfaces():
    """[(IPv4, netmask)] of the LAN interfaces that are up."""
    stats = psutil.net_if_stats()
    out = []
    for name, addrs in psutil.net_if_addrs().items():
        if name in stats and not stats[name].isup:
            continue
        for a in addrs:
            if (a.family == socket.AF_INET and a.netmask
                    and a.netmask != "255.255.255.255"
                    and not a.address.startswith(("127.", "169.254."))):
                out.append((a.address, a.netmask))
    return out


class Discovery(threading.Thread):
    """Answers mDNS queries for this agent on every LAN interface.

    One socket per interface, so each network is told the address that works
    there. Never raises: without discovery the QR code and IP address still do.
    """

    RESCAN_SECONDS = 10.0   # notice Wi-Fi / cable / address changes
    PROBE_SECONDS = 0.75    # listen for a same-named PC before announcing

    def __init__(self, name, port, agent_id, bind_host="0.0.0.0", interfaces=None):
        super().__init__(daemon=True, name="coregauge-discovery")
        self.instance = name or "CoreGauge"
        self.port = port
        self.tag = agent_id.replace("-", "")[:8] or "agent"
        self.host = (f"coregauge-{self.tag}", "local")  # ours alone: never clashes
        self._bind_host = bind_host
        self._interfaces = interfaces or _lan_interfaces
        self._socks = {}  # (ip, netmask) -> socket
        self._halt = threading.Event()
        self._warned = False

    # -- records ----------------------------------------------------------
    def _service(self):
        return (self.instance,) + _MDNS_SERVICE

    def _records(self, ip):
        """[(name, type, unique, ttl, rdata)] as seen from interface `ip`."""
        svc = self._service()
        return [
            (_MDNS_SERVICE, _DNS_PTR, False, 4500, _dns_name(svc)),
            (_MDNS_META, _DNS_PTR, False, 4500, _dns_name(_MDNS_SERVICE)),
            (svc, _DNS_SRV, True, 120, struct.pack(">3H", 0, 0, self.port) + _dns_name(self.host)),
            (svc, _DNS_TXT, True, 4500, b"\0"),
            (self.host, _DNS_A, True, 120, socket.inet_aton(ip)),
        ]

    def _packet(self, records, extra=(), qid=0, question=b"", ttl=None):
        """One response. `question` set = reply to a plain (non-mDNS) resolver,
        which wants its question echoed, short TTLs and no cache-flush bit."""
        out = struct.pack(">6H", qid, 0x8400, 1 if question else 0,
                          len(records), 0, len(extra)) + question
        for name, rtype, unique, rttl, rdata in list(records) + list(extra):
            if ttl is not None:
                rttl = ttl
            elif question:
                rttl = min(rttl, 10)
            cls = 0x8001 if unique and not question else 1
            out += _dns_name(name) + struct.pack(">2HIH", rtype, cls, rttl, len(rdata)) + rdata
        return out

    def _answer(self, sock, ip, data, src):
        qid, is_response, questions, answers = _dns_parse(data)
        ours = tuple(x.lower() for x in self._service())
        if is_response:
            # Another PC with the same name: tell the two apart by agent id.
            if any(name == ours and rtype == _DNS_SRV and target != self.host
                   for name, rtype, target in answers):
                if not self.instance.endswith(f"({self.tag[:4]})"):
                    if not self._probing:
                        self._announce(ttl=0)  # withdraw the shared name
                    self.instance = f"{self.instance[:50]} ({self.tag[:4]})"
                    if not self._probing:
                        self._announce()
            return
        if self._probing:
            return
        records = self._records(ip)
        hits = [r for r in records
                if any(name == tuple(x.lower() for x in r[0]) and qtype in (r[1], _DNS_ANY)
                       for name, qtype, _u in questions)]
        if not hits:
            return
        extra = [r for r in records[2:] if r not in hits] if hits != records[-1:] else []
        if src[1] != _MDNS_ADDR[1]:
            name, qtype, _u = questions[0]
            echo = _dns_name(name) + struct.pack(">2H", qtype, 1)
            sock.sendto(self._packet(hits, extra, qid, echo), src)
        elif all(u for _n, _t, u in questions):
            sock.sendto(self._packet(hits, extra), src)
        else:
            sock.sendto(self._packet(hits, extra), _MDNS_ADDR)

    # -- sockets ----------------------------------------------------------
    def _send_all(self, make):
        for (ip, _mask), sock in list(self._socks.items()):
            try:
                sock.sendto(make(ip), _MDNS_ADDR)
            except OSError:
                pass  # interface going away: the next rescan drops it

    def _announce(self, ttl=None):
        self._send_all(lambda ip: self._packet(self._records(ip), ttl=ttl))

    def _probe(self):
        q = (struct.pack(">6H", 0, 0, 1, 0, 0, 0) + _dns_name(self._service())
             + struct.pack(">2H", _DNS_ANY, 1))
        self._send_all(lambda ip: q)

    @staticmethod
    def _open(ip):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            if sys.platform.startswith("linux"):
                sock.setsockopt(socket.IPPROTO_IP, 49, 0)  # IP_MULTICAST_ALL off
            sock.bind(("", _MDNS_ADDR[1]))
            me = socket.inet_aton(ip)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                            socket.inet_aton(_MDNS_ADDR[0]) + me)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, me)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.setblocking(False)
            return sock
        except OSError:
            sock.close()
            raise

    def _rescan(self):
        """Match sockets to the current interfaces; True when one was added."""
        try:
            want = {(ip, mask) for ip, mask in self._interfaces()
                    if self._bind_host in ("0.0.0.0", "::", "", ip)}
        except (OSError, ValueError):
            return False
        for key in set(self._socks) - want:
            self._socks.pop(key).close()
        added = False
        for key in want - set(self._socks):
            try:
                self._socks[key] = self._open(key[0])
                added = True
            except OSError as e:
                if not self._warned:
                    self._warned = True
                    log(f"discovery: cannot announce on {key[0]} ({e}) — "
                        "pair with the QR code or IP address instead")
        return added

    @staticmethod
    def _same_lan(src_ip, ip, mask):
        a, b, m = (int.from_bytes(socket.inet_aton(x), "big") for x in (src_ip, ip, mask))
        return a & m == b & m

    def run(self):
        self._probing = False
        next_scan = announce_at = repeat_at = 0.0
        while not self._halt.is_set():
            now = time.monotonic()
            if now >= next_scan:
                next_scan = now + self.RESCAN_SECONDS
                if self._rescan():
                    self._probing, announce_at = True, now + self.PROBE_SECONDS
                    self._probe()
            if self._probing and now >= announce_at:
                self._probing, repeat_at = False, now + 1.0
                self._announce()
            if repeat_at and now >= repeat_at:
                repeat_at = 0.0
                self._announce()  # RFC 6762 8.3: twice, in case one got lost
            if not self._socks:
                self._halt.wait(1.0)
                continue
            try:
                ready = select.select(list(self._socks.values()), [], [], 0.25)[0]
            except (OSError, ValueError):
                next_scan = 0.0
                self._halt.wait(0.25)
                continue
            for (ip, mask), sock in list(self._socks.items()):
                if sock not in ready:
                    continue
                try:
                    data, src = sock.recvfrom(9000)
                    if self._same_lan(src[0], ip, mask):  # never answer off-link
                        self._answer(sock, ip, data, src)
                except (OSError, ValueError, IndexError, struct.error):
                    continue  # malformed packet, or the interface went away
        self._announce(ttl=0)  # goodbye: phones drop us at once
        for sock in self._socks.values():
            sock.close()
        self._socks.clear()

    def stop(self):
        self._halt.set()
        if self.is_alive():
            self.join(2)


# ---- Relay transport (CONTRACT: Obsidian Vault Shared/CoreGauge-Relay-Contract.md) ----
# Outbound WSS to the relay; each relay frame {id,method,path,headers,body} is
# replayed against THIS agent's own HTTP server over loopback, so X-Pulse-Token
# auth, denylist, enableKill/enablePower run unchanged (no second code path).
# Minimal hand-rolled RFC6455 client (stdlib only: agent has no pip deps).
RELAY_SECRET_PATH = os.path.join(HERE, "relay_secret.json")  # 0600, git-ignored
_RELAY_HDRS = ("X-Pulse-Token", "Content-Type", "Accept")
# Stamped by RelayClient on every replayed frame (never forwarded from a frame):
# lets LAN-only routes refuse tunnel traffic. Same name as the Linux agent.
_VIA_RELAY_HDR = "X-CoreGauge-Via-Relay"
_WS_MAX = 2 * 1024 * 1024


def _ws_recvn(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("relay closed the connection")
        buf += chunk
    return buf


def _ws_send(sock, opcode, payload=b"", mask=True):
    n = len(payload)
    head = bytes([0x80 | opcode])
    mbit = 0x80 if mask else 0
    head += (bytes([mbit | n]) if n < 126 else bytes([mbit | 126]) + struct.pack(">H", n)
             if n < 65536 else bytes([mbit | 127]) + struct.pack(">Q", n))
    if mask:
        key = os.urandom(4)
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        head += key
    sock.sendall(head + payload)


def _ws_recv(sock, idle):
    """-> (opcode, payload), or (None, None) when idle seconds pass with no frame.
    shortcut: fragmented messages are rejected (the relay writes whole frames);
    upgrade if a relay ever fragments."""
    sock.settimeout(idle)
    try:
        b0 = sock.recv(1)
    except (TimeoutError, socket.timeout):
        return None, None
    if not b0:
        raise ConnectionError("relay closed the connection")
    sock.settimeout(10)
    b1 = _ws_recvn(sock, 1)[0]
    ln = b1 & 0x7F
    if ln == 126:
        ln = struct.unpack(">H", _ws_recvn(sock, 2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", _ws_recvn(sock, 8))[0]
    key = _ws_recvn(sock, 4) if b1 & 0x80 else None
    if ln > _WS_MAX:
        raise ValueError("relay frame too large")
    if not b0[0] & 0x80:
        raise ValueError("fragmented relay frame unsupported")
    data = _ws_recvn(sock, ln)
    if key:
        data = bytes(b ^ key[i % 4] for i, b in enumerate(data))
    return b0[0] & 0x0F, data


def _relay_secret():
    try:
        with open(RELAY_SECRET_PATH, "r", encoding="utf-8") as f:
            v = json.load(f).get("agentSecret")
        return v if isinstance(v, str) and v else None
    except (OSError, ValueError, AttributeError):
        return None


def _relay_http(base, method, path, headers, body=None, timeout=10):
    """-> (status, parsed JSON dict). Never raises on HTTP status; raises OSError on network."""
    req = urllib.request.Request(
        base + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read()
    except http.client.HTTPException as e:  # not an OSError: would end the relay thread
        raise ConnectionError(f"bad HTTP response from the relay ({type(e).__name__})") from e
    try:
        return code, json.loads(raw or b"{}")
    except ValueError:
        return code, {}


def _mint_relay_device_token(cfg: dict, relay, label: str, *, timeout=None, agent_id: str = None):
    """Mint a relay deviceToken via POST /agent/device-tokens.

    Shared by POST /relay/device-token and best-effort inline minting in
    POST /pair. Returns (http_status, payload_dict):
      - 200: {"relayUrl", "agentId", "deviceToken", "deviceTokenId"}
      - 409: relay disabled or not registered yet
      - 502: relay refused mint or malformed response
      - 503: network/timeout error talking to relay
    """
    if not cfg.get("relayEnabled") or relay is None:
        return 409, {"error": "relay is disabled"}
    secret = _relay_secret()
    if secret is None:
        return 409, {"error": "relay not registered yet"}
    relay_url = cfg.get("relayUrl")
    if not isinstance(relay_url, str) or not relay_url:
        return 409, {"error": "relay is disabled"}
    aid = getattr(relay, "agent_id", None) or agent_id
    if not isinstance(aid, str) or not aid:
        return 409, {"error": "relay not registered yet"}
    headers = {"X-Agent-Id": aid, "Authorization": f"Bearer {secret}"}
    try:
        if timeout is None:
            code, j = _relay_http(relay_url, "POST", "/agent/device-tokens", headers, {"label": label})
        else:
            code, j = _relay_http(relay_url, "POST", "/agent/device-tokens", headers, {"label": label}, timeout=timeout)
    except (OSError, ValueError):
        return 503, {"error": "relay unreachable"}
    tok = j.get("deviceToken") if isinstance(j, dict) else None
    if code != 201 or not isinstance(tok, str) or not tok:
        return 502, {"error": f"relay refused the pairing token (HTTP {code})"}
    return 200, {
        "relayUrl": relay_url,
        "agentId": aid,
        "deviceToken": tok,
        "deviceTokenId": j.get("deviceTokenId"),
    }


def _relay_register(base, agent_id, token):
    """Register once; returns (secret|None, status). The secret is stored 0600, never logged.
    tokenProof (sha256 of our X-Pulse-Token) lets the relay rotate the secret of an id we own."""
    code, j = _relay_http(base, "POST", "/agent/register", {},
                          {"agentId": agent_id, "name": socket.gethostname(),
                           "tokenProof": hashlib.sha256(token.encode()).hexdigest()})
    if code == 201 and j.get("agentSecret"):
        fd = os.open(RELAY_SECRET_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"agentSecret": j["agentSecret"]}, f)
        return j["agentSecret"], code
    return None, code


class RelayClient(threading.Thread):
    """Reconnecting relay connector. One log line per state change."""
    BACKOFF_CAP = 60.0

    def __init__(self, config, agent_id):
        super().__init__(daemon=True, name="pulse-relay")
        self.base = config["relayUrl"]
        self.agent_id = agent_id
        self.token = config.get("token", "")
        host = config.get("bindHost", "0.0.0.0")
        self.local = ("127.0.0.1", int(config["port"])) if host in ("0.0.0.0", "::", "") \
            else (host, int(config["port"]))
        self._stop_ev = threading.Event()
        self._sock = None
        self._wlock = threading.Lock()
        self._entitlement = None  # relay-pushed Premium state, see _note_entitlement
        self._events = {}  # alert events by kind, until the relay acks them
        # Said by the relay on every connection. Until it does, nothing about
        # this PC is sent that a paired device didn't ask for.
        self.takes_alerts = False

    def notify(self, event):
        """Send an alert event to the relay, which tells the paired phones
        (PROTOCOL.md "Alert events"). The newest of each kind is kept, and sent
        again after a reconnect, until the relay acks it."""
        self._events[event["event"]] = event
        threading.Thread(target=self._send_events, daemon=True).start()

    def _send_events(self):
        for kind, event in list(self._events.items()):
            if time.time() - _parse_rfc3339(event["at"]) > ALERT_KEEP_S.get(kind, ALERT_REPEAT_S):
                self._events.pop(kind, None)
                continue
            sock, ent = self._sock, self._entitlement
            if sock is None or not self.takes_alerts or not (ent and ent["entitled"]):
                continue  # sent when the relay says it takes them, which follows every connect
            try:
                with self._wlock:
                    _ws_send(sock, 1, json.dumps({"type": "event", **event}).encode())
            except OSError:
                return  # sent again after the reconnect

    def stop(self):
        self._stop_ev.set()
        s = self._sock
        if s:
            try:
                s.close()
            except OSError:
                pass

    def is_connected(self):
        return self._sock is not None

    def entitlement(self):
        """Last relay-pushed Premium state ({mode, entitled, expires}) or None."""
        return self._entitlement

    def _note_entitlement(self, raw):
        """Relay push {"type":"entitlement","mode","entitled","expires"} (no id,
        no reply). Returns True if the frame was one; it is never replayed."""
        if b'"entitlement"' not in raw:  # cheap pre-filter: replay frames are hot
            return False
        try:
            fr = json.loads(raw)
        except (ValueError, RecursionError):
            return False
        if not isinstance(fr, dict) or fr.get("type") != "entitlement" or "id" in fr:
            return False
        mode, ent, exp = fr.get("mode"), fr.get("entitled"), fr.get("expires")
        if mode not in ("stub", "enforced") or not isinstance(ent, bool):
            return True  # malformed push: swallow, keep the last good state
        new = {"mode": mode, "entitled": ent,
               "expires": exp if isinstance(exp, str) and len(exp) <= 40 else None}
        old, self._entitlement = self._entitlement, new
        if old is None or old["entitled"] != ent or old["mode"] != mode:
            log(f"relay: premium {'active' if ent else 'inactive'} (mode={mode}"
                f"{', expires ' + new['expires'] if new['expires'] else ''})")
        self.takes_alerts = fr.get("alerts") is True
        self._send_events()
        return True

    def _handshake(self, secret):
        u = urlparse(self.base)
        tls = u.scheme == "https"
        if not tls and u.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("refusing plain http relayUrl for a non-loopback host")
        raw = socket.create_connection((u.hostname, u.port or (443 if tls else 80)), timeout=10)
        sock = ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname) if tls else raw
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((
            f"GET {u.path.rstrip('/')}/agent/connect HTTP/1.1\r\nHost: {u.netloc}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\nX-Agent-Id: {self.agent_id}\r\n"
            f"Authorization: Bearer {secret}\r\n\r\n").encode())
        resp = b""
        # One byte at a time: the relay pushes its first frame right behind the
        # 101 response, and reading past the blank line would swallow it.
        while not resp.endswith(b"\r\n\r\n") and len(resp) < 8192:
            chunk = sock.recv(1)
            if not chunk:
                break
            resp += chunk
        status = resp.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in status:
            try:
                if " 401 " not in status:
                    raise ConnectionError(f"upgrade refused: {status or 'no response'}")
                head, _, body = resp.partition(b"\r\n\r\n")
                m = re.search(rb"(?im)^content-length:\s*(\d+)", head)
                want = min(int(m.group(1)), 4096) if m else 0
                while len(body) < want:
                    chunk = sock.recv(want - len(body))
                    if not chunk:
                        break
                    body += chunk
                try:  # relay >= R-5a sends {"error": "unknown agent" | "invalid agent credentials"}
                    err = json.loads(body).get("error") or ""
                except (ValueError, AttributeError):
                    err = ""
                raise PermissionError(err or status)
            finally:
                sock.close()
        return sock

    def _handle_frame(self, sock, raw):
        """Replay one relay frame through the local HTTP handler; reply {id,status,body}."""
        try:
            fr = json.loads(raw)
            if isinstance(fr, dict) and fr.get("type") == "eventAck":
                if self._events.get(fr.get("event"), {}).get("at") == fr.get("at"):
                    self._events.pop(fr.get("event"), None)
                return
            rid, method, path = fr["id"], fr["method"], fr["path"]
            if method not in ("GET", "POST") or not isinstance(path, str) or not path.startswith("/"):
                raise ValueError("bad frame")
            hdrs = {k: v for k, v in (fr.get("headers") or {}).items()
                    if k in _RELAY_HDRS and isinstance(v, str)}
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        try:
            c = http.client.HTTPConnection(*self.local, timeout=5)
            c.request(method, path, body=(fr.get("body") or "").encode() if method == "POST" else None,
                      headers={**hdrs, _VIA_RELAY_HDR: "1", "Connection": "close"})
            r = c.getresponse()
            status, body = r.status, r.read().decode("utf-8", "replace")
            c.close()
        except (OSError, http.client.HTTPException):
            status, body = 504, json.dumps({"error": "agent_timeout"})
        except (ValueError, AttributeError):  # unencodable path/header, non-string body
            status, body = 400, json.dumps({"error": "bad request"})
        try:
            with self._wlock:
                _ws_send(sock, 1, json.dumps({"id": rid, "status": status, "body": body}).encode())
        except OSError:
            pass  # connection dropped; relay answers its own 504/503

    def _session(self, secret):
        sock = self._handshake(secret)
        # A relay without entitlement pushes sends none: per-connection state,
        # so a reconnect never shows a cached Premium against an older relay.
        self._entitlement = None
        self.takes_alerts = False
        self._sock = sock
        log("relay: connected")
        try:
            idle = 0
            while not self._stop_ev.is_set():
                op, data = _ws_recv(sock, 30)
                if op is None:  # 30 s quiet: ping; relay pings us too, so 2 misses = dead
                    idle += 1
                    if idle >= 2:
                        raise ConnectionError("ping timeout")
                    with self._wlock:
                        _ws_send(sock, 9)
                    continue
                idle = 0
                if op == 9:
                    with self._wlock:
                        _ws_send(sock, 10, data)
                elif op == 8:
                    raise ConnectionError("relay sent close")
                elif op == 1:
                    if self._note_entitlement(data):
                        continue
                    threading.Thread(target=self._handle_frame, args=(sock, data), daemon=True).start()
        finally:
            self._sock = None
            try:
                sock.close()
            except OSError:
                pass

    def run(self):
        delay, last, rejects, reregistered = 1.0, None, 0, False
        while not self._stop_ev.is_set():
            state = None
            try:
                secret = _relay_secret()
                if secret is None:
                    secret, code = _relay_register(self.base, self.agent_id, self.token)
                    if secret is None and code == 409:
                        log("relay: agentId already registered on the relay but no local "
                            "secret — ask the relay operator to reset it; relay disabled, LAN unaffected")
                        return
                    if secret is None:
                        raise ConnectionError(f"register failed (HTTP {code})")
                    log("relay: registered (secret stored in relay_secret.json)")
                t0 = time.monotonic()
                self._session(secret)
                last, rejects, reregistered = None, 0, False  # a connect happened: the next failure is a new state
                state = "relay: disconnected"
                if time.monotonic() - t0 > 30:
                    delay = 1.0
            except PermissionError as e:
                if str(e) == "unknown agent" and not reregistered:
                    reregistered = True  # relay lost its DB: drop the dead secret, re-register once
                    log("relay: relay does not know this agent (relay data reset?) — re-registering")
                    try:
                        os.remove(RELAY_SECRET_PATH)
                    except OSError:
                        pass  # can't delete: the stale secret fails again and counts toward the 5
                    continue
                rejects += 1
                if rejects >= 5:
                    log("relay: credentials rejected 5x — relay disabled until restart; LAN unaffected")
                    return
                state = "relay: credentials rejected (401) — check relay_secret.json"
            except (OSError, ValueError, ConnectionError) as e:
                state = f"relay: disconnected ({type(e).__name__}: {e})"
            if self._stop_ev.is_set():
                break
            if state != last:  # no spam: repeated identical failures log once
                log(f"{state}; reconnecting with backoff")
                last = state
            self._stop_ev.wait(delay + delay * 0.2 * (secrets.randbelow(100) / 100))
            delay = min(delay * 2, self.BACKOFF_CAP)


def relay_pair(config):
    """--relay-pair: mint a deviceToken, print the 4-digit code + pairing link/QR.
    Printed to the terminal only — never written to agent.log. Link params are
    documented in AUTHENTICATION.md (repo root)."""
    auth = _relay_auth()
    if auth is None:
        return 1
    aid = auth["X-Agent-Id"]
    code, j = _relay_http(config["relayUrl"], "POST", "/agent/device-tokens", auth,
                          {"label": "iPhone"})
    if code != 201:
        print(f"relay refused the pairing token (HTTP {code}): {j.get('error', '')}")
        return 1
    pin = f"{secrets.randbelow(10000):04d}"
    q = lambda v: quote(str(v), safe="")  # noqa: E731
    # host/port let the phone prefill direct-LAN pairing — the QR alone suffices
    url = (f"coregauge://pair?relay={q(config['relayUrl'])}&agentId={q(aid)}"
           f"&deviceToken={q(j['deviceToken'])}&token={q(config['token'])}"
           f"&name={q(socket.gethostname())}&code={pin}"
           f"&host={q(lan_ip())}&port={q(config['port'])}")
    qr = shutil.which("qrencode")
    if qr:
        subprocess.run([qr, "-t", "ANSIUTF8"], input=url.encode(), check=False,  # stdin: token never in argv
                       creationflags=CREATE_NO_WINDOW)
    print(f"\n  Match this 4-digit code on your iPhone:   {pin}\n"
          f"\n  Pairing link (a secret — do not share or paste into logs):\n  {url}\n"
          + ("" if qr else "\n  (install `qrencode` to print a QR code here)\n"))
    tid = j.get("deviceTokenId")
    print(f"  Device token id: {tid}")
    try:
        input("  Press Enter when paired, Ctrl-C to cancel and revoke... ")
    except KeyboardInterrupt:
        print()
        return relay_revoke(config, tid)
    except EOFError:
        pass  # no stdin (scripted run): keep the token; revoke later with --relay-revoke
    return 0


def _relay_auth():
    """-> agent-auth headers for the relay, or None (message printed)."""
    secret = _relay_secret()
    if secret is None:
        print("No relay secret yet: run the agent once with relayEnabled=true.")
        return None
    return {"X-Agent-Id": _load_agent_id(), "Authorization": f"Bearer {secret}"}


def relay_devices(config):
    """--relay-devices: list this agent's paired device tokens."""
    auth = _relay_auth()
    if auth is None:
        return 1
    code, j = _relay_http(config["relayUrl"], "GET", "/agent/device-tokens", auth)
    if code != 200 or not isinstance(j, list):
        print(f"relay refused the device list (HTTP {code}): "
              f"{j.get('error', '') if isinstance(j, dict) else ''}")
        return 1
    fmt = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "never"  # noqa: E731
    print(f"{'id':>6}  {'label':<16} {'created':<16}  {'last used':<16}  status")
    for t in j:
        print(f"{t.get('id', ''):>6}  {str(t.get('label', ''))[:16]:<16} "
              f"{fmt(t.get('createdAt')):<16}  {fmt(t.get('lastUsedAt')):<16}  "
              f"{'revoked' if t.get('revoked') else 'active'}")
    if not j:
        print("  (no device tokens)")
    return 0


def relay_revoke(config, tid):
    """--relay-revoke <id> (and Ctrl-C during --relay-pair): revoke one device token."""
    auth = _relay_auth()
    if auth is None:
        return 1
    code, j = _relay_http(config["relayUrl"], "DELETE", f"/agent/device-tokens/{int(tid)}", auth)
    if code != 200:
        print(f"relay refused the revoke of device token {tid} (HTTP {code}): {j.get('error', '')}")
        return 1
    print(f"Device token {tid} revoked.")
    return 0


def relay_revoke_device_token(config, token_id, timeout=5.0, agent_id=None):
    """Best-effort DELETE /agent/device-tokens/{id} (agent-authed) -> (ok, detail).
    Treats HTTP 200 and 404 as revoked. Never prints or logs any secret."""
    if type(token_id) is not int or token_id <= 0:
        return False, "invalid token id"
    secret = _relay_secret()
    if secret is None:
        return False, "relay not registered"
    relay_url = config.get("relayUrl") if isinstance(config, dict) else None
    if not isinstance(relay_url, str) or not relay_url:
        return False, "relayUrl not configured"
    aid = agent_id if isinstance(agent_id, str) and agent_id else _load_agent_id()
    try:
        code, _ = _relay_http(
            relay_url,
            "DELETE",
            f"/agent/device-tokens/{token_id}",
            {"X-Agent-Id": aid, "Authorization": f"Bearer {secret}"},
            timeout=timeout,
        )
    except (OSError, ValueError) as e:
        return False, f"relay unreachable ({type(e).__name__})"
    if code in (200, 404):
        return True, f"HTTP {code}"
    return False, f"HTTP {code}"


# ---- LAN PIN pairing store (paired_devices.json) ----------------------------
# Scoped per-client tokens minted by POST /pair. Only SHA-256 digests are ever
# stored on disk; plaintext tokens exist only in the one-shot POST /pair reply.
PAIRED_DEVICES_PATH = os.path.join(HERE, "paired_devices.json")  # 0600, git-ignored
PAIRED_DEVICES_SCHEMA = 1
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _parse_relay_token_ids(raw, strict: bool = False):
    """Validate and deduplicate optional relayDeviceTokenIds ([positive int])."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        if strict:
            raise ValueError("relayDeviceTokenIds must be a list")
        return []
    out = []
    seen = set()
    for item in raw:
        if type(item) is not int or item <= 0:
            if strict:
                raise ValueError("relayDeviceTokenIds entries must be positive ints")
            continue
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _hash_token(token: str) -> str:
    """Lowercase 64-hex SHA-256 digest of a token string."""
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


class PairedDevices:
    """Thread-safe store for paired LAN client tokens (SHA-256 only).

    Schema on disk:
      {"version": 1, "devices": [{id, label, tokenSha256, createdAt, lastUsedAt, ip,
                                  relayDeviceTokenIds?: [int, ...]}]}

    Writes are atomic (temp file + os.replace, 0600). An existing file that
    cannot be read or parsed is left completely untouched so a hand-recoverable
    file is never clobbered. lastUsedAt updates from match() are flushed to
    disk at most once every flush_interval seconds (default 60 s) so 1 Hz
    polling does not hammer the disk.
    """

    def __init__(self, path: str = None, clock=time.monotonic, wall=time.time,
                 flush_interval: float = 60.0):
        self.path = PAIRED_DEVICES_PATH if path is None else path
        self._clock = clock
        self._wall = wall
        self._flush_interval = float(flush_interval)
        self._lock = threading.Lock()
        self._devices = []
        self._unreadable = False
        self._unreadable_warned = False
        self._last_flush = None
        self._dirty = False
        self._load()

    @staticmethod
    def _public(entry: dict) -> dict:
        out = {
            "id": entry["id"],
            "label": entry["label"],
            "createdAt": entry["createdAt"],
            "lastUsedAt": entry["lastUsedAt"],
            "ip": entry["ip"],
        }
        if entry.get("relayDeviceTokenIds"):
            out["relayDeviceTokenIds"] = list(entry["relayDeviceTokenIds"])
        return out

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise TypeError("root must be a JSON object")
            ver = data.get("version")
            if isinstance(ver, bool) or ver != PAIRED_DEVICES_SCHEMA:
                raise ValueError(f"unsupported version {ver!r}")
            raw_devices = data.get("devices")
            if not isinstance(raw_devices, list):
                raise TypeError("devices must be a list")
            loaded = []
            for item in raw_devices:
                if not isinstance(item, dict):
                    raise TypeError("device entry must be an object")
                did = item.get("id")
                digest = item.get("tokenSha256")
                if not isinstance(did, str) or not did:
                    raise ValueError("device id must be a non-empty string")
                if not isinstance(digest, str) or not _HEX64_RE.match(digest):
                    raise ValueError("tokenSha256 must be 64 hex characters")
                rec = {"id": did, "tokenSha256": digest.lower()}
                for field in ("label", "createdAt", "lastUsedAt", "ip"):
                    val = item.get(field, "")
                    if val is None:
                        val = ""
                    if not isinstance(val, str):
                        raise TypeError(f"{field} must be a string")
                    rec[field] = val
                relay_ids = _parse_relay_token_ids(
                    item.get("relayDeviceTokenIds"), strict=True
                )
                if relay_ids:
                    rec["relayDeviceTokenIds"] = relay_ids
                loaded.append(rec)
            self._devices = loaded
        except (OSError, ValueError, TypeError) as e:
            self._devices = []
            self._unreadable = True
            log(f"paired_devices.json unreadable ({e}); running with empty list, file left intact")

    def _save_locked(self) -> bool:
        if self._unreadable:
            if not self._unreadable_warned:
                self._unreadable_warned = True
                log("paired_devices.json was unreadable at load; skipping save to leave file untouched")
            return False
        payload = {"version": PAIRED_DEVICES_SCHEMA, "devices": self._devices}
        parent = os.path.dirname(os.path.abspath(self.path))
        tmp = self.path + ".tmp"
        try:
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
            return True
        except OSError as e:
            log(f"could not save paired_devices.json ({e})")
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            return False

    def add(self, token: str, label: str = "Paired Device", ip: str = "",
            device_id: str = None, relay_device_token_ids=None) -> dict:
        """Store SHA-256(token) for a paired device and persist atomically.
        Never stores or logs the plaintext token. Returns a copy of the stored
        record (with tokenSha256, never plaintext)."""
        if not isinstance(token, str) or not token:
            raise ValueError("token must be a non-empty string")
        digest = _hash_token(token)
        did = device_id if (isinstance(device_id, str) and device_id) else str(uuid.uuid4())
        now_iso = _rfc3339(self._wall())
        entry = {
            "id": did,
            "label": "Paired Device" if label is None else str(label),
            "tokenSha256": digest,
            "createdAt": now_iso,
            "lastUsedAt": now_iso,
            "ip": "" if ip is None else str(ip),
        }
        clean_relay_ids = _parse_relay_token_ids(relay_device_token_ids, strict=False)
        if clean_relay_ids:
            entry["relayDeviceTokenIds"] = clean_relay_ids
        with self._lock:
            self._devices = [d for d in self._devices if d["id"] != did]
            self._devices.append(entry)
            self._save_locked()
            self._last_flush = self._clock()
            self._dirty = False
        out = dict(entry)
        if "relayDeviceTokenIds" in out:
            out["relayDeviceTokenIds"] = list(out["relayDeviceTokenIds"])
        return out

    def add_relay_device_token_id(self, device_id: str, token_id: int) -> bool:
        """Record a relay deviceTokenId on an existing paired device and persist."""
        if (not isinstance(device_id, str) or not device_id
                or type(token_id) is not int or token_id <= 0):
            return False
        with self._lock:
            for entry in self._devices:
                if entry["id"] == device_id:
                    ids = list(entry.get("relayDeviceTokenIds") or [])
                    if token_id not in ids:
                        ids.append(token_id)
                        entry["relayDeviceTokenIds"] = ids
                        self._save_locked()
                        self._last_flush = self._clock()
                        self._dirty = False
                    return True
            return False

    def pop(self, device_id: str):
        """Remove a paired device by id and persist immediately.

        Returns a defensive copy of the removed device metadata (including
        relayDeviceTokenIds, never tokenSha256), or None if not found.
        """
        if not isinstance(device_id, str) or not device_id:
            return None
        with self._lock:
            removed = None
            kept = []
            for d in self._devices:
                if d["id"] == device_id and removed is None:
                    removed = d
                else:
                    kept.append(d)
            if removed is None:
                return None
            self._devices = kept
            self._save_locked()
            self._last_flush = self._clock()
            self._dirty = False
            return {
                "id": removed["id"],
                "label": removed["label"],
                "createdAt": removed["createdAt"],
                "lastUsedAt": removed["lastUsedAt"],
                "ip": removed["ip"],
                "relayDeviceTokenIds": list(removed.get("relayDeviceTokenIds") or []),
            }

    def remove(self, device_id: str) -> bool:
        """Remove a paired device by id and persist immediately."""
        return self.pop(device_id) is not None

    def revoke(self, device_id: str) -> bool:
        """Revoke a paired device by id (alias for remove)."""
        return self.remove(device_id)

    def list(self) -> list:
        """Public metadata for all paired devices (copies, no token hashes)."""
        with self._lock:
            return [self._public(d) for d in self._devices]

    def match(self, token: str, ip: str = None):
        """Constant-time SHA-256 match against all paired devices.

        Returns the matched device's public dict on success, or None. Updates
        lastUsedAt in memory on every hit and flushes to disk at most once
        every flush_interval seconds (default 60 s)."""
        if isinstance(token, bytes):
            if not token:
                return None
            digest = hashlib.sha256(token).hexdigest().encode("ascii")
        elif isinstance(token, str) and token:
            digest = _hash_token(token).encode("ascii")
        else:
            return None
        with self._lock:
            matched = None
            for d in self._devices:
                if hmac.compare_digest(digest, d["tokenSha256"].encode("ascii")):
                    matched = d
            if matched is None:
                return None
            matched["lastUsedAt"] = _rfc3339(self._wall())
            if isinstance(ip, str) and ip:
                matched["ip"] = ip
            now_mono = self._clock()
            if (self._last_flush is None
                    or (now_mono - self._last_flush) >= self._flush_interval):
                self._save_locked()
                self._last_flush = now_mono
                self._dirty = False
            else:
                self._dirty = True
            return self._public(matched)

    def match_id(self, token: str, ip: str = None):
        """Constant-time SHA-256 match returning the matched device id or None."""
        matched = self.match(token, ip=ip)
        return matched["id"] if matched is not None else None

    def flush(self) -> bool:
        """Persist pending lastUsedAt updates if any."""
        with self._lock:
            if not self._dirty:
                return False
            ok = self._save_locked()
            self._last_flush = self._clock()
            self._dirty = False
            return ok


# ---- LAN PIN pairing session (120 s one-shot 4-digit PIN) -------------------
PAIR_PIN_TTL = 120
PAIR_MAX_FAILED = 5
PAIR_COOLDOWN_SECONDS = 60
PAIR_RELAY_MINT_TIMEOUT = 3.0
PAIR_RELAY_REVOKE_TIMEOUT = 5.0
PAIRING_PROOF_DOMAIN = "coregauge-pair-v1"
PAIRING_PBKDF2_ITERATIONS = 100000
PAIRING_PBKDF2_DKLEN = 32
_PAIR_CODE_RE = re.compile(r"^[0-9]{4}$", re.ASCII)
_HEX32_LOWER_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX64_LOWER_RE = re.compile(r"^[0-9a-f]{64}$")
_LOOPBACK_IPS = frozenset(("127.0.0.1", "::1", "::ffff:127.0.0.1"))


def normalize_pair_ip(ip) -> str:
    """Normalize an IP literal for host-bound pairing proof derivation.

    Strips brackets, %zone suffixes, ::ffff: IPv4-mapped prefixes, and
    lowercases IPv6 addresses so client and host derive identical salts.
    """
    if not isinstance(ip, str):
        return ""
    s = ip.strip()
    if not s:
        return ""
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1].strip()
    if "%" in s:
        s = s.split("%", 1)[0]
    s = s.lower()
    if s.startswith("::ffff:"):
        s = s[7:]
    try:
        addr = ipaddress.ip_address(s)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(addr).lower()
    except ValueError:
        return s


def compute_pairing_proof(pin: str, local_ip: str, port: int, nonce: str) -> str:
    """Derive the host-bound PBKDF2-HMAC-SHA256 pairing proof (64 lowercase hex)."""
    norm_ip = normalize_pair_ip(local_ip)
    salt = f"{PAIRING_PROOF_DOMAIN}|{norm_ip}|{int(port)}|{nonce}".encode("utf-8")
    return hashlib.pbkdf2_hmac(
        "sha256",
        pin.encode("ascii"),
        salt,
        PAIRING_PBKDF2_ITERATIONS,
        dklen=PAIRING_PBKDF2_DKLEN,
    ).hex()


def lan_pair(config) -> int:
    """--pair: call loopback POST /pair/start with the master token from config
    and print the 4-digit PIN and seconds remaining to stdout only (never logged)."""
    token = config.get("token")
    if not isinstance(token, str) or not token.strip():
        print(f"No token in {CONFIG_PATH}: start the agent first.")
        return 1
    bind_host = str(config.get("bindHost", "0.0.0.0")).strip()
    host = "[::1]" if bind_host in ("::1", "::") else "127.0.0.1"
    url = f"http://{host}:{int(config['port'])}/pair/start"
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Pulse-Token": token.strip(),
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (OSError, http.client.HTTPException) as e:
        print(f"Could not reach the local agent at {url} ({e}). Is the agent running?")
        return 1
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = {}
    if status != 200 or not isinstance(data, dict) or not data.get("ok"):
        err = data.get("error") if isinstance(data, dict) else None
        detail = f": {err}" if err else ""
        print(f"Agent refused pairing start (HTTP {status}{detail}).")
        return 1
    code = data.get("code")
    expires_in = data.get("expiresIn")
    if (not isinstance(code, str) or not code
            or not isinstance(expires_in, int) or isinstance(expires_in, bool)):
        print("Agent returned an unexpected response to /pair/start.")
        return 1
    print(f"Pairing code: {code} (expires in {expires_in}s)")
    return 0


def _is_loopback_ip(ip: str) -> bool:
    return isinstance(ip, str) and ip.lower() in _LOOPBACK_IPS


def _normalize_pair_code(raw):
    """Strip whitespace and hyphens, then require exactly 4 ASCII digits.
    Returns the normalized 4-digit string, or None if invalid."""
    if not isinstance(raw, str):
        return None
    cleaned = "".join(ch for ch in raw if not ch.isspace() and ch != "-")
    if not _PAIR_CODE_RE.match(cleaned):
        return None
    return cleaned


def _normalize_pair_label(raw):
    """Validate and normalize an optional pairing label.
    None (omitted or JSON null) -> 'Paired Device'. Non-str -> None (invalid).
    Strings have control chars (< 0x20, 0x7f..0x9f) stripped, trimmed, clamped
    to 64 chars, defaulting to 'Paired Device' if empty."""
    if raw is None:
        return "Paired Device"
    if not isinstance(raw, str):
        return None
    cleaned = "".join(
        ch for ch in raw if ord(ch) >= 0x20 and not (0x7F <= ord(ch) <= 0x9F)
    ).strip()
    return cleaned[:64].strip() or "Paired Device"


class PairingSession:
    """Thread-safe state machine for the 120 s one-shot 4-digit LAN pairing PIN.

    Generates a 4-digit CSPRNG PIN and a fresh 16-byte CSPRNG pairNonce (32
    lowercase hex) on every start(). Verifies host-bound PBKDF2-HMAC-SHA256
    proofs in constant time without holding the lock during PBKDF2.
    Uses an injectable monotonic clock (default time.monotonic) for deterministic
    unit tests. Never logs the active or submitted PIN/proof.
    """

    def __init__(self, clock=None, ttl: float = PAIR_PIN_TTL,
                 max_failed: int = PAIR_MAX_FAILED,
                 cooldown: float = PAIR_COOLDOWN_SECONDS,
                 pin_generator=None, nonce_generator=None):
        self._clock = clock or time.monotonic
        self._ttl = float(ttl)
        self._max_failed = int(max_failed)
        self._cooldown = float(cooldown)
        self._pin_generator = pin_generator
        self._nonce_generator = nonce_generator
        self._lock = threading.Lock()
        self._code = None
        self._nonce = None
        self._expires_at = 0.0
        self._failed = 0
        self._cooldown_until = 0.0

    def _generate_pin(self) -> str:
        if self._pin_generator is not None:
            pin = self._pin_generator()
            if not isinstance(pin, str) or not _PAIR_CODE_RE.fullmatch(pin):
                raise ValueError("pin_generator must return 4 ASCII digits")
            return pin
        return f"{secrets.randbelow(10000):04d}"

    def _generate_nonce(self) -> str:
        if self._nonce_generator is not None:
            nonce = self._nonce_generator()
            if not isinstance(nonce, str) or not _HEX32_LOWER_RE.fullmatch(nonce):
                raise ValueError("nonce_generator must return 32 lowercase hex chars")
            return nonce
        return secrets.token_hex(16)

    def start(self) -> tuple:
        """Mint a fresh 4-digit CSPRNG PIN and 32-hex pairNonce, resetting
        expiry, failures and cooldown. Returns (code, expiresIn). Never logs."""
        code = self._generate_pin()
        nonce = self._generate_nonce()
        with self._lock:
            now = self._clock()
            self._code = code
            self._nonce = nonce
            self._expires_at = now + self._ttl
            self._failed = 0
            self._cooldown_until = 0.0
        return code, int(self._ttl)

    def status(self) -> tuple:
        """Return (active, expiresIn, pairNonce) where expiresIn is in 1..120
        and pairNonce is 32 lowercase hex when active, else (False, 0, None)."""
        with self._lock:
            now = self._clock()
            if now < self._cooldown_until:
                return False, 0, None
            if self._cooldown_until:
                self._cooldown_until = 0.0
            if self._code is not None and self._nonce is not None and now < self._expires_at:
                rem = int(math.ceil(self._expires_at - now))
                rem = max(1, min(int(self._ttl), rem))
                return True, rem, self._nonce
            if self._code is not None or self._nonce is not None:
                self._code = None
                self._nonce = None
                self._expires_at = 0.0
                self._failed = 0
            return False, 0, None

    def verify_proof(self, proof, nonce, local_ip, port, client_ip: str = None) -> tuple:
        """Verify and one-shot consume a host-bound PBKDF2-HMAC-SHA256 proof.

        Check order:
          1. Format check on proof/nonce/local_ip/port -> (400, "invalid pairing proof format") (burns no attempt)
          2. Active cooldown -> (429, "too many attempts" + retryAfter)
          3. No active PIN or expired -> clear PIN + nonce, (403, "pairing not active")
          4. Nonce mismatch -> (403, "pairing session changed") (burns no attempt)
          5. Constant-time compare of PBKDF2 proof via hmac.compare_digest:
             - 1..4 wrong -> (401, "invalid pairing code" + remainingAttempts)
             - 5th wrong -> clear PIN + nonce, 60 s cooldown, audit log, (429, "too many attempts" + retryAfter)
             - match -> consume PIN + nonce immediately, (200, {"ok": True})
        Never logs the PIN or proof.
        """
        norm_ip = normalize_pair_ip(local_ip)
        if (not isinstance(proof, str) or not _HEX64_LOWER_RE.fullmatch(proof)
                or not isinstance(nonce, str) or not _HEX32_LOWER_RE.fullmatch(nonce)
                or not norm_ip
                or type(port) is not int or port <= 0 or port > 65535):
            return 400, {"ok": False, "error": "invalid pairing proof format"}

        provided_nonce = nonce.encode("ascii")
        provided_proof = proof.encode("ascii")

        with self._lock:
            now = self._clock()
            if now < self._cooldown_until:
                retry = min(
                    max(1, int(math.ceil(self._cooldown))),
                    max(1, int(math.ceil(self._cooldown_until - now))),
                )
                return 429, {
                    "ok": False,
                    "error": "too many attempts",
                    "retryAfter": retry,
                }
            if self._cooldown_until:
                self._cooldown_until = 0.0
            if self._code is None or self._nonce is None or now >= self._expires_at:
                self._code = None
                self._nonce = None
                self._expires_at = 0.0
                self._failed = 0
                return 403, {"ok": False, "error": "pairing not active"}
            active_nonce = self._nonce
            if not hmac.compare_digest(provided_nonce, active_nonce.encode("ascii")):
                return 403, {"ok": False, "error": "pairing session changed"}
            active_pin = self._code

        expected_proof = compute_pairing_proof(
            active_pin, norm_ip, port, active_nonce
        ).encode("ascii")

        locked_out = False
        retry = 0
        with self._lock:
            now = self._clock()
            if now < self._cooldown_until:
                retry = min(
                    max(1, int(math.ceil(self._cooldown))),
                    max(1, int(math.ceil(self._cooldown_until - now))),
                )
                return 429, {
                    "ok": False,
                    "error": "too many attempts",
                    "retryAfter": retry,
                }
            if self._cooldown_until:
                self._cooldown_until = 0.0
            if self._code is None or self._nonce is None or now >= self._expires_at:
                self._code = None
                self._nonce = None
                self._expires_at = 0.0
                self._failed = 0
                return 403, {"ok": False, "error": "pairing not active"}
            if (not hmac.compare_digest(provided_nonce, self._nonce.encode("ascii"))
                    or self._code != active_pin):
                return 403, {"ok": False, "error": "pairing session changed"}
            if hmac.compare_digest(provided_proof, expected_proof):
                self._code = None
                self._nonce = None
                self._expires_at = 0.0
                self._failed = 0
                return 200, {"ok": True}
            self._failed += 1
            if self._failed >= self._max_failed:
                self._code = None
                self._nonce = None
                self._expires_at = 0.0
                self._failed = 0
                self._cooldown_until = now + self._cooldown
                retry = max(1, int(math.ceil(self._cooldown)))
                locked_out = True
            else:
                remaining = self._max_failed - self._failed
                return 401, {
                    "ok": False,
                    "error": "invalid pairing code",
                    "remainingAttempts": remaining,
                }
        if locked_out:
            who = f" from {client_ip}" if client_ip else ""
            log(f"AUDIT PAIR lockout after {self._max_failed} failed attempts{who}")
            return 429, {
                "ok": False,
                "error": "too many attempts",
                "retryAfter": retry,
            }
        return 403, {"ok": False, "error": "pairing not active"}



# ---- Browser page (PROTOCOL.md "Browser page") ------------------------------
# GET / shows this PC's readings in any browser on the LAN, for devices without
# an app. The link's key can read and nothing else, so it is not the token: the
# token also ends programs and shuts the PC down. The page is part of this file
# because that is what the build and the installer replace. The Linux agent has the
# same page: change both.
VIEW_KEY_PATH = os.path.join(HERE, "view_key.json")  # 0600, git-ignored
_VIEW_KEY_HDR = "X-CoreGauge-View-Key"  # not in _RELAY_HDRS: it never works through the relay
_VIEW_ROUTES = ("/snapshot", "/history")
_BROWSER_ICONS = ("/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png")
# Reads take it too: Windows refuses to replace a file that is open.
_view_key_lock = threading.RLock()


def _view_key():
    """The current key, or None: until someone asks for a link there is none,
    and nothing opens the page's readings. Read on every request, because
    --view-link runs in another process."""
    try:
        with _view_key_lock, open(VIEW_KEY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    key = data.get("viewKey") if isinstance(data, dict) else None
    return key if isinstance(key, str) and len(key) >= 16 else None


def make_view_key(renew: bool = False) -> str:
    """The key for a link, created when there is none or *renew*. Raises
    OSError when it can't be saved."""
    with _view_key_lock:
        key = None if renew else _view_key()
        if key is None:
            key = secrets.token_urlsafe(16)
            tmp = VIEW_KEY_PATH + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"viewKey": key}, f)
            os.replace(tmp, VIEW_KEY_PATH)
        return key


def view_link(config, renew: bool = False) -> int:
    """--view-link / --new-view-link: print the page's link and its QR code."""
    if not config.get("webViewer", True):
        print('The browser page is turned off: "webViewer" is false in config.json.')
        return 1
    try:
        key = make_view_key(renew)
    except OSError as e:
        print(f"Could not save the view key: {e}")
        return 1
    url = f"http://{lan_ip()}:{config['port']}/#k={key}"
    qr = shutil.which("qrencode")
    if qr:
        subprocess.run([qr, "-t", "ANSIUTF8"], input=url.encode(), check=False,
                       creationflags=CREATE_NO_WINDOW)
    print(f"\n  Open this on any device on your network:\n  {url}\n\n"
          "  It shows this PC's readings and programs. It can't end or shut down anything.\n"
          "  Whoever has the link can see them; --new-view-link makes a new one and ends the old.\n"
          + ("" if qr else "\n  (install `qrencode` to print a QR code here)\n"))
    return 0


_VIEW_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<meta name="robots" content="noindex">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="CoreGauge">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Ccircle cx='16' cy='16' r='11' fill='none' stroke='%2338455C' stroke-width='6'/%3E%3Cpath d='M16 5a11 11 0 1 1-10.5 14.4' fill='none' stroke='%2322D3EE' stroke-width='6' stroke-linecap='round'/%3E%3C/svg%3E">
<title>CoreGauge</title>
<style>
:root{
  --bg:#000; --card:#0E1015; --line:#202530; --track:#38455C; --ink:#F2F5FA; --ink2:#949FB8;
  --cpu:#22D3EE; --gpu:#A78BFA; --mem:#34D399; --disk:#FBBF24;
  --cool:#34D399; --warm:#FBBF24; --hot:#F78C29; --danger:#F87171;
}
@media (prefers-color-scheme:light){
  :root{
    --bg:#F1F4F9; --card:#FFF; --line:#E2E7EF; --track:#E7EBF2; --ink:#11151D; --ink2:#525C70;
    --cpu:#0891B2; --gpu:#7C3AED; --mem:#059669; --disk:#D97706;
    --cool:#047857; --warm:#92400E; --hot:#C2410C; --danger:#B91C1C;
  }
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{
  margin:0; background:var(--bg); color:var(--ink);
  font:16px/1.4 Cantarell,"Segoe UI",system-ui,-apple-system,"Helvetica Neue",Arial,sans-serif;
  font-variant-numeric:tabular-nums; -webkit-font-smoothing:antialiased;
  padding:20px 16px 28px;
  padding:calc(20px + env(safe-area-inset-top)) calc(16px + env(safe-area-inset-right)) calc(28px + env(safe-area-inset-bottom)) calc(16px + env(safe-area-inset-left));
}
[hidden]{display:none!important}
h1,h2,p{margin:0}
.page{max-width:1120px; margin:0 auto}
.muted{color:var(--ink2)}
.card{background:var(--card); border:1px solid var(--line); border-radius:20px; padding:18px 20px}

.top{display:flex; justify-content:space-between; align-items:flex-start; margin-bottom:16px}
.top>div{min-width:0; padding-right:16px}
h1{font-size:26px; line-height:1.15; font-weight:800; letter-spacing:-.02em; overflow-wrap:anywhere; word-break:break-word}
.state{flex:none; font-weight:700; padding-top:4px}
.state::before{content:""; display:inline-block; width:9px; height:9px; border-radius:50%; margin-right:8px; background:var(--ink2)}
.state.live::before{background:var(--cool)}
.state.lost::before{background:var(--danger)}
.notice{margin-bottom:14px}
.notice h2{font-size:18px; margin-bottom:4px}
.stale{opacity:.45}

.parts{display:grid; grid-template-columns:1fr; grid-gap:14px}
.part h2,.panel h2{font-size:18px; font-weight:700}
.part .muted{overflow:hidden; text-overflow:ellipsis; white-space:nowrap}
.read{display:flex; justify-content:space-between; align-items:center; margin:6px 0 2px}
.temp{font-size:68px; line-height:1; font-weight:800; letter-spacing:-.04em}
.temp small{font-size:.42em; font-weight:700; letter-spacing:0; margin-left:2px}
.temp.none{font-size:17px; font-weight:400; letter-spacing:0; color:var(--ink2); line-height:1.35}
.word{font-weight:700; margin-top:6px}
.ring{position:relative; width:118px; height:118px; flex:none}
.ring svg{display:block; width:100%; height:100%; transform:rotate(-90deg)}
.ring circle{fill:none; stroke-width:11; stroke:var(--track)}
.ring .arc{stroke-linecap:round; transition:stroke-dashoffset .6s ease-out}
.ring div{position:absolute; top:0; left:0; right:0; bottom:0; display:flex; flex-direction:column; align-items:center; justify-content:center; line-height:1.1}
.ring b{font-size:27px}
.ring span{font-size:14px; color:var(--ink2)}
.bar{height:6px; border-radius:3px; background:var(--track); overflow:hidden; margin-top:8px}
.bar i{display:block; height:100%; border-radius:3px; transition:width .6s ease-out}
.pair{display:flex; justify-content:space-between}
.pair b{font-weight:700}
.vram{margin-top:12px}
.part:last-child:nth-child(odd){grid-column:1/-1}
#membar{background:var(--mem)}
#diskbar{background:var(--disk)}
#diskio{margin-top:5px}

.rest{display:grid; grid-template-columns:1fr; margin-top:14px}
.rest>div{padding:12px 0; border-top:1px solid var(--line)}
.rest>div:first-child{border-top:0; padding-top:0}
.rest>div:last-child{padding-bottom:0}

.panel{margin-top:14px}
.tools{display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; margin:-4px 0 6px}
.tools h2{margin:6px 16px 6px 0}
.seg{display:inline-flex; border:1px solid var(--line); border-radius:12px; padding:3px; margin:4px 0 4px 8px}
.seg:first-child{margin-left:0}
button{font:inherit; color:inherit; background:none; border:0; cursor:pointer; -webkit-tap-highlight-color:transparent}
.seg button{padding:6px 12px; border-radius:9px; color:var(--ink2); min-height:36px}
.seg button[aria-pressed=true]{background:var(--track); color:var(--ink); font-weight:700}
:focus{outline:none}
:focus-visible{outline:2px solid var(--cpu); outline-offset:2px}
.keys{display:flex}
.keys span{margin-right:18px}
.keys i{display:inline-block; width:16px; height:0; border-top:2px solid; vertical-align:middle; margin-right:7px}
.plot{position:relative; height:220px; margin-top:6px; touch-action:pan-y}
.plot svg{display:block; width:100%; height:100%; border-radius:6px}
.plot text{fill:var(--ink2); font-size:13px}
.plot .grid{stroke:var(--line); stroke-width:1; shape-rendering:crispEdges}
.plot .ln{fill:none; stroke-width:2; stroke-linecap:round; stroke-linejoin:round}
.plot .hair{stroke:var(--ink2); stroke-width:1}
.plot .dot{stroke:var(--card); stroke-width:2}
.tip{position:absolute; top:4px; pointer-events:none; background:var(--card); border:1px solid var(--track); border-radius:10px; padding:7px 11px; font-size:14px; white-space:nowrap}
.tip div{display:flex; align-items:center}
.tip i{width:12px; border-top:2px solid; margin-right:7px}
.tip b{margin-right:6px}
.peak{margin-top:8px}

table{width:100%; border-collapse:collapse; margin-top:4px; table-layout:fixed}
th,td{text-align:right; padding:9px 0 9px 10px; font-weight:400; white-space:nowrap}
th:first-child,td:first-child{text-align:left; padding-left:0; width:40%; overflow:hidden; text-overflow:ellipsis}
td{border-top:1px solid var(--line)}
th{padding:0 0 4px}
th button{padding:8px 0 8px 10px; color:var(--ink2); min-height:36px}
th:first-child{color:var(--ink2)}
th[aria-sort] button{color:var(--ink); font-weight:700}
.more{margin-top:8px; padding:9px 0; color:var(--cpu); font-weight:700}
.foot{margin-top:18px; color:var(--ink2); font-size:14px}

@media (max-width:539px){
  .plot{height:190px}
  .seg{margin-left:0; margin-right:8px}
  .c-gpu{display:none}
  th,td,th button{padding-left:6px}
  th:first-child,td:first-child{width:34%}
  table{font-size:15px}
}
@media (min-width:640px){
  body{padding-left:24px; padding-right:24px}
  .parts{grid-template-columns:1fr 1fr}
  .temp{font-size:84px}
  .ring{width:132px; height:132px}
  .rest{grid-template-columns:1fr 1fr 1fr}
  .rest>div{border-top:0; border-left:1px solid var(--line); padding:0 20px}
  .rest>div:first-child{border-left:0; padding-left:0}
  .rest>div:last-child{padding-right:0}
}
@media (min-width:1000px){
  h1{font-size:32px}
  .temp{font-size:112px}
  .ring{width:156px; height:156px}
  .ring b{font-size:34px}
}
@media (prefers-reduced-motion:reduce){.ring .arc,.bar i{transition:none}}
</style>
</head>
<body>
<div class="page">
  <header class="top">
    <div><h1 id="pc">CoreGauge</h1><p id="sys" class="muted"></p></div>
    <p id="state" class="state" role="status">Connecting</p>
  </header>
  <div id="notice" class="card notice" role="alert" hidden><h2 id="nh"></h2><p id="nt" class="muted"></p></div>
  <main id="main" hidden>
    <div id="parts" class="parts"></div>
    <div class="card rest">
      <div><div class="pair"><b>Memory</b><span id="mem"></span></div><div class="bar"><i id="membar"></i></div></div>
      <div><div class="pair"><b>Disk</b><span id="disk"></span></div><div class="bar"><i id="diskbar"></i></div><p id="diskio" class="muted"></p></div>
      <div><div class="pair"><b>Network</b></div><div class="pair"><span class="muted">Down</span><span id="down"></span></div><div class="pair"><span class="muted">Up</span><span id="up"></span></div></div>
    </div>
    <section id="hist" class="card panel" hidden>
      <div class="tools">
        <h2>History</h2>
        <div>
          <span class="seg" id="ranges" role="group" aria-label="Time range"></span>
          <span class="seg" id="kinds" role="group" aria-label="Reading"></span>
        </div>
      </div>
      <p id="keys" class="keys muted"></p>
      <div id="plot" class="plot"></div>
      <p id="peak" class="peak muted"></p>
    </section>
    <section class="card panel">
      <h2>Programs</h2>
      <table>
        <thead><tr id="cols"></tr></thead>
        <tbody id="rows"></tbody>
      </table>
      <button id="more" class="more" type="button" hidden></button>
    </section>
  </main>
  <p class="foot">View only. Nobody can end a program or shut the PC down from this page.</p>
</div>
<script>
/* Written for old browsers on purpose: a retired iPad on a desk is a normal place for this page. */
(function(){
"use strict";
var KEY_NAME = "coregauge.viewKey", SVG = "http://www.w3.org/2000/svg";
var MIN = 60000, HOUR = 3600000, STEP = 15000;
function $(id){ return document.getElementById(id); }
function css(name){ return "var(--" + name + ")"; }
function num(v){ return typeof v === "number" && isFinite(v); }
/* Program and PC names come from the PC, so they only ever go in as text. */
function el(tag, cls, text){
  var e = document.createElement(tag);
  if(cls) e.className = cls;
  if(text !== undefined) e.textContent = text;
  return e;
}
function svg(tag, attrs, parent){
  var e = document.createElementNS(SVG, tag);
  for(var k in attrs) e.setAttribute(k, attrs[k]);
  if(parent) parent.appendChild(e);
  return e;
}
function put(node, text){ if(node.textContent !== text) node.textContent = text; }

/* ---- number formats, the same as in the apps ---- */
function pct(v){ return Math.floor(v + .5) + "%"; }
function gb(v){ return v.toFixed(1) + " GB"; }
function mbs(v){ return v >= 1000 ? (v / 1000).toFixed(1) + " GB/s" : v.toFixed(0) + " MB/s"; }
function kbs(v){ return v >= 1024 ? (v / 1024).toFixed(1) + " MB/s" : v.toFixed(0) + " KB/s"; }
function mb(v){ return v >= 1024 ? (v / 1024).toFixed(1) + " GB" : v.toFixed(0) + " MB"; }
function size(used, total){
  return total >= 1000 ? (used / 1024).toFixed(2) + " of " + (total / 1024).toFixed(1) + " TB"
                       : used.toFixed(1) + " of " + total.toFixed(1) + " GB";
}
function uptime(s){
  var d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return (d ? d + "d " : "") + (d || h ? h + "h " : "") + m + "m";
}
function clock(ms, seconds){
  var o = {hour: "numeric", minute: "2-digit"};
  if(seconds) o.second = "2-digit";
  return new Date(ms).toLocaleTimeString([], o);
}
function heat(t){
  return t < 55 ? ["cool", "Cool"] : t < 72 ? ["warm", "Warm"] : t < 82 ? ["hot", "Hot"] : ["danger", "Very hot"];
}

/* ---- the key: it follows the # in the link, which browsers never send to a server ---- */
var key = "";
function readKey(){
  var m = /[#&]k=([A-Za-z0-9_-]+)/.exec(location.hash);
  if(m) return m[1];
  try { return localStorage.getItem(KEY_NAME) || ""; } catch(e){ return ""; }
}
function get(path, done){
  var x = new XMLHttpRequest();
  x.open("GET", path);
  x.timeout = 8000;
  x.setRequestHeader("X-CoreGauge-View-Key", key);
  x.onload = function(){
    var data = null;
    try { data = JSON.parse(x.responseText); } catch(e){}
    done(x.status, data);
  };
  x.onerror = x.ontimeout = function(){ done(0, null); };
  x.send();
}

/* ---- readings ---- */
var pcName = "", pcTime = 0, lastAt = 0, snap = null;
function notice(title, text){
  $("notice").hidden = !title;
  put($("nh"), title || "");
  put($("nt"), text || "");
}
function state(text, cls){ put($("state"), text); $("state").className = "state " + (cls || ""); }

var cards = [];
function makeCard(color){
  var c = {root: el("section", "card part")};
  c.title = c.root.appendChild(el("h2"));
  c.sub = c.root.appendChild(el("p", "muted"));
  var read = c.root.appendChild(el("div", "read")), left = read.appendChild(el("div"));
  c.temp = left.appendChild(el("div", "temp"));
  c.word = left.appendChild(el("div", "word"));
  var ring = read.appendChild(el("div", "ring")), s = svg("svg", {viewBox: "0 0 118 118", "aria-hidden": "true"}, ring);
  svg("circle", {cx: 59, cy: 59, r: 53.5}, s);
  c.arc = svg("circle", {cx: 59, cy: 59, r: 53.5, "class": "arc"}, s);
  c.len = 2 * Math.PI * 53.5;
  c.arc.style.stroke = css(color);
  c.arc.style.strokeDasharray = c.len;
  c.arc.style.strokeDashoffset = c.len;
  var mid = ring.appendChild(el("div"));
  c.load = mid.appendChild(el("b"));
  mid.appendChild(el("span", "", "load"));
  c.vram = c.root.appendChild(el("div", "vram"));
  var p = c.vram.appendChild(el("div", "pair"));
  p.appendChild(el("span", "muted", "VRAM"));
  c.vramText = p.appendChild(el("span"));
  c.vramBar = c.vram.appendChild(el("div", "bar")).appendChild(el("i"));
  c.vramBar.style.background = css(color);
  return c;
}
function fillCard(c, title, sub, part){
  put(c.title, title);
  put(c.sub, sub);
  var t = part.temperature, use = num(part.usage) ? Math.max(0, Math.min(100, part.usage)) : 0;
  if(num(t)){
    var h = heat(t);
    if(c.temp.className !== "temp" || !c.unit){
      c.temp.className = "temp";
      c.temp.textContent = "";
      c.deg = c.temp.appendChild(document.createTextNode(""));
      c.unit = c.temp.appendChild(el("small", "", "\u00b0C"));
    }
    c.deg.nodeValue = t.toFixed(0);
    c.temp.style.color = css(h[0]);
    put(c.word, h[1]);
  } else {
    c.unit = null;
    c.temp.className = "temp none";
    c.temp.style.color = "";
    put(c.temp, "Temperature n/a");
    put(c.word, "");
  }
  put(c.load, pct(use));
  /* A round cap still paints at 0, so the arc goes away instead. */
  c.arc.style.opacity = use < .5 ? 0 : 1;
  c.arc.style.strokeDashoffset = c.len * (1 - use / 100);
  c.vram.hidden = !(part.memoryTotalGB > 0);
  if(!c.vram.hidden){
    put(c.vramText, size(part.memoryUsedGB, part.memoryTotalGB));
    c.vramBar.style.width = Math.min(100, part.memoryUsedGB / part.memoryTotalGB * 100) + "%";
  }
}
function gpusOf(s){
  var list = s.gpus && s.gpus.length ? s.gpus : [s.gpu], out = [];
  for(var i = 0; i < list.length; i++) if(list[i]) out.push(list[i]);
  return out;
}
function render(s){
  var cpu = s.cpu || {}, gpus = gpusOf(s), i, c;
  pcName = s.pcName || "This PC";
  put($("pc"), pcName);
  put($("sys"), (s.osVersion || "") + (num(s.uptime) ? ", on for " + uptime(s.uptime) : ""));
  while(cards.length < gpus.length + 1){
    c = makeCard(cards.length ? "gpu" : "cpu");
    $("parts").appendChild(c.root);
    cards.push(c);
  }
  while(cards.length > gpus.length + 1) $("parts").removeChild(cards.pop().root);
  fillCard(cards[0], "CPU", (cpu.cores ? cpu.cores + " threads" : "") + (num(cpu.clockSpeed) ? " at " + (cpu.clockSpeed / 1000).toFixed(1) + " GHz" : ""), cpu);
  for(i = 0; i < gpus.length; i++)
    fillCard(cards[i + 1], gpus.length > 1 ? "GPU " + (i + 1) : "GPU", gpus[i].name + (num(gpus[i].powerW) ? ", " + gpus[i].powerW.toFixed(0) + " W" : ""), gpus[i]);

  var m = s.memory || {}, d = s.disk || {}, n = s.network || {};
  put($("mem"), size(m.usedGB || 0, m.totalGB || 0));
  $("membar").style.width = (m.totalGB ? m.usedGB / m.totalGB * 100 : 0) + "%";
  put($("disk"), size(d.usedGB || 0, d.totalGB || 0));
  $("diskbar").style.width = (d.totalGB ? d.usedGB / d.totalGB * 100 : 0) + "%";
  put($("diskio"), "Reading " + mbs(d.readMBs || 0) + ", writing " + mbs(d.writeMBs || 0));
  put($("down"), kbs(n.downloadKBs || 0));
  put($("up"), kbs(n.uploadKBs || 0));

  var hot = gpus.length && num(gpus[0].temperature) ? "GPU " + gpus[0].temperature.toFixed(0) + "\u00b0C, "
          : num(cpu.temperature) ? "CPU " + cpu.temperature.toFixed(0) + "\u00b0C, " : "";
  document.title = hot + pcName;
  renderRows();
}

/* ---- programs ---- */
var COLS = [
  {id: "cpu", name: "CPU", get: function(p){ return p.cpuUsage; }, fmt: function(v){ return v.toFixed(1) + "%"; }},
  {id: "mem", name: "Memory", get: function(p){ return p.memoryMB; }, fmt: mb},
  {id: "vram", name: "VRAM", get: function(p){ return num(p.vramMB) ? p.vramMB : p.gpuMemoryMB; }, fmt: mb},
  {id: "gpu", name: "GPU", get: function(p){ return p.gpuUtilPercent; }, fmt: function(v){ return v.toFixed(1) + "%"; }}
];
var sortCol = COLS[0], showAll = false, FEW = 12;
COLS.forEach(function(c){
  c.th = el("th", "c-" + c.id);
  c.th.scope = "col";
  var b = c.th.appendChild(el("button", "", c.name));
  b.type = "button";
  b.title = "Sort by " + c.name;
  b.onclick = function(){ sortCol = c; renderRows(); };
});
(function(){
  var th = $("cols").appendChild(el("th", "", "Name"));
  th.scope = "col";
  COLS.forEach(function(c){ $("cols").appendChild(c.th); });
})();
$("more").onclick = function(){ showAll = !showAll; renderRows(); };
function renderRows(){
  if(!snap) return;
  var list = (snap.processes || []).slice(), body = $("rows"), i;
  var has = {};
  COLS.forEach(function(c){
    has[c.id] = c.id === "cpu" || c.id === "mem" || list.some(function(p){ return num(c.get(p)); });
    c.th.hidden = !has[c.id];
    if(c === sortCol) c.th.setAttribute("aria-sort", "descending"); else c.th.removeAttribute("aria-sort");
  });
  list.sort(function(a, b){
    var x = sortCol.get(a), y = sortCol.get(b);
    return (num(y) ? y : -1) - (num(x) ? x : -1);
  });
  var shown = showAll ? list : list.slice(0, FEW);
  while(body.children.length > shown.length) body.removeChild(body.lastChild);
  while(body.children.length < shown.length){
    var tr = body.appendChild(el("tr"));
    tr.appendChild(el("td"));
    COLS.forEach(function(c){ tr.appendChild(el("td", "c-" + c.id)); });
  }
  shown.forEach(function(p, r){
    var td = body.children[r].children;
    put(td[0], p.name || "");
    td[0].title = p.name || "";
    for(i = 0; i < COLS.length; i++){
      var v = COLS[i].get(p);
      td[i + 1].hidden = !has[COLS[i].id];
      put(td[i + 1], num(v) ? COLS[i].fmt(v) : "\u2013");
    }
  });
  $("more").hidden = list.length <= FEW;
  put($("more"), showAll ? "Show fewer" : "Show all " + list.length);
}

/* ---- history ---- */
var RANGES = [{name: "1 h", say: "hour", ms: HOUR}, {name: "6 h", say: "6 hours", ms: 6 * HOUR}, {name: "24 h", say: "24 hours", ms: 24 * HOUR}];
var KINDS = [{name: "Temperature", cpu: 1, gpu: 2, unit: "\u00b0C"}, {name: "Load", cpu: 3, gpu: 4, unit: "%"}];
var SERIES = [{id: "cpu", name: "CPU"}, {id: "gpu", name: "GPU"}];
var range = RANGES[0], kind = null, samples = [], loadedMs = 0, loading = 0, histAt = 0, view = null;
function segment(box, items, current, pick){
  box.textContent = "";
  items.forEach(function(it){
    var b = box.appendChild(el("button", "", it.name));
    b.type = "button";
    b.setAttribute("aria-pressed", it === current() ? "true" : "false");
    b.onclick = function(){
      pick(it);
      for(var i = 0; i < box.children.length; i++) box.children[i].setAttribute("aria-pressed", items[i] === current() ? "true" : "false");
    };
  });
}
function iso(ms){ return new Date(ms).toISOString(); }
/* Ask for `want` ms of history, or only for what is new since the last sample. */
function loadHistory(want){
  if(!pcTime) return;
  var fresh = want > loadedMs, got = [], run = ++loading;
  var from = fresh ? pcTime - want : samples.length ? samples[samples.length - 1][0] : pcTime - want;
  histAt = Date.now();
  if(fresh) $("plot").style.opacity = .5;
  (function page(query){
    get("/history?limit=2000&" + query, function(code, d){
      if(run !== loading) return;
      if(code !== 200 || !d || !d.samples){
        $("plot").style.opacity = "";
        if(code === 404) $("hist").hidden = true;   /* history is off on this PC */
        return;
      }
      d.samples.forEach(function(s){ got.push([Date.parse(s.t), s.cpuTemp, s.gpuTemp, s.cpuUsage, s.gpuUsage]); });
      if(d.nextCursor) return page("cursor=" + encodeURIComponent(d.nextCursor));
      samples = fresh ? got : samples.concat(got);
      if(fresh) loadedMs = want;
      while(samples.length && samples[0][0] < pcTime - loadedMs) samples.shift();
      $("plot").style.opacity = "";
      if(!kind) kind = samples.some(function(s){ return num(s[1]) || num(s[2]); }) ? KINDS[0] : KINDS[1];
      $("hist").hidden = !samples.length;
      segment($("kinds"), KINDS, function(){ return kind; }, function(k){ kind = k; draw(); });
      draw();
    });
  })("since=" + encodeURIComponent(iso(from)));
}
segment($("ranges"), RANGES, function(){ return range; }, function(r){
  range = r;
  if(r.ms > loadedMs) loadHistory(r.ms); else draw();
});
/* One point for each few pixels. It keeps the highest value, so a short peak never disappears. */
function points(col, from, bucket){
  var out = [], cur = null;
  samples.forEach(function(s){
    if(s[0] < from || !num(s[col])) return;
    var b = Math.floor(s[0] / bucket);
    if(cur && cur.b === b){ if(s[col] > cur.v){ cur.v = s[col]; cur.t = s[0]; } return; }
    cur = {b: b, t: s[0], v: s[col]};
    out.push(cur);
  });
  return out;
}
function draw(){
  var box = $("plot"), w = box.clientWidth, h = box.clientHeight;
  view = null;
  box.textContent = "";
  if(!w || !kind || $("hist").hidden) return;
  var end = Math.max(pcTime, samples.length ? samples[samples.length - 1][0] : 0), from = end - range.ms;
  var bucket = Math.max(STEP, range.ms / Math.min(300, w / 2)), all = [], keys = $("keys"), peaks = [];
  var lines = SERIES.map(function(s){ return {s: s, pts: points(kind[s.id], from, bucket)}; }).filter(function(l){ return l.pts.length; });
  keys.textContent = "";
  lines.forEach(function(l){
    var k = keys.appendChild(el("span")), top = l.pts[0];
    k.appendChild(el("i")).style.borderColor = css(l.s.id);
    k.appendChild(document.createTextNode(l.s.name));
    l.pts.forEach(function(p){ all.push(p.v); if(p.v > top.v) top = p; });
    peaks.push(l.s.name + " " + top.v.toFixed(0) + kind.unit + " at " + clock(top.t));
  });
  put($("peak"), lines.length ? "Highest in the last " + range.say + ": " + peaks.join(", ")
                              : "No " + kind.name.toLowerCase() + " readings in the last " + range.say);
  if(!lines.length) return;

  var lo = 0, hi = 100, step = 25;
  if(kind === KINDS[0]){
    lo = Math.floor((Math.min.apply(null, all) - 2) / 10) * 10;
    hi = Math.ceil((Math.max.apply(null, all) + 2) / 10) * 10;
    if(hi - lo < 30) hi = lo + 30;
    step = hi - lo > 50 ? 20 : 10;
    hi = lo + Math.ceil((hi - lo) / step) * step;
  }
  var L = 44, R = w - 8, T = 10, B = h - 26;
  function X(t){ return L + (t - from) / range.ms * (R - L); }
  function Y(v){ return B - (v - lo) / (hi - lo) * (B - T); }
  var s = svg("svg", {viewBox: "0 0 " + w + " " + h, role: "img", tabindex: 0, "aria-label": $("peak").textContent}, box);
  for(var v = lo; v <= hi; v += step){
    svg("line", {x1: L, x2: R, y1: Math.round(Y(v)) + .5, y2: Math.round(Y(v)) + .5, "class": "grid"}, s);
    svg("text", {x: L - 8, y: Y(v) + 4.5, "text-anchor": "end"}, s).textContent = v + (kind.unit === "%" ? "%" : "\u00b0");
  }
  var every = range.ms / 4 * (w < 420 ? 2 : 1), shift = new Date(end).getTimezoneOffset() * MIN;
  if(range.ms === 6 * HOUR) every = w < 420 ? 2 * HOUR : HOUR;
  for(var t = Math.ceil((from - shift) / every) * every + shift; t <= end; t += every){
    var x = X(t), anchor = x < L + 26 ? "start" : x > R - 26 ? "end" : "middle";
    svg("text", {x: x, y: h - 6, "text-anchor": anchor}, s).textContent = clock(t);
  }
  lines.forEach(function(l){
    var d = "", prev = null;
    l.pts.forEach(function(p){
      /* The PC was off or asleep: leave a gap instead of drawing across it. */
      var joined = prev && p.t - prev.t <= Math.max(4 * STEP, 2.5 * bucket);
      d += (joined ? "L" : prev ? "h.01M" : "M") + X(p.t).toFixed(1) + " " + Y(p.v).toFixed(1);
      prev = p;
    });
    svg("path", {d: d + "h.01", "class": "ln"}, s).style.stroke = css(l.s.id);
  });
  var hover = svg("g", {}, s), tip = box.appendChild(el("div", "tip"));
  tip.hidden = true;
  view = {lines: lines, X: X, Y: Y, from: from, L: L, R: R, T: T, B: B, w: w, hover: hover, tip: tip, t: null};
}
function nearest(pts, t){
  var best = pts[0];
  pts.forEach(function(p){ if(Math.abs(p.t - t) < Math.abs(best.t - t)) best = p; });
  return best;
}
function point(t){
  if(!view) return;
  view.hover.textContent = "";
  view.tip.hidden = t === null;
  view.t = t;
  if(t === null) return;
  var at = null;
  view.lines.forEach(function(l){ var p = nearest(l.pts, t); if(at === null || Math.abs(p.t - t) < Math.abs(at - t)) at = p.t; });
  view.t = at;
  var x = view.X(at);
  svg("line", {x1: x, x2: x, y1: view.T, y2: view.B, "class": "hair"}, view.hover);
  view.tip.textContent = "";
  view.tip.appendChild(el("div", "muted", clock(at)));
  view.lines.forEach(function(l){
    var p = nearest(l.pts, at);
    if(Math.abs(p.t - at) > Math.max(4 * STEP, range.ms / 100)) return;
    svg("circle", {cx: x, cy: view.Y(p.v), r: 5, "class": "dot"}, view.hover).style.fill = css(l.s.id);
    var row = view.tip.appendChild(el("div"));
    row.appendChild(el("i")).style.borderColor = css(l.s.id);
    row.appendChild(el("b", "", p.v.toFixed(0) + kind.unit));
    row.appendChild(el("span", "muted", l.s.name));
  });
  var tw = view.tip.offsetWidth;
  view.tip.style.left = Math.max(0, x + 12 + tw > view.w ? x - 12 - tw : x + 12) + "px";
}
(function(){
  var box = $("plot");
  function at(clientX){
    if(!view) return;
    var x = clientX - box.getBoundingClientRect().left;
    point(view.from + (Math.max(view.L, Math.min(view.R, x)) - view.L) / (view.R - view.L) * range.ms);
  }
  box.addEventListener("mousemove", function(e){ at(e.clientX); });
  box.addEventListener("mouseleave", function(){ point(null); });
  box.addEventListener("touchstart", function(e){ at(e.touches[0].clientX); });
  box.addEventListener("touchmove", function(e){ at(e.touches[0].clientX); });
  box.addEventListener("keydown", function(e){
    if(!view) return;
    var step = range.ms / 60, last = view.from + range.ms;
    if(e.key === "ArrowLeft") point(Math.max(view.from, (view.t === null ? last : view.t) - step));
    else if(e.key === "ArrowRight") point(Math.min(last, (view.t === null ? view.from : view.t) + step));
    else if(e.key === "Escape") point(null);
    else return;
    e.preventDefault();
  });
  var wait = 0;
  window.addEventListener("resize", function(){ clearTimeout(wait); wait = setTimeout(draw, 150); });
})();

/* ---- keep asking, but only while someone is looking ---- */
var timer = 0, busy = false, fails = 0;
function next(ms){ clearTimeout(timer); if(!document.hidden) timer = setTimeout(poll, ms); }
function poll(){
  if(busy) return;
  busy = true;
  var used = key;
  get("/snapshot", function(code, d){
    busy = false;
    if(used !== key) return next(0);
    if(code === 200 && d && d.cpu){
      fails = 0;
      snap = d;
      lastAt = Date.now();
      pcTime = Date.parse(d.timestamp) || lastAt;
      try { localStorage.setItem(KEY_NAME, key); } catch(e){}
      notice();
      state("Live", "live");
      $("main").hidden = false;
      $("main").className = "";
      render(d);
      if(!loadedMs ? Date.now() - histAt > 5000 : Date.now() - histAt > 30000) loadHistory(Math.max(loadedMs, range.ms));
      return next(1000);
    }
    if(code === 401){
      try { localStorage.removeItem(KEY_NAME); } catch(e){}
      $("main").hidden = true;
      state("Link stopped working", "lost");
      return notice("Get a new link", "Someone made a new link, or turned this page off. On the PC, open CoreGauge and go to Setup. The current link is under View in a browser.");
    }
    if(code === 503 && !snap){
      notice("CoreGauge is starting", "The first readings take a few seconds.");
      return next(1500);
    }
    fails++;
    if(fails > 1 || !snap){
      state("Not live", "lost");
      $("main").className = "stale";
      notice("Can't reach " + (pcName || "the PC"), (lastAt ? "The last reading is from " + clock(lastAt, true) + ". " : "")
        + "The PC may be off or asleep, or this device may be on another network. This page keeps trying.");
    }
    next(Math.min(10000, 1000 * fails));
  });
}
function start(){
  key = readKey();
  if(!key){
    state("Not connected");
    $("main").hidden = true;
    return notice("Open this page from its link", "On the PC, open CoreGauge and go to Setup. Scan the code under View in a browser, or copy the link from there.");
  }
  fails = 0;
  next(0);
}
document.addEventListener("visibilitychange", function(){ if(document.hidden) clearTimeout(timer); else if(key) next(0); });
window.addEventListener("hashchange", start);
start();
})();
</script>
</body>
</html>
"""


def _view_page_csp(page: str) -> str:
    """Only the page's own script and style may run, and it may only call this
    agent, so a hostile program name can't become code."""
    def digest(tag):
        inner = page.split(f"<{tag}>", 1)[1].split(f"</{tag}>", 1)[0]
        return "'sha256-" + base64.b64encode(hashlib.sha256(inner.encode("utf-8")).digest()).decode() + "'"
    return (f"default-src 'none'; script-src {digest('script')}; style-src {digest('style')}; "
            "img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'")


_VIEW_PAGE_BYTES = _VIEW_PAGE.encode("utf-8")
_VIEW_PAGE_CSP = _view_page_csp(_VIEW_PAGE)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Pulse Windows Agent")
    ap.add_argument("--pair", action="store_true",
                    help="start a 120 s 4-digit LAN pairing PIN on the running agent and exit")
    ap.add_argument("--relay-pair", action="store_true",
                    help="print a relay pairing code + link/QR for the phone and exit")
    ap.add_argument("--relay-devices", action="store_true",
                    help="list the phones paired through the relay (device tokens) and exit")
    ap.add_argument("--relay-revoke", type=int, metavar="ID",
                    help="revoke the relay device token with this id and exit")
    ap.add_argument("--view-link", action="store_true",
                    help="print the link and QR code of this PC's view-only browser page and exit")
    ap.add_argument("--new-view-link", action="store_true",
                    help="same, with a new link: every older one stops working")
    args = ap.parse_args(argv)
    config = load_config()
    if args.pair:
        return lan_pair(config)
    if args.relay_pair:
        return relay_pair(config)
    if args.relay_devices:
        return relay_devices(config)
    if args.relay_revoke is not None:
        return relay_revoke(config, args.relay_revoke)
    if args.view_link or args.new_view_link:
        return view_link(config, renew=args.new_view_link)
    bind_host = config.get("bindHost", "0.0.0.0")
    server = PulseServer((bind_host, int(config["port"])), Handler)
    server.config = config
    paired_devices = PairedDevices()
    server.paired_devices = paired_devices
    server.pairing_session = PairingSession()
    atexit.register(paired_devices.flush)
    sampler = Sampler(config)
    server.sampler = sampler
    sampler.start()

    agent_id = _load_agent_id()
    server.agent_id = agent_id
    recorder = HistoryRecorder(sampler, config, agent_id)
    server.history = recorder
    if recorder.enabled:
        recorder.start()
        atexit.register(recorder.stop)
    else:
        log("history: disabled by config (historyEnabled)")

    def _restart_sampler():
        # Swap the SERVER's reference, not just a local: HTTP handlers read
        # self.server.sampler on every request, so a stale reference would
        # keep serving the dead sampler's frozen (or None) snapshot forever —
        # exactly what the watchdog exists to prevent. Carry the last good
        # snapshot over so clients see <=1 tick of slightly-old data instead
        # of errors while the fresh sampler collects.
        new = Sampler(config)
        old = server.sampler
        if old is not None and old.snapshot is not None:
            new.snapshot = old.snapshot
        new.start()
        server.sampler = new
        log("sampler restarted — server.sampler now serves the fresh instance")

    # The probe follows server.sampler (not the first instance), so repeated
    # deaths are handled and every fresh instance takes over immediately.
    watchdog = threading.Thread(
        target=sampler_watchdog,
        args=(lambda: server.sampler.is_alive(), _restart_sampler),
        kwargs={"interval": SAMPLER_WATCHDOG_INTERVAL},
        daemon=True, name="pulse-sampler-watchdog")
    watchdog.start()

    display_ip = lan_ip()

    log(f"Pulse agent v1 listening on {bind_host}:{config['port']} (try http://{display_ip}:{config['port']}/health)")
    log(f"token is in {CONFIG_PATH} — share it only with your devices")
    relay = None
    if config.get("relayEnabled"):
        log(f"relay: enabled -> {config['relayUrl']}  agentId={agent_id}  "
            f"agent secret: {'present' if _relay_secret() else 'absent (will register on first connect)'}")
        log("relay: to pair a phone run:  python agent.py --relay-pair")
        relay = RelayClient(config, agent_id)
        server.relay = relay  # /health advertises relay state via this
        recorder.on_event = relay.notify
        relay.start()
    discovery = None
    if config.get("discoveryEnabled"):
        discovery = Discovery(socket.gethostname(), int(config["port"]), agent_id, bind_host)
        discovery.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("shutting down")
        if relay:
            relay.stop()
        if discovery:
            discovery.stop()
        paired_devices.flush()
        server.shutdown()
    return 0


def lan_ip() -> str:
    """Best-guess primary LAN IPv4 (prefer private RFC1918 ranges over
    Tailscale/CGNAT/virtual adapters so the logged URL is actually usable)."""
    import socket
    best = "127.0.0.1"
    try:
        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family != socket.AF_INET:
                    continue
                ip = a.address
                if ip.startswith("127."):
                    continue
                if ip.startswith(("192.168.", "10.")) or ip.startswith("172."):
                    # 172.16-31.x is private; others are not, but close enough
                    if ip.startswith("172.") and not (
                        16 <= int(ip.split(".")[1]) <= 31 if ip.split(".")[1].isdigit() else False
                    ):
                        continue
                    best = ip
                    if ip.startswith("192.168."):
                        return best  # strongest signal, take it
    except Exception:
        pass
    return best


if __name__ == "__main__":
    sys.exit(main())