#!/usr/bin/env python3
"""Pulse sensor sidecar — elevated bridge that feeds AMD Ryzen CPU temperature
to the local Pulse agent.

WHY (investigated 2026-12-13, Ryzen 7 5700X3D desktop)
    Windows exposes NO user-mode API for Ryzen package temperature on
    desktops: no ACPI thermal zones (MSAcpi_ThermalZoneTemperature
    unsupported), no root\\wmi temperature classes, no "Thermal Zone
    Information" perf-counter instances, and psutil exports nothing on
    Windows. Every monitoring tool that shows CPU temp here reads a kernel
    driver. AMD's official free route is its Ryzen Master driver stack, and
    Pulse stays standalone (no HWiNFO/Afterburner-style third-party apps or
    shared-memory scraping), so this sidecar talks to the AMD Ryzen Master
    SDK already on the machine (C:\\Program Files\\AMD\\RyzenMasterSDK) using
    AMD's own prebuilt reader CLI — AMD-compiled code makes the SDK/driver
    calls, we parse one number and sanity-check it. The 2024 OC SDK deprecated
    the direct GetCurrentTemperature API ("Use GetPMTableData"), so the reader
    tries GetPMTableData first (its dump carries a "GetCurrentTemperature ...
    %.2f Celsius" line) and falls back to the legacy API on older SDKs:

        AMDRyzenMasterCLI.exe -a GetPMTableData   ->  "... X Celsius"

    The AMD driver (AMDRyzenMasterDriver, signed, from the SDK's bin\\*.inf)
    answers ONLY elevated processes — hence this sidecar runs elevated at
    logon via Task Scheduler task "PulseSensorSidecar"
    (tools\\install-sidecar-task.ps1; one admin approval installs the driver
    service + the task).

ENDPOINTS (bind 127.0.0.1 only; read-only; no auth — localhost, nothing sensitive)
    GET /health  {"ok":true,"role":"pulse-sensor-sidecar","elevated":bool,
                  "driverInstalled":bool,"driverService":str|null,
                  "cliPresent":bool}
    GET /sensors {"ok":true,"cpuTempC":float|null,"source":"amd-rm-sdk-cli",
                  "updatedAt":epoch_s|null,"detail":str}

BEHAVIOR
    - Refreshes at most every REFRESH_S by spawning the CLI (~0.2-0.5 s).
    - Driver service missing or CLI failure -> keeps serving null and
      re-checks every RECHECK_S; installing the driver later activates
      temps without a reboot. Error lines throttled to 1/min in
      sensor_sidecar.log (state changes always logged).
    - Port busy -> exit 1 (single instance; the scheduled task owns restarts).

DIAGNOSTICS
    pythonw sensor_sidecar.py --probe
        prints elevation/driver/CLI presence and one live read attempt.
"""

import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import winreg
except ImportError:  # non-Windows: sidecar is a no-op server (dev boxes)
    winreg = None

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "sensor_sidecar.log")

SDK_ROOT = os.environ.get("PULSE_RM_SDK", r"C:\Program Files\AMD\RyzenMasterSDK")
CLI_PATH = os.path.join(SDK_ROOT, "AMDRyzenMasterCLI", "bin-prebuilt",
                        "AMDRyzenMasterCLI.exe")
SDK_BIN = os.path.join(SDK_ROOT, "bin")
DRIVER_INF = os.path.join(SDK_BIN, "AMDRyzenMasterDriver.inf")
# Service name varies by SDK version (INF AddService line): V16 in the old
# monitoring SDK, V29 in the 2024 OC SDK, ... so detect rather than hardcode.
DRIVER_SVC_PREFIX = "AMDRyzenMasterDriver"
PORT = int(os.environ.get("PULSE_SENSOR_PORT", "8771"))

REFRESH_S = 3.0     # max CLI spawn rate (agent caches on its side anyway)
RECHECK_S = 30.0    # re-check driver/CLI presence while unavailable
ERR_LOG_S = 60.0    # throttle repeated error logging
LOG_MAX_BYTES = 1024 * 1024  # rotate sensor_sidecar.log once it reaches this size
TEMP_MIN, TEMP_MAX = 5.0, 115.0  # plausibility window for the parsed value
CLI_TIMEOUT_S = 15.0
LOOP_S = 0.5
# CLI API order: the 2024 OC SDK (driver V29) deprecated the direct
# GetCurrentTemperature API ("Use GetPMTableData"); GetPMTableData dumps the
# power-management table whose "GetCurrentTemperature ... %.2f Celsius" line
# carries the package temp. Older monitoring SDKs lack GetPMTableData, so
# keep the legacy API as a fallback for client machines on other SDK builds.
CLI_APIS = ("GetPMTableData", "GetCurrentTemperature")

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_state_lock = threading.Lock()
_state = {"temp": None, "updatedAt": None, "detail": "starting"}
_last_err_log = 0.0
_log_lock = threading.Lock()

_TEMP_RE = re.compile(r"(-?\d{1,3}(?:\.\d+)?)\s*Celsius")


def log(msg):
    with _log_lock:
        try:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) >= LOG_MAX_BYTES:
                os.replace(LOG_PATH, LOG_PATH + ".1")
        except OSError:
            pass
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        except OSError:
            pass


def is_elevated():
    if os.name != "nt":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def driver_service_name():
    """Installed AMD RM driver service name (V-suffixed, version varies by
    SDK release) or None. Registry scan beats hardcoding: V16 (monitoring
    SDK), V29 (2024 OC SDK), ..."""
    if winreg is None:
        return None
    found = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Services") as k:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                if name.startswith(DRIVER_SVC_PREFIX):
                    found.append(name)
    except OSError:
        return None
    if not found:
        return None

    def vnum(n):
        m = re.search(r"V(\d+)$", n)
        return int(m.group(1)) if m else -1

    return max(found, key=vnum)


def _cli_cwd():
    """The CLI statically imports Device.dll/Platform.dll; the loader searches
    the exe dir first, then the cwd. Use whichever folder actually has them."""
    for d in (os.path.dirname(CLI_PATH), SDK_BIN):
        if os.path.isfile(os.path.join(d, "Device.dll")):
            return d
    return os.path.dirname(CLI_PATH)


def _decode_out(raw):
    """_tprintf is a wide printf: piped output may be UTF-16LE (null bytes
    between ASCII chars). Decode accordingly so the regex can match."""
    if not raw:
        return ""
    if b"\x00" in raw[:128]:
        try:
            return raw.decode("utf-16-le", "replace")
        except Exception:
            pass
    return raw.decode("utf-8", "replace")


def _run_cli(api):
    """Spawn AMD's CLI once with one API keyword; bounded Popen, never raises."""
    try:
        proc = subprocess.Popen(
            [CLI_PATH, "-a", api], cwd=_cli_cwd(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError as exc:
        return None, "cli-spawn-failed:%s" % exc
    try:
        stdout_b, stderr_b = proc.communicate(timeout=CLI_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.communicate(timeout=1)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        return None, "cli-timeout(>%ss):%s" % (CLI_TIMEOUT_S, api)
    except (OSError, ValueError) as exc:
        return None, "cli-spawn-failed:%s" % exc
    out = _decode_out(stdout_b or b"") + "\n" + _decode_out(stderr_b or b"")
    m = _TEMP_RE.search(out)
    if m:
        t = float(m.group(1))
        if TEMP_MIN <= t <= TEMP_MAX:
            return round(t, 1), "ok"
        return None, "implausible-value:%s:%s" % (t, api)
    tail = " ".join(out.split())[-160:]
    return None, "cli-no-reading:%s:%s" % (api, tail or "rc=%s" % proc.returncode)


def read_temperature():
    """Try each CLI API in order; return (temp_or_None, detail_str)."""
    if not os.path.isfile(CLI_PATH):
        return None, "sdk-cli-missing:%s" % CLI_PATH
    details = []
    for api in CLI_APIS:
        t, why = _run_cli(api)
        if t is not None:
            return t, why
        details.append(why)
    return None, " | ".join(details)[:300]


def reader_loop():
    global _last_err_log
    last_read = 0.0
    last_kind = None      # "ok" | error-detail string
    last_ok_temp = None
    last_check = None     # when driver/CLI presence was last looked up
    svc, cli_ok = None, False
    while True:
        now = time.time()
        # The driver lookup walks every registered service: do it every
        # RECHECK_S, not on every LOOP_S tick.
        if last_check is None or not 0 <= now - last_check < RECHECK_S:
            last_check = now
            svc = driver_service_name()
            cli_ok = os.path.isfile(CLI_PATH)
        drv_ok = svc is not None
        temp = None
        detail = "unavailable(driverService=%s,cliPresent=%s)" % (svc, cli_ok)
        read_now = False
        if drv_ok and cli_ok:
            if now - last_read >= REFRESH_S:
                last_read = now
                read_now = True
                temp, detail = read_temperature()
                if temp is not None:
                    detail = "ok"
            else:
                # between refreshes: keep serving the last reading instead of
                # flickering to null (clients poll faster than REFRESH_S)
                with _state_lock:
                    temp, detail = _state["temp"], _state["detail"]
        with _state_lock:
            _state["temp"] = temp
            _state["detail"] = detail
            if read_now and temp is not None:
                _state["updatedAt"] = now
        # logging: transitions + ok-value drift >=1°C + throttled repeats
        if temp is not None:
            kind, val = "ok", temp
        else:
            kind, val = "err", detail
        if kind != last_kind:
            last_kind = kind
            if kind == "ok":
                last_ok_temp = val
                log("cpu temp %s C (source amd-rm-sdk-cli)" % val)
            else:
                _last_err_log = now
                log("unavailable: %s" % val)
        elif kind == "ok" and (last_ok_temp is None
                               or abs(val - last_ok_temp) >= 1.0):
            last_ok_temp = val
            log("cpu temp %s C" % val)
        elif kind == "err" and now - _last_err_log >= ERR_LOG_S:
            _last_err_log = now
            log("still unavailable: %s" % val)
        time.sleep(LOOP_S)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            svc = driver_service_name()
            body = {"ok": True, "role": "pulse-sensor-sidecar",
                    "elevated": is_elevated(),
                    "driverInstalled": svc is not None,
                    "driverService": svc,
                    "cliPresent": os.path.isfile(CLI_PATH)}
        elif path == "/sensors":
            with _state_lock:
                body = {"ok": True, "source": "amd-rm-sdk-cli",
                        "cpuTempC": _state["temp"],
                        "updatedAt": _state["updatedAt"],
                        "detail": _state["detail"]}
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        raw = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except BrokenPipeError:
            pass

    def log_message(self, fmt, *args):  # quiet: no per-request logging
        pass


def probe():
    svc = driver_service_name()
    drv = svc is not None
    cli = os.path.isfile(CLI_PATH)
    info = {"elevated": is_elevated(), "driverInstalled": drv,
            "driverService": svc,
            "cliPresent": cli, "cliPath": CLI_PATH, "cliCwd": _cli_cwd(),
            "driverInf": DRIVER_INF, "driverInfPresent": os.path.isfile(DRIVER_INF)}
    print(json.dumps(info, indent=1))
    if drv and cli:
        t, why = read_temperature()
        print(json.dumps({"read": {"cpuTempC": t, "detail": why}}))
    else:
        print(json.dumps({"read": None,
                          "note": "driver/CLI missing — run tools\\"
                                  "install-sidecar-task.ps1 as admin"}))


def main(argv):
    if "--probe" in argv:
        probe()
        return 0
    log("sidecar starting pid=%s elevated=%s port=%s"
        % (os.getpid(), is_elevated(), PORT))
    if not is_elevated():
        log("WARNING: not elevated — the AMD driver refuses non-admin readers; "
            "temps stay null until the sidecar runs elevated (Task Scheduler "
            "task PulseSensorSidecar)")
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as exc:
        log("cannot bind 127.0.0.1:%s (%s) — another sidecar owns the port?"
            % (PORT, exc))
        return 1
    threading.Thread(target=reader_loop, daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        log("sidecar stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))