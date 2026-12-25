#!/usr/bin/env python3
"""Pulse Agent — distribution entry point (the .exe wrapper).

Dynamic first-run setup for client PCs:
  1. Ensures the Windows Firewall inbound rule for the agent port,
     self-elevating through one UAC prompt if the rule is missing.
  2. Prints connection info so the owner can pair the Pulse app.
  3. Boots agent.main() — which generates config.json (random token)
     next to the .exe on first run.

Flags:
  --install-firewall   internal: add the firewall rule and exit (runs elevated)
  --check-firewall     report rule status and exit (no changes, no serving)
Env:
  PULSE_NO_ELEVATE=1   never trigger UAC (testing); report instead
"""

import ctypes
import json
import os
import subprocess
import sys
import threading
import time

import agent  # bundled with the exe; module-level code is side-effect free

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
# Absolute path: add_rule runs elevated. Its output is decoded with
# errors="replace" because localized Windows prints in the OEM codepage, which
# the default decoder can reject (that used to crash the agent at startup).
NETSH = agent._system32("netsh.exe")


def app_dir() -> str:
    """Directory the user sees: next to the .exe when frozen, else next to sources.
    A Store install keeps its data in the per-user folder instead."""
    if agent.STORE_DATA_DIR:
        return agent.STORE_DATA_DIR
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def configured_port() -> int:
    try:
        with open(os.path.join(app_dir(), "config.json"), encoding="utf-8-sig") as f:
            return int(json.load(f).get("port", 8770))
    except (OSError, ValueError, TypeError, AttributeError):
        return 8770


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def rule_name(port: int) -> str:
    # Same naming scheme as FIX_FIREWALL.bat so existing installs don't
    # end up with duplicate rules.
    return f"Pulse Agent ({port})"


# Lets phones on the same network ask "which PCs run CoreGauge?" (mDNS).
DISCOVERY_RULE = "Pulse Agent discovery"


def rule_exists(port: int) -> bool:
    return _rule_exists(rule_name(port))


def _rule_exists(name: str) -> bool:
    try:
        res = subprocess.run(
            [NETSH, "advfirewall", "firewall", "show", "rule", f"name={name}"],
            capture_output=True, text=True, errors="replace", timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
        return name.lower() in (res.stdout or "").lower()
    except (OSError, subprocess.SubprocessError):
        return False


def add_rule(port: int) -> bool:
    """Add whichever of our two rules is missing; True when the port is open.
    Without the discovery rule the phone can still pair by QR code or address."""
    if not _rule_exists(DISCOVERY_RULE):
        _add_rule(DISCOVERY_RULE, "protocol=UDP", "localport=5353", "remoteip=localsubnet")
    return rule_exists(port) or _add_rule(rule_name(port), "protocol=TCP", f"localport={port}")


def _add_rule(name: str, *match: str) -> bool:
    try:
        res = subprocess.run(
            [NETSH, "advfirewall", "firewall", "add", "rule",
             f"name={name}", "dir=in", "action=allow", *match],
            capture_output=True, text=True, errors="replace", timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def elevate_and_add(port: int, wait_for: str) -> bool:
    """Re-launch ourselves elevated (one UAC prompt), wait for rule `wait_for`."""
    if os.environ.get("PULSE_NO_ELEVATE"):
        print("[firewall] PULSE_NO_ELEVATE is set — skipping the UAC prompt.")
        print("[firewall] NOTE: without the rule, LAN devices may not reach the agent.")
        return False
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, "--install-firewall"
    else:
        exe, params = sys.executable, f'"{os.path.abspath(__file__)}" --install-firewall'
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, app_dir(), 1)
    except OSError:
        return False
    if rc <= 32:  # ShellExecuteW returns >32 on success (e.g. user declined UAC)
        return False
    for _ in range(90):  # wait up to 90 s for the elevated child to land the rule
        time.sleep(1)
        if _rule_exists(wait_for):
            return True
    return False


def ensure_firewall(port: int) -> None:
    if agent.STORE_DATA_DIR:
        return  # the package manifest declares the rule; no UAC prompt needed
    if rule_exists(port):
        print(f"[firewall] rule '{rule_name(port)}' present — OK")
        # In the background: an unanswered prompt must never keep the agent down.
        threading.Thread(target=ensure_discovery_rule, args=(port,), daemon=True).start()
        return
    print(f"[firewall] rule missing — adding it (one UAC prompt may appear)...")
    ok = add_rule(port) if is_admin() else elevate_and_add(port, rule_name(port))
    if ok:
        print("[firewall] rule added — LAN devices can reach the agent")
    else:
        print("[firewall] WARNING: could not add the rule automatically.")
        print("[firewall]        Re-run as administrator, or use FIX_FIREWALL.bat.")
        print("[firewall]        Serving anyway — localhost still works.")


def ensure_discovery_rule(port: int) -> None:
    """Installs from before LAN discovery have only the port rule. Ask for the
    second one a single time: it is a convenience, not worth a prompt per start."""
    asked = os.path.join(app_dir(), "discovery_rule_asked")
    if (not agent.load_config().get("discoveryEnabled") or os.path.exists(asked)
            or _rule_exists(DISCOVERY_RULE)):
        return
    try:
        open(asked, "w").close()
    except OSError:
        return  # could not remember having asked, so don't ask
    if not (add_rule(port) if is_admin() else elevate_and_add(port, DISCOVERY_RULE)):
        print("[firewall] discovery rule not added — pair with the QR code or IP address.")


def main() -> None:
    argv = sys.argv[1:]
    port = configured_port()

    if "--install-firewall" in argv:
        ok = add_rule(port)
        print(f"rule add: {'OK' if ok else 'FAILED'}")
        sys.exit(0 if ok else 1)

    if "--check-firewall" in argv:
        present = rule_exists(port)
        print(f"rule '{rule_name(port)}': {'present' if present else 'MISSING'}")
        sys.exit(0 if present else 1)

    if any(a.startswith("--relay-") or a.endswith("-link") for a in argv):
        agent.main()  # one-shot (--relay-pair/-devices/-revoke, --view-link): no firewall prompt or serve banner
        return

    ensure_firewall(port)

    ip = "this machine"
    try:
        ip = agent.lan_ip()
    except Exception:
        pass
    print("=" * 64)
    print(f"  CoreGauge agent running — pair the CoreGauge app with:")
    print(f"      http://{ip}:{port}/health")
    print(f"  The connection token is in config.json next to this program.")
    print(f"  Keep this window open while you use the app.")
    print("=" * 64)
    agent.main()


if __name__ == "__main__":
    main()