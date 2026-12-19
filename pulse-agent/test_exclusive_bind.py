"""r22 pointer d: the exclusive-bind guard (Windows port hijack).

On Windows a second process CAN bind a port that is already LISTENing if
it sets SO_REUSEADDR first — the classic hijack pitfall (an attacker
process shadowing the agent's port and harvesting tokens/telemetry).
PulseServer therefore sets SO_EXCLUSIVEADDRUSE (a Windows-only constant)
and keeps allow_reuse_address False, so a second bind fails even when the
attacker sets SO_REUSEADDR.

The attacking socket sets SO_REUSEADDR BEFORE binding (the actual hijack
case): a plain second bind proves nothing on its own. On non-Windows
platforms SO_EXCLUSIVEADDRUSE does not exist and a second LISTEN bind
already fails for other reasons — the test would be a false pass, so it
skips there.

Run directly: python test_exclusive_bind.py  (exit 0 = green, 1 = failures)
"""
import importlib.util
import os
import socket
import sys
import threading
from importlib.machinery import SourceFileLoader

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_PY = os.environ.get("PULSE_AGENT_PY") or os.path.join(HERE, "agent.py")

loader = SourceFileLoader("pulse_agent_under_test", AGENT_PY)
spec = importlib.util.spec_from_loader("pulse_agent_under_test", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)

FAILS = []


def check(cond, label):
    if cond:
        print(f"PASS {label}")
    else:
        print(f"FAIL {label}")
        FAILS.append(label)


if sys.platform != "win32":
    print("SKIP: SO_EXCLUSIVEADDRUSE is Windows-only "
          "(a second LISTEN bind fails on this platform anyway)")
    sys.exit(0)

check(mod.PulseServer.allow_reuse_address is False,
      "PulseServer.allow_reuse_address is False")

server = mod.PulseServer(("127.0.0.1", 0), mod.Handler)
addr = server.server_address
t = threading.Thread(target=server.serve_forever, daemon=True)
t.start()
try:
    probe = socket.create_connection(addr, timeout=2)
    probe.close()
    check("server listening on ephemeral port", True)

    # the attacker: SO_REUSEADDR set BEFORE bind (the real hijack case)
    atk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    atk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    hijacked = False
    try:
        atk.bind(addr)  # must raise under SO_EXCLUSIVEADDRUSE
        hijacked = True
    except OSError:
        pass
    finally:
        atk.close()
    check("second bind with SO_REUSEADDR FAILS (hijack blocked)",
          not hijacked)

    probe = socket.create_connection(addr, timeout=2)
    probe.close()
    check("original server still listening after failed hijack", True)
finally:
    server.shutdown()
    server.server_close()

print()
if FAILS:
    print(f"{len(FAILS)} FAILURE(S)")
    sys.exit(1)
print("ALL PASS")
