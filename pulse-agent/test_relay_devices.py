"""R-6b: --relay-devices / --relay-revoke / --relay-pair Ctrl-C revoke, with _relay_http stubbed."""
import builtins, io, os, sys, contextlib
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import agent as A

CFG = {"relayUrl": "https://relay.test", "token": "t", "port": 8790}
calls = []
replies = {}
A._relay_secret = lambda: "sec"
A._load_agent_id = lambda: "aid"
A.shutil.which = lambda _: None  # no qrencode
A.lan_ip = lambda: "10.0.0.2"
def fake_http(base, method, path, headers, body=None):
    calls.append((method, path, headers["Authorization"]))
    return replies[(method, path)]
A._relay_http = fake_http

def run(fn, *a, stdin_exc=None):
    calls.clear(); out = io.StringIO()
    def fake_input(_=""):
        raise stdin_exc
    old = builtins.input; builtins.input = fake_input
    try:
        with contextlib.redirect_stdout(out):
            rc = fn(CFG, *a)
    finally:
        builtins.input = old
    return rc, out.getvalue()

replies[("GET", "/agent/device-tokens")] = (200, [
    {"id": 7, "label": "iPhone", "createdAt": 1766000000, "lastUsedAt": None, "revoked": False},
    {"id": 8, "label": "iPad", "createdAt": 1766000000, "lastUsedAt": 1766100000, "revoked": True}])
rc, out = run(A.relay_devices)
assert rc == 0 and "never" in out and "revoked" in out and "active" in out, out
assert calls == [("GET", "/agent/device-tokens", "Bearer sec")]

replies[("DELETE", "/agent/device-tokens/7")] = (200, {"ok": True})
replies[("DELETE", "/agent/device-tokens/9")] = (404, {"error": "device token not found"})
assert run(A.relay_revoke, 7)[0] == 0
rc, out = run(A.relay_revoke, 9)
assert rc == 1 and "404" in out, out

replies[("POST", "/agent/device-tokens")] = (201, {"ok": True, "deviceToken": "dt", "deviceTokenId": 7})
rc, out = run(A.relay_pair, stdin_exc=KeyboardInterrupt)
assert rc == 0 and "Device token id: 7" in out and "revoked" in out, out
assert calls[-1][:2] == ("DELETE", "/agent/device-tokens/7"), calls
rc, out = run(A.relay_pair, stdin_exc=EOFError)
assert rc == 0 and [c[0] for c in calls] == ["POST"], calls

A._relay_secret = lambda: None
assert run(A.relay_devices)[0] == 1
print("test_relay_devices: all ok")
