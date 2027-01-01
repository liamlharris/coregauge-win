"""End-to-end HTTP endpoint tests for LAN 4-digit PIN pairing.

Exercises a real PulseServer bound to an ephemeral loopback port (port 0) with
an injected monotonic clock on PairingSession (so 120 s expiry and 60 s
cooldown are tested deterministically without sleeping), plus a short-timeout
Handler instance for 408 stalled-body coverage and a non-loopback client
address wrapper for POST /pair/start loopback enforcement.

Covers:
  - Canonical PBKDF2-HMAC-SHA256 pairing proof vector
  - GET /pair/discover shape, no auth needed, never exposes `code`/`token`,
    exposes 32-hex `pairNonce` ONLY while pairing=True, clears on expiry/
    consumption/lockout, no `note_activity()`
  - Relay-proxy 403 (`pairing is LAN-only`) on all `/pair*` routes
  - POST /pair/start non-loopback 403 (`loopback only`), loopback IPv6/IPv4
    acceptance, 401 (`unauthorized`), empty body `{}` handling, cooldown reset
  - POST /pair plaintext `code` 400 (`host-bound pairing proof required`),
    invalid proof/nonce/label format 400 (before attempt counting), stale nonce
    403 (`pairing session changed`, burns 0 attempts), forwarded proof bound to
    wrong IP rejected via `getsockname()`, wrong proof 1..4 -> 401 with
    remainingAttempts, 5th wrong -> 429 + 60 s cooldown, expiry -> 403,
    one-shot reuse -> 403
  - 64-hex token works on GET /snapshot (and stops working after revoke)
  - paired_devices.json holds only SHA-256 (never plaintext); agent.log never
    contains any PIN, proof, plaintext token, relay deviceToken, or view key
  - Framing errors on /pair* (400 TE/CL, 413 body too large, 408 request
    timeout, connection closed) and bad JSON messages (malformed JSON,
    non-object JSON, deep nesting)
  - Best-effort inline relay deviceToken mint (201 appends relayUrl +
    deviceToken, persists deviceTokenId; failure is non-fatal), scoped
    POST /relay/device-token recording, and full POST /pair/revoke (relay
    DELETE 200/404/502 + view_key.json rotation only when present)
  - `--pair` CLI (`lan_pair`)

Usage:  python test_pairing_endpoints.py
"""
import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import agent as A

PASS = FAIL = 0

UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
PIN4_RE = re.compile(r"^[0-9]{4}$")

CANON_NONCE = "0123456789abcdef0123456789abcdef"
CANON_PROOF = "5370e76677509f3df70396271b01189999a9fee18c0e10dd6ea07748a04115b0"
OTHER_NONCE = "fedcba9876543210fedcba9876543210"
BAD_PROOF = "0" * 64


def proof_for(pin, ip, port, nonce):
    return A.compute_pairing_proof(pin, ip, port, nonce)


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS  %s" % name)
    else:
        FAIL += 1
        print("FAIL  %s  %s" % (name, detail))


def http_req(port, method, path, body=None, headers=None, raw_body=None, timeout=5):
    """Send an HTTP/1.1 request and return (status, parsed_json_or_raw, headers_dict)."""
    hdrs = dict(headers or {})
    if raw_body is not None:
        data = raw_body
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    else:
        data = None
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        return resp.status, parsed, resp_hdrs
    finally:
        conn.close()


def raw_exchange(port, payload: bytes, timeout=5):
    """Send raw HTTP bytes and read until server closes (EOF) or timeout.
    Returns (status_code_or_None, headers_dict, parsed_json_or_raw, closed_cleanly)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.settimeout(timeout)
    chunks = []
    closed = False
    try:
        s.sendall(payload)
        while True:
            try:
                buf = s.recv(4096)
            except (socket.timeout, TimeoutError):
                break
            if not buf:
                closed = True
                break
            chunks.append(buf)
    finally:
        try:
            s.close()
        except OSError:
            pass
    data = b"".join(chunks)
    if b"\r\n\r\n" not in data:
        return None, {}, data.decode("utf-8", "replace"), closed
    head, body = data.split(b"\r\n\r\n", 1)
    lines = head.decode("iso-8859-1", "replace").split("\r\n")
    status = None
    if lines and len(lines[0].split(" ")) >= 2:
        try:
            status = int(lines[0].split(" ")[1])
        except ValueError:
            status = None
    hdrs = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    try:
        parsed = json.loads(body.decode("utf-8")) if body else None
    except ValueError:
        parsed = body.decode("utf-8", "replace")
    return status, hdrs, parsed, closed


class SpoofedClientServer(A.PulseServer):
    """PulseServer subclass that overrides client_address handed to Handler
    without modifying Handler itself — lets us exercise Handler._pair_start's
    real loopback check over real TCP."""

    def __init__(self, server_address, handler_cls, spoof_ip: str):
        self.spoof_ip = spoof_ip
        super().__init__(server_address, handler_cls)

    def finish_request(self, request, client_address):
        self.RequestHandlerClass(
            request, (self.spoof_ip, client_address[1]), self
        )


def make_server(tmpdir, *, master_token, agent_id, clock, wall,
                handler_cls=A.Handler, spoof_ip=None, relay=None,
                relay_enabled=False, relay_url="https://relay.test"):
    activity_calls = [0]

    def note_activity():
        activity_calls[0] += 1

    fake_sampler = SimpleNamespace(
        _pc_name="TestPC",
        _is_live=lambda: True,
        note_activity=note_activity,
        snapshot={
            "schema": 1,
            "timestamp": "2026-12-31T00:00:00Z",
            "pcName": "TestPC",
            "processes": [],
        },
        snapshot_age=lambda: 0.0,
    )
    devices_path = os.path.join(tmpdir, "paired_devices.json")
    store = A.PairedDevices(path=devices_path, clock=clock, wall=wall)
    session = A.PairingSession(clock=clock)
    if spoof_ip is not None:
        srv = SpoofedClientServer(("127.0.0.1", 0), handler_cls, spoof_ip)
    else:
        srv = A.PulseServer(("127.0.0.1", 0), handler_cls)
    srv.config = {
        "token": master_token,
        "port": srv.server_address[1],
        "bindHost": "127.0.0.1",
        "webViewer": False,
        "relayEnabled": relay_enabled,
        "relayUrl": relay_url,
    }
    srv.sampler = fake_sampler
    srv.paired_devices = store
    srv.pairing_session = session
    srv.agent_id = agent_id
    if relay is not None:
        srv.relay = relay
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t, activity_calls, devices_path


def main():
    tmpdir = tempfile.mkdtemp(prefix="pulse_pair_ep_")
    old_log_path = A.LOG_PATH
    old_view_key_path = A.VIEW_KEY_PATH
    A.LOG_PATH = os.path.join(tmpdir, "agent.log")
    A.VIEW_KEY_PATH = os.path.join(tmpdir, "view_key.json")
    mono = [10000.0]
    wall = [1767200000.0]
    clock = lambda: mono[0]  # noqa: E731
    wall_fn = lambda: wall[0]  # noqa: E731

    master_token = "master-token-ep-test-" + "7" * 32
    agent_id = "11111111-2222-4333-8444-555555555555"
    secrets_seen = []

    srv, _t, activity, devices_path = make_server(
        tmpdir,
        master_token=master_token,
        agent_id=agent_id,
        clock=clock,
        wall=wall_fn,
    )
    port = srv.server_address[1]

    class ShortTimeoutHandler(A.Handler):
        timeout = 0.4

    t_tmpdir = tempfile.mkdtemp(prefix="pulse_pair_to_")
    srv_to, _, _, _ = make_server(
        t_tmpdir,
        master_token=master_token,
        agent_id=agent_id,
        clock=clock,
        wall=wall_fn,
        handler_cls=ShortTimeoutHandler,
    )
    port_to = srv_to.server_address[1]

    nl_tmpdir = tempfile.mkdtemp(prefix="pulse_pair_nl_")
    srv_nl, _, _, _ = make_server(
        nl_tmpdir,
        master_token=master_token,
        agent_id=agent_id,
        clock=clock,
        wall=wall_fn,
        spoof_ip="192.168.1.50",
    )
    port_nl = srv_nl.server_address[1]

    v6_tmpdir = tempfile.mkdtemp(prefix="pulse_pair_v6_")
    srv_v6, _, _, _ = make_server(
        v6_tmpdir,
        master_token=master_token,
        agent_id=agent_id,
        clock=clock,
        wall=wall_fn,
        spoof_ip="::ffff:127.0.0.1",
    )
    port_v6 = srv_v6.server_address[1]

    def discover_nonce(p=port):
        st_d, d_d, _ = http_req(p, "GET", "/pair/discover")
        assert st_d == 200 and d_d.get("pairing") is True, (st_d, d_d)
        return d_d["pairNonce"]

    try:
        # ---- 0. Canonical PBKDF2-HMAC-SHA256 vector ----
        check(
            "canonical PBKDF2-HMAC-SHA256 pairing proof vector matches",
            proof_for("0482", "192.168.1.50", 8770, CANON_NONCE) == CANON_PROOF
            and proof_for("0482", "::ffff:192.168.1.50", 8770, CANON_NONCE) == CANON_PROOF,
        )

        # ---- 1. GET /pair/discover: idle shape, no auth, no code/pairNonce, no activity ----
        st, d, _ = http_req(port, "GET", "/pair/discover")
        check("discover idle -> 200 without auth", st == 200, (st, d))
        check(
            "discover idle exact keys {ok,version,pcName,agentId,pairing,expiresIn} (no pairNonce)",
            isinstance(d, dict)
            and set(d.keys()) == {"ok", "version", "pcName", "agentId", "pairing", "expiresIn"},
            d,
        )
        check(
            "discover idle values + never exposes code/token/pairNonce",
            isinstance(d, dict)
            and d.get("ok") is True
            and d.get("version") == 1
            and d.get("pcName") == "TestPC"
            and d.get("agentId") == agent_id
            and d.get("pairing") is False
            and d.get("expiresIn") == 0
            and "code" not in d
            and "token" not in d
            and "pairNonce" not in d,
            d,
        )
        check("discover does not call note_activity", activity[0] == 0, activity[0])

        # Also works even if a bogus token header is sent (no auth check on discover)
        st, d, _ = http_req(port, "GET", "/pair/discover", headers={"X-Pulse-Token": "wrong"})
        check("discover ignores bogus X-Pulse-Token -> 200", st == 200 and d.get("ok") is True, (st, d))
        check("discover still does not call note_activity", activity[0] == 0, activity[0])

        # ---- 2. Relay 403 on all three /pair* routes ----
        relay_hdr = {A._VIA_RELAY_HDR: "1"}
        st, e, _ = http_req(port, "GET", "/pair/discover", headers=relay_hdr)
        check(
            "relay GET /pair/discover -> 403 pairing is LAN-only",
            st == 403 and e == {"ok": False, "error": "pairing is LAN-only"},
            (st, e),
        )
        st, e, _ = http_req(port, "POST", "/pair", body={"code": "1234"}, headers=relay_hdr)
        check(
            "relay POST /pair (even with plaintext code) -> 403 pairing is LAN-only",
            st == 403 and e == {"ok": False, "error": "pairing is LAN-only"},
            (st, e),
        )
        st, e, _ = http_req(
            port,
            "POST",
            "/pair/start",
            body={},
            headers={A._VIA_RELAY_HDR: "1", "X-Pulse-Token": master_token},
        )
        check(
            "relay POST /pair/start (even with master token) -> 403 pairing is LAN-only",
            st == 403 and e == {"ok": False, "error": "pairing is LAN-only"},
            (st, e),
        )
        # Framing/JSON checked BEFORE relay 403 on POST
        st, e, _ = http_req(
            port,
            "POST",
            "/pair",
            raw_body=b"{not-json",
            headers={A._VIA_RELAY_HDR: "1", "Content-Type": "application/json"},
        )
        check(
            "POST /pair malformed JSON checked before relay 403",
            st == 400 and e == {"ok": False, "error": "malformed JSON"},
            (st, e),
        )

        # ---- 3. POST /pair/start: non-loopback 403, 401 auth, 200 success ----
        st, e, _ = http_req(
            port_nl,
            "POST",
            "/pair/start",
            body={},
            headers={"X-Pulse-Token": master_token},
        )
        check(
            "POST /pair/start non-loopback with master token -> 403 loopback only",
            st == 403 and e == {"ok": False, "error": "loopback only"},
            (st, e),
        )
        st, e, _ = http_req(port_nl, "POST", "/pair/start", body={})
        check(
            "POST /pair/start non-loopback without token -> 403 before 401",
            st == 403 and e == {"ok": False, "error": "loopback only"},
            (st, e),
        )

        for label_case, hdrs in [
            ("missing token", {}),
            ("empty token", {"X-Pulse-Token": ""}),
            ("whitespace token", {"X-Pulse-Token": "   "}),
            ("wrong token", {"X-Pulse-Token": "wrong-token"}),
        ]:
            st, e, _ = http_req(port, "POST", "/pair/start", body={}, headers=hdrs)
            check(
                f"POST /pair/start loopback {label_case} -> 401 ok:false",
                st == 401 and e == {"ok": False, "error": "unauthorized"},
                (st, e),
            )

        # IPv4-mapped IPv6 loopback (::ffff:127.0.0.1) is accepted
        st, s_v6, _ = http_req(
            port_v6,
            "POST",
            "/pair/start",
            raw_body=b"",
            headers={"X-Pulse-Token": master_token},
        )
        check(
            "POST /pair/start ::ffff:127.0.0.1 empty body -> 200",
            st == 200
            and isinstance(s_v6, dict)
            and set(s_v6.keys()) == {"ok", "code", "expiresIn"}
            and s_v6.get("ok") is True
            and bool(PIN4_RE.match(str(s_v6.get("code"))))
            and s_v6.get("expiresIn") == 120,
            (st, s_v6),
        )
        if isinstance(s_v6, dict) and s_v6.get("code"):
            secrets_seen.append(s_v6["code"])

        # ---- 4. POST /pair when inactive: plaintext code -> 400; valid proof shape -> 403 ----
        st, e, _ = http_req(port, "POST", "/pair", body={"code": "1234"})
        check(
            "POST /pair plaintext code (even when inactive) -> 400 host-bound pairing proof required",
            st == 400 and e == {"ok": False, "error": "host-bound pairing proof required"},
            (st, e),
        )
        st, e, _ = http_req(port, "POST", "/pair", body={"proof": BAD_PROOF, "nonce": CANON_NONCE})
        check(
            "POST /pair inactive (no auth) -> 403 pairing not active",
            st == 403 and e == {"ok": False, "error": "pairing not active"},
            (st, e),
        )

        # ---- 5. Start session + discover active + plaintext/format/stale-nonce/wrong-proof + 429 cooldown ----
        st, started, _ = http_req(
            port,
            "POST",
            "/pair/start",
            body={},
            headers={"X-Pulse-Token": master_token},
        )
        check(
            "POST /pair/start loopback master -> 200 {ok,code,expiresIn}",
            st == 200
            and isinstance(started, dict)
            and set(started.keys()) == {"ok", "code", "expiresIn"}
            and started.get("ok") is True
            and bool(PIN4_RE.match(str(started.get("code"))))
            and started.get("expiresIn") == 120,
            (st, started),
        )
        pin1 = started["code"]
        secrets_seen.append(pin1)

        # Discover active: still no `code`, pairing=True, expiresIn=120, 32-hex pairNonce
        st, d, _ = http_req(port, "GET", "/pair/discover")
        nonce1 = d.get("pairNonce") if isinstance(d, dict) else None
        check(
            "discover active -> pairing=True, expiresIn=120, 32-hex pairNonce, no code",
            st == 200
            and set(d.keys()) == {"ok", "version", "pcName", "agentId", "pairing", "expiresIn", "pairNonce"}
            and d["pairing"] is True
            and d["expiresIn"] == 120
            and bool(HEX32_RE.fullmatch(nonce1 or ""))
            and "code" not in d
            and pin1 not in json.dumps(d),
            (st, d),
        )
        good1 = proof_for(pin1, "127.0.0.1", port, nonce1)
        forwarded1 = proof_for(pin1, "192.168.1.99", port, nonce1)
        secrets_seen.extend([good1, forwarded1])

        # Plaintext "code" key rejected with 400 (burns 0 attempts)
        st, e, _ = http_req(port, "POST", "/pair", body={"code": pin1})
        check(
            "POST /pair bare plaintext code -> 400 host-bound pairing proof required",
            st == 400 and e == {"ok": False, "error": "host-bound pairing proof required"},
            (st, e),
        )
        st, e, _ = http_req(port, "POST", "/pair", body={"code": pin1, "proof": good1, "nonce": nonce1})
        check(
            "POST /pair with code key alongside proof -> 400 host-bound pairing proof required",
            st == 400 and e == {"ok": False, "error": "host-bound pairing proof required"},
            (st, e),
        )

        # Bad proof/nonce/label formats -> 400 BEFORE attempt counting
        bad_payloads = [
            {},
            {"proof": ""},
            {"proof": "1234", "nonce": nonce1},
            {"proof": "A" * 64, "nonce": nonce1},
            {"proof": BAD_PROOF, "nonce": "short"},
            {"proof": BAD_PROOF, "nonce": nonce1.upper()},
            {"proof": 1234, "nonce": nonce1},
            {"proof": None, "nonce": nonce1},
            {"proof": BAD_PROOF, "nonce": nonce1, "label": 123},
            {"proof": BAD_PROOF, "nonce": nonce1, "label": ["a"]},
            {"proof": BAD_PROOF, "nonce": nonce1, "label": {"x": 1}},
        ]
        all_400 = True
        bad_detail = None
        for payload in bad_payloads:
            st, e, _ = http_req(port, "POST", "/pair", body=payload)
            if not (st == 400 and e == {"ok": False, "error": "invalid pairing proof format"}):
                all_400 = False
                bad_detail = (payload, st, e)
                break
        check("POST /pair bad proof/nonce/label formats -> 400 invalid pairing proof format", all_400, bad_detail)

        # Empty body on POST /pair parses as {} -> 400 invalid pairing proof format
        st, e, _ = http_req(port, "POST", "/pair", raw_body=b"")
        check(
            "POST /pair empty body -> 400 invalid pairing proof format",
            st == 400 and e == {"ok": False, "error": "invalid pairing proof format"},
            (st, e),
        )

        # Stale/mismatched nonce -> 403 pairing session changed (burns 0 attempts)
        st, e, _ = http_req(port, "POST", "/pair", body={"proof": good1, "nonce": OTHER_NONCE})
        check(
            "POST /pair stale nonce -> 403 pairing session changed (no attempt burned)",
            st == 403 and e == {"ok": False, "error": "pairing session changed"},
            (st, e),
        )

        # Wrong proofs 1..4 (attempt 1 uses a forwarded proof for wrong IP 192.168.1.99)
        # -> 401 with remainingAttempts 4..1 (confirming bad formats & stale nonce burned 0)
        for idx, expected_rem in enumerate((4, 3, 2, 1), start=1):
            wrong_p = forwarded1 if idx == 1 else BAD_PROOF
            st, e, _ = http_req(port, "POST", "/pair", body={"proof": wrong_p, "nonce": nonce1})
            check(
                f"wrong proof attempt {idx} -> 401 remainingAttempts={expected_rem}",
                st == 401
                and e == {
                    "ok": False,
                    "error": "invalid pairing code",
                    "remainingAttempts": expected_rem,
                },
                (st, e),
            )

        # 5th wrong proof -> 429 + 60 s cooldown + PIN & pairNonce cleared
        mono[0] = 10010.0
        st, e, _ = http_req(port, "POST", "/pair", body={"proof": BAD_PROOF, "nonce": nonce1})
        check(
            "5th wrong proof -> 429 too many attempts + retryAfter=60",
            st == 429
            and e == {"ok": False, "error": "too many attempts", "retryAfter": 60},
            (st, e),
        )

        # During cooldown: discover reports inactive without pairNonce; valid proof gets 429
        st, d, _ = http_req(port, "GET", "/pair/discover")
        check(
            "discover during cooldown -> pairing=False, expiresIn=0, no pairNonce",
            st == 200 and d["pairing"] is False and d["expiresIn"] == 0 and "pairNonce" not in d,
            (st, d),
        )
        mono[0] = 10035.5  # 34.5 s remaining -> ceil = 35
        st, e, _ = http_req(port, "POST", "/pair", body={"proof": good1, "nonce": nonce1})
        check(
            "POST /pair during cooldown -> 429 retryAfter=35",
            st == 429
            and e == {"ok": False, "error": "too many attempts", "retryAfter": 35},
            (st, e),
        )
        mono[0] = 10069.9  # 0.1 s remaining -> ceil = 1
        st, e, _ = http_req(port, "POST", "/pair", body={"proof": good1, "nonce": nonce1})
        check(
            "POST /pair near end of cooldown -> 429 retryAfter=1",
            st == 429
            and e == {"ok": False, "error": "too many attempts", "retryAfter": 1},
            (st, e),
        )
        # After 60 s cooldown expires: PIN was cleared -> 403 pairing not active
        mono[0] = 10070.0
        st, e, _ = http_req(port, "POST", "/pair", body={"proof": good1, "nonce": nonce1})
        check(
            "POST /pair after 60 s cooldown -> 403 pairing not active",
            st == 403 and e == {"ok": False, "error": "pairing not active"},
            (st, e),
        )

        # ---- 6. Expiry after 120 s -> 403 and pairNonce cleared ----
        mono[0] = 11000.0
        st, started2, _ = http_req(
            port,
            "POST",
            "/pair/start",
            body={},
            headers={"X-Pulse-Token": master_token},
        )
        pin2 = started2["code"]
        nonce2 = discover_nonce()
        secrets_seen.append(pin2)
        mono[0] = 11119.2  # 0.8 s left -> ceil = 1
        st, d, _ = http_req(port, "GET", "/pair/discover")
        check(
            "discover at t+119.2s -> pairing=True, expiresIn=1, pairNonce intact",
            st == 200 and d["pairing"] is True and d["expiresIn"] == 1 and d.get("pairNonce") == nonce2,
            (st, d),
        )
        mono[0] = 11120.0  # exact expiry
        st, d, _ = http_req(port, "GET", "/pair/discover")
        check(
            "discover at t+120.0s -> pairing=False, expiresIn=0, no pairNonce",
            st == 200 and d["pairing"] is False and d["expiresIn"] == 0 and "pairNonce" not in d,
            (st, d),
        )
        st, e, _ = http_req(
            port,
            "POST",
            "/pair",
            body={"proof": proof_for(pin2, "127.0.0.1", port, nonce2), "nonce": nonce2},
        )
        check(
            "POST /pair after 120 s expiry -> 403 pairing not active",
            st == 403 and e == {"ok": False, "error": "pairing not active"},
            (st, e),
        )

        # ---- 7. Successful pair: host-bound proof, label normalization, one-shot reuse, /snapshot, SHA-256 on disk ----
        mono[0] = 12000.0
        st, started3, _ = http_req(
            port,
            "POST",
            "/pair/start",
            body={},
            headers={"X-Pulse-Token": master_token},
        )
        pin3 = started3["code"]
        nonce3 = discover_nonce()
        proof3 = proof_for(pin3, "127.0.0.1", port, nonce3)
        secrets_seen.extend([pin3, proof3])
        dirty_label = "  \x00\x1fLiam's\x7f Desktop " + ("X" * 80)
        st, paired, _ = http_req(
            port,
            "POST",
            "/pair",
            body={"proof": proof3, "nonce": nonce3, "label": dirty_label},
        )
        check(
            "POST /pair with host-bound proof & noisy label -> 200 exact keys",
            st == 200
            and isinstance(paired, dict)
            and set(paired.keys()) == {"ok", "version", "token", "clientId", "pcName", "agentId"}
            and paired["ok"] is True
            and paired["version"] == 1
            and bool(HEX64_RE.match(str(paired.get("token"))))
            and bool(UUID4_RE.match(str(paired.get("clientId"))))
            and paired["pcName"] == "TestPC"
            and paired["agentId"] == agent_id,
            (st, paired),
        )
        tok3 = paired["token"]
        cid3 = paired["clientId"]
        secrets_seen.append(tok3)

        # One-shot reuse immediately fails with 403
        st, e, _ = http_req(port, "POST", "/pair", body={"proof": proof3, "nonce": nonce3})
        check(
            "one-shot reuse of redeemed proof -> 403 pairing not active",
            st == 403 and e == {"ok": False, "error": "pairing not active"},
            (st, e),
        )
        st, d, _ = http_req(port, "GET", "/pair/discover")
        check(
            "discover after redeem -> pairing=False, expiresIn=0, no pairNonce",
            st == 200 and d["pairing"] is False and d["expiresIn"] == 0 and "pairNonce" not in d,
            (st, d),
        )

        # 64-hex token works on GET /snapshot (and calls note_activity)
        act_before = activity[0]
        st, snap, _ = http_req(port, "GET", "/snapshot", headers={"X-Pulse-Token": tok3})
        check(
            "64-hex paired token works on GET /snapshot -> 200",
            st == 200 and isinstance(snap, dict) and snap.get("pcName") == "TestPC",
            (st, snap),
        )
        check("GET /snapshot with paired token calls note_activity", activity[0] == act_before + 1, (act_before, activity[0]))

        # paired_devices.json holds ONLY SHA-256 (never plaintext token) + sanitized 64-char label
        raw_disk = open(devices_path, "r", encoding="utf-8").read()
        check("paired_devices.json does NOT contain plaintext token", tok3 not in raw_disk)
        disk_obj = json.loads(raw_disk)
        expected_sha = hashlib.sha256(tok3.encode("utf-8")).hexdigest()
        check(
            "paired_devices.json stores exact SHA-256 and sanitized <=64-char label",
            disk_obj.get("version") == 1
            and len(disk_obj.get("devices", [])) == 1
            and disk_obj["devices"][0]["id"] == cid3
            and disk_obj["devices"][0]["tokenSha256"] == expected_sha
            and len(disk_obj["devices"][0]["label"]) <= 64
            and "\x00" not in disk_obj["devices"][0]["label"]
            and "\x1f" not in disk_obj["devices"][0]["label"]
            and "\x7f" not in disk_obj["devices"][0]["label"]
            and disk_obj["devices"][0]["label"].startswith("Liam's Desktop"),
            disk_obj,
        )

        # Default label when label is omitted or null -> "Paired Device"
        mono[0] = 12100.0
        st, started4, _ = http_req(port, "POST", "/pair/start", body={}, headers={"X-Pulse-Token": master_token})
        pin4 = started4["code"]
        nonce4 = discover_nonce()
        proof4 = proof_for(pin4, "127.0.0.1", port, nonce4)
        secrets_seen.extend([pin4, proof4])
        st, paired4, _ = http_req(port, "POST", "/pair", body={"proof": proof4, "nonce": nonce4, "label": None})
        check("POST /pair with label:null -> 200", st == 200 and paired4.get("ok") is True, (st, paired4))
        secrets_seen.append(paired4["token"])
        disk_obj2 = json.loads(open(devices_path, "r", encoding="utf-8").read())
        rec4 = [r for r in disk_obj2["devices"] if r["id"] == paired4["clientId"]][0]
        check("label:null defaults to 'Paired Device'", rec4["label"] == "Paired Device", rec4)

        # Revoking paired device immediately invalidates its token on /snapshot
        assert srv.paired_devices.revoke(cid3) is True
        st, _, _ = http_req(port, "GET", "/snapshot", headers={"X-Pulse-Token": tok3})
        check("revoked paired token -> 401 on GET /snapshot", st == 401, st)
        st, _, _ = http_req(port, "GET", "/snapshot", headers={"X-Pulse-Token": master_token})
        check("master token still 200 after paired revoke", st == 200, st)

        # ---- 8. Framing errors (400 / 413 / 408) + connection close ----
        st, _h, body, closed = raw_exchange(
            port,
            b"GET /pair/discover HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        )
        check(
            "GET /pair/discover chunked TE -> 400 ok:false + close",
            st == 400 and body == {"ok": False, "error": "transfer-encoding not supported"} and closed,
            (st, body, closed),
        )

        st, _h, body, closed = raw_exchange(
            port,
            b"GET /pair/discover HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: nope\r\n\r\n",
        )
        check(
            "GET /pair/discover invalid CL -> 400 ok:false + close",
            st == 400 and body == {"ok": False, "error": "invalid content-length"} and closed,
            (st, body, closed),
        )

        st, _h, body, closed = raw_exchange(
            port,
            b"GET /pair/discover HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n",
        )
        check(
            "GET /pair/discover ambiguous duplicate CL -> 400 ok:false + close",
            st == 400 and body == {"ok": False, "error": "invalid content-length"} and closed,
            (st, body, closed),
        )

        for route in ("/pair", "/pair/start"):
            st, _h, body, closed = raw_exchange(
                port,
                f"POST {route} HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{{}}\r\n0\r\n\r\n".encode(),
            )
            check(
                f"POST {route} chunked TE -> 400 ok:false + close",
                st == 400 and body == {"ok": False, "error": "transfer-encoding not supported"} and closed,
                (st, body, closed),
            )
            st, _h, body, closed = raw_exchange(
                port,
                f"POST {route} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: abc\r\n\r\n".encode(),
            )
            check(
                f"POST {route} invalid CL -> 400 ok:false + close",
                st == 400 and body == {"ok": False, "error": "invalid content-length"} and closed,
                (st, body, closed),
            )
            st, _h, body, closed = raw_exchange(
                port,
                f"POST {route} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\nContent-Length: 4\r\n\r\n{{}}".encode(),
            )
            check(
                f"POST {route} ambiguous CL -> 400 ok:false + close",
                st == 400 and body == {"ok": False, "error": "invalid content-length"} and closed,
                (st, body, closed),
            )
            st, _h, body, closed = raw_exchange(
                port,
                f"POST {route} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 70000\r\n\r\n".encode(),
            )
            check(
                f"POST {route} CL > 64KB -> 413 ok:false + close",
                st == 413 and body == {"ok": False, "error": "body too large"} and closed,
                (st, body, closed),
            )

        for route in ("/pair", "/pair/start"):
            st, _h, body, closed = raw_exchange(
                port_to,
                f"POST {route} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 50\r\n\r\n{{\"proof\":".encode(),
                timeout=4,
            )
            check(
                f"POST {route} stalled body -> 408 ok:false + close",
                st == 408 and body == {"ok": False, "error": "request timeout"} and closed,
                (st, body, closed),
            )

        # ---- 9. Bad JSON messages (malformed JSON, non-object JSON, deep nesting, keep-alive) ----
        for route in ("/pair", "/pair/start"):
            st, e, _ = http_req(
                port,
                "POST",
                route,
                raw_body=b"{not valid json",
                headers={"Content-Type": "application/json", "X-Pulse-Token": master_token},
            )
            check(
                f"POST {route} malformed JSON -> 400 ok:false malformed JSON",
                st == 400 and e == {"ok": False, "error": "malformed JSON"},
                (st, e),
            )
            for non_obj in (b"[]", b'"str"', b"123", b"true", b"null"):
                st, e, _ = http_req(
                    port,
                    "POST",
                    route,
                    raw_body=non_obj,
                    headers={"Content-Type": "application/json", "X-Pulse-Token": master_token},
                )
                check(
                    f"POST {route} non-object JSON ({non_obj.decode()}) -> 400 body must be a JSON object",
                    st == 400 and e == {"ok": False, "error": "body must be a JSON object"},
                    (st, e),
                )

        deep = b"[" * 20000 + b"]" * 20000
        st, e, _ = http_req(
            port,
            "POST",
            "/pair",
            raw_body=deep,
            headers={"Content-Type": "application/json"},
        )
        check(
            "POST /pair deeply nested JSON -> 400 ok:false without crashing",
            st == 400
            and e in (
                {"ok": False, "error": "malformed JSON"},
                {"ok": False, "error": "body must be a JSON object"},
            ),
            (st, e),
        )

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("POST", "/pair", body=b"{bad", headers={"Content-Type": "application/json"})
            r1 = conn.getresponse()
            b1 = json.loads(r1.read().decode("utf-8"))
            conn.request("GET", "/pair/discover")
            r2 = conn.getresponse()
            b2 = json.loads(r2.read().decode("utf-8"))
            check(
                "keep-alive connection stays usable after 400 malformed JSON on /pair",
                r1.status == 400 and b1 == {"ok": False, "error": "malformed JSON"}
                and r2.status == 200 and b2.get("ok") is True,
                (r1.status, b1, r2.status, b2),
            )
        finally:
            conn.close()

        # ---- 10. Inline relay mint + scoped /relay/device-token + full /pair/revoke (relay DELETE + view_key rotation) ----
        r_tmpdir = tempfile.mkdtemp(prefix="pulse_pair_relay_")
        fake_relay = SimpleNamespace(is_connected=lambda: True, entitlement=lambda: None, takes_alerts=False)
        srv_r, _, _, r_devices_path = make_server(
            r_tmpdir,
            master_token=master_token,
            agent_id=agent_id,
            clock=clock,
            wall=wall_fn,
            relay=fake_relay,
            relay_enabled=True,
            relay_url="https://relay.example.test",
        )
        port_r = srv_r.server_address[1]
        old_relay_secret = A._relay_secret
        old_relay_http = A._relay_http
        try:
            A._relay_secret = lambda: "test-relay-secret"
            mint_replies = [
                (201, {"ok": True, "deviceToken": "c" * 64, "deviceTokenId": 42}),
                (201, {"ok": True, "deviceToken": "d" * 64, "deviceTokenId": 43}),
                (201, {"ok": True, "deviceToken": "e" * 64, "deviceTokenId": 44}),
                (502, {"error": "bad gateway"}),
            ]
            delete_replies = {
                "/agent/device-tokens/42": (200, {"ok": True}),
                "/agent/device-tokens/43": (404, {"error": "not found"}),
                "/agent/device-tokens/55": (502, {"error": "bad gateway"}),
            }
            mint_timeouts = []
            delete_calls = []

            def fake_relay_http(base, method, path, headers, body=None, timeout=10):
                if method == "POST":
                    mint_timeouts.append(timeout)
                    r = mint_replies.pop(0)
                    if isinstance(r, Exception):
                        raise r
                    return r
                if method == "DELETE":
                    delete_calls.append((path, timeout, headers.get("Authorization")))
                    return delete_replies.get(path, (404, {"error": "not found"}))
                raise AssertionError(f"unexpected relay call: {method} {path}")

            A._relay_http = fake_relay_http

            st, sr1, _ = http_req(port_r, "POST", "/pair/start", body={}, headers={"X-Pulse-Token": master_token})
            nr1 = discover_nonce(port_r)
            p_r1 = proof_for(sr1["code"], "127.0.0.1", port_r, nr1)
            secrets_seen.extend([sr1["code"], p_r1])
            st, pr1, _ = http_req(port_r, "POST", "/pair", body={"proof": p_r1, "nonce": nr1, "label": "Phone"})
            secrets_seen.extend([pr1.get("token", ""), "c" * 64])
            check(
                "POST /pair inline relay mint 201 appends relayUrl + deviceToken and records deviceTokenId=42",
                st == 200
                and set(pr1.keys()) == {"ok", "version", "token", "clientId", "pcName", "agentId", "relayUrl", "deviceToken"}
                and pr1["relayUrl"] == "https://relay.example.test"
                and pr1["deviceToken"] == "c" * 64
                and mint_timeouts == [A.PAIR_RELAY_MINT_TIMEOUT]
                and [d for d in srv_r.paired_devices.list() if d["id"] == pr1["clientId"]][0].get("relayDeviceTokenIds") == [42],
                (st, pr1, mint_timeouts),
            )

            # Scoped paired-device token calling POST /relay/device-token (accepts label or name) appends id=43
            st_dt, dt_res, _ = http_req(
                port_r,
                "POST",
                "/relay/device-token",
                body={"label": "PhoneUpgrade"},
                headers={"X-Pulse-Token": pr1["token"]},
            )
            secrets_seen.append("d" * 64)
            check(
                "scoped POST /relay/device-token appends deviceTokenId=43 -> [42, 43]",
                st_dt == 200
                and dt_res.get("deviceTokenId") == 43
                and [d for d in srv_r.paired_devices.list() if d["id"] == pr1["clientId"]][0].get("relayDeviceTokenIds") == [42, 43],
                (st_dt, dt_res, srv_r.paired_devices.list()),
            )

            # Master token calling POST /relay/device-token does NOT attach id=44 to any paired device
            st_dtm, dtm_res, _ = http_req(
                port_r,
                "POST",
                "/relay/device-token",
                body={"name": "MasterMint"},
                headers={"X-Pulse-Token": master_token},
            )
            secrets_seen.append("e" * 64)
            check(
                "master POST /relay/device-token does not attach deviceTokenId to paired device",
                st_dtm == 200
                and dtm_res.get("deviceTokenId") == 44
                and [d for d in srv_r.paired_devices.list() if d["id"] == pr1["clientId"]][0].get("relayDeviceTokenIds") == [42, 43],
                (st_dtm, dtm_res),
            )

            # POST /pair/revoke revokes both [42 (200), 43 (404)] -> relayRevoked=True, viewLinkInvalidated=False (no view_key.json created)
            st_rvr, rvr_res, _ = http_req(
                port_r,
                "POST",
                "/pair/revoke",
                body={"id": pr1["clientId"]},
                headers={"X-Pulse-Token": master_token},
            )
            check(
                "POST /pair/revoke deletes [42, 43] (200 & 404 = revoked) and does not create view_key.json",
                st_rvr == 200
                and rvr_res == {
                    "ok": True,
                    "id": pr1["clientId"],
                    "relayRevoked": True,
                    "viewLinkInvalidated": False,
                }
                and delete_calls == [
                    ("/agent/device-tokens/42", A.PAIR_RELAY_REVOKE_TIMEOUT, "Bearer test-relay-secret"),
                    ("/agent/device-tokens/43", A.PAIR_RELAY_REVOKE_TIMEOUT, "Bearer test-relay-secret"),
                ]
                and not os.path.exists(A.VIEW_KEY_PATH),
                (st_rvr, rvr_res, delete_calls),
            )

            # POST /pair/revoke when relay DELETE fails (502) is non-fatal (relayRevoked=False) and rotates existing view_key.json
            old_vk = A.make_view_key(renew=False)
            secrets_seen.append(old_vk)
            fail_dev = srv_r.paired_devices.add("a" * 64, label="FailRelayRevoke", ip="127.0.0.1", relay_device_token_ids=[55])
            st_rvf, rvf_res, _ = http_req(
                port_r,
                "POST",
                "/pair/revoke",
                body={"id": fail_dev["id"]},
                headers={"X-Pulse-Token": master_token},
            )
            new_vk = A._view_key()
            secrets_seen.append(new_vk or "")
            check(
                "POST /pair/revoke relay 502 is non-fatal and rotates existing view_key.json",
                st_rvf == 200
                and rvf_res == {
                    "ok": True,
                    "id": fail_dev["id"],
                    "relayRevoked": False,
                    "viewLinkInvalidated": True,
                }
                and new_vk is not None
                and new_vk != old_vk,
                (st_rvf, rvf_res, old_vk, new_vk),
            )
            # Clean up view_key.json before non-view-key revoke checks below
            os.remove(A.VIEW_KEY_PATH)

            # Relay mint failure (HTTP 502) is non-fatal: returns 200 without relayUrl/deviceToken
            st, sr2, _ = http_req(port_r, "POST", "/pair/start", body={}, headers={"X-Pulse-Token": master_token})
            nr2 = discover_nonce(port_r)
            p_r2 = proof_for(sr2["code"], "127.0.0.1", port_r, nr2)
            secrets_seen.extend([sr2["code"], p_r2])
            st, pr2, _ = http_req(port_r, "POST", "/pair", body={"proof": p_r2, "nonce": nr2, "label": "Tablet"})
            secrets_seen.append(pr2.get("token", ""))
            check(
                "POST /pair inline relay mint failure is non-fatal (omits relayUrl/deviceToken)",
                st == 200
                and set(pr2.keys()) == {"ok", "version", "token", "clientId", "pcName", "agentId"}
                and "relayUrl" not in pr2
                and "deviceToken" not in pr2,
                (st, pr2),
            )
        finally:
            A._relay_secret = old_relay_secret
            A._relay_http = old_relay_http
            srv_r.shutdown()
            srv_r.server_close()
            shutil.rmtree(r_tmpdir, ignore_errors=True)

        # ---- 11. --pair CLI (`lan_pair`) against the live ephemeral server ----
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = A.lan_pair({"port": port, "token": master_token, "bindHost": "127.0.0.1"})
        cli_out = out.getvalue()
        m = re.search(r"(?m)^Pairing code: ([0-9]{4}) \(expires in (\d+)s\)$", cli_out)
        check("--pair CLI prints PIN and seconds remaining to stdout", rc == 0 and m is not None and int(m.group(2)) == 120, (rc, cli_out))
        if m:
            cli_pin = m.group(1)
            cli_nonce = discover_nonce()
            cli_proof = proof_for(cli_pin, "127.0.0.1", port, cli_nonce)
            secrets_seen.extend([cli_pin, cli_proof])
            st, cli_paired, _ = http_req(
                port,
                "POST",
                "/pair",
                body={"proof": cli_proof, "nonce": cli_nonce, "label": "CLI Test"},
            )
            check("--pair CLI printed PIN redeems cleanly via host-bound POST /pair", st == 200 and cli_paired.get("ok") is True, (st, cli_paired))
            if isinstance(cli_paired, dict) and cli_paired.get("token"):
                secrets_seen.append(cli_paired["token"])

        # ---- 11b. Host-side GET /pair/devices and POST /pair/revoke ----
        act_before_dev = activity[0]
        st, d_relay, _ = http_req(port, "GET", "/pair/devices", headers={"X-Pulse-Token": master_token, "X-CoreGauge-Via-Relay": "1"})
        check("GET /pair/devices via relay -> 403 LAN-only", st == 403 and d_relay == {"ok": False, "error": "pairing is LAN-only"}, (st, d_relay))

        st, d_nl, _ = http_req(port_nl, "GET", "/pair/devices", headers={"X-Pulse-Token": master_token})
        check("GET /pair/devices non-loopback -> 403 loopback only", st == 403 and d_nl == {"ok": False, "error": "loopback only"}, (st, d_nl))

        st, d_unauth, _ = http_req(port, "GET", "/pair/devices")
        check("GET /pair/devices without token -> 401 unauthorized", st == 401 and d_unauth == {"ok": False, "error": "unauthorized"}, (st, d_unauth))

        st, d_list, _ = http_req(port, "GET", "/pair/devices", headers={"X-Pulse-Token": master_token})
        devs = d_list.get("devices") if isinstance(d_list, dict) else None
        check(
            "GET /pair/devices returns ok:true + public device list without tokenSha256",
            st == 200
            and d_list.get("ok") is True
            and isinstance(devs, list)
            and len(devs) >= 1
            and all(
                set(item.keys()) == {"id", "label", "createdAt", "lastUsedAt", "ip"}
                and "tokenSha256" not in item
                for item in devs
            ),
            (st, d_list),
        )
        check("GET /pair/devices does not call note_activity()", activity[0] == act_before_dev, (act_before_dev, activity[0]))

        # Pair a fresh device specifically to verify live revoke via POST /pair/revoke
        st, sr_rev, _ = http_req(port, "POST", "/pair/start", body={}, headers={"X-Pulse-Token": master_token})
        n_rev = discover_nonce()
        p_rev = proof_for(sr_rev["code"], "127.0.0.1", port, n_rev)
        secrets_seen.extend([sr_rev["code"], p_rev])
        st, pr_rev, _ = http_req(port, "POST", "/pair", body={"proof": p_rev, "nonce": n_rev, "label": "ToRevoke"})
        rev_tok = pr_rev["token"]
        rev_id = pr_rev["clientId"]
        secrets_seen.append(rev_tok)

        st, _, _ = http_req(port, "GET", "/snapshot", headers={"X-Pulse-Token": rev_tok})
        check("newly paired token works on /snapshot before HTTP revoke", st == 200, st)

        st, rv_relay, _ = http_req(port, "POST", "/pair/revoke", body={"id": rev_id}, headers={"X-Pulse-Token": master_token, "X-CoreGauge-Via-Relay": "1"})
        check("POST /pair/revoke via relay -> 403 LAN-only", st == 403 and rv_relay == {"ok": False, "error": "pairing is LAN-only"}, (st, rv_relay))

        st, rv_nl, _ = http_req(port_nl, "POST", "/pair/revoke", body={"id": rev_id}, headers={"X-Pulse-Token": master_token})
        check("POST /pair/revoke non-loopback -> 403 loopback only", st == 403 and rv_nl == {"ok": False, "error": "loopback only"}, (st, rv_nl))

        st, rv_unauth, _ = http_req(port, "POST", "/pair/revoke", body={"id": rev_id})
        check("POST /pair/revoke without token -> 401 unauthorized", st == 401 and rv_unauth == {"ok": False, "error": "unauthorized"}, (st, rv_unauth))

        st, rv_bad, _ = http_req(port, "POST", "/pair/revoke", body={"id": "   "}, headers={"X-Pulse-Token": master_token})
        check("POST /pair/revoke empty id -> 400 invalid device id", st == 400 and rv_bad == {"ok": False, "error": "invalid device id"}, (st, rv_bad))

        st, rv_miss, _ = http_req(port, "POST", "/pair/revoke", body={"id": "nonexistent-id"}, headers={"X-Pulse-Token": master_token})
        check("POST /pair/revoke unknown id -> 404 device not found", st == 404 and rv_miss == {"ok": False, "error": "device not found"}, (st, rv_miss))

        st, rv_ok, _ = http_req(port, "POST", "/pair/revoke", body={"id": rev_id}, headers={"X-Pulse-Token": master_token})
        check(
            "POST /pair/revoke valid id -> 200 ok:true with relayRevoked/viewLinkInvalidated flags",
            st == 200 and rv_ok == {
                "ok": True,
                "id": rev_id,
                "relayRevoked": False,
                "viewLinkInvalidated": False,
            },
            (st, rv_ok),
        )

        st, _, _ = http_req(port, "GET", "/snapshot", headers={"X-Pulse-Token": rev_tok})
        check("revoked token is immediately rejected with 401 on /snapshot", st == 401, st)

        st, d_after, _ = http_req(port, "GET", "/pair/devices", headers={"X-Pulse-Token": master_token})
        check(
            "revoked device is absent from GET /pair/devices",
            st == 200 and all(item["id"] != rev_id for item in d_after.get("devices", [])),
            (st, d_after),
        )

        st, rv_again, _ = http_req(port, "POST", "/pair/revoke", body={"id": rev_id}, headers={"X-Pulse-Token": master_token})
        check("second POST /pair/revoke for same id -> 404", st == 404 and rv_again == {"ok": False, "error": "device not found"}, (st, rv_again))

        # ---- 12. Audit log never leaks any PIN, proof, token, or view key ----
        log_text = open(A.LOG_PATH, "r", encoding="utf-8").read() if os.path.exists(A.LOG_PATH) else ""
        check("audit log records PAIR ok, lockout, and revoke", "AUDIT PAIR ok" in log_text and "AUDIT PAIR lockout" in log_text and "AUDIT PAIR revoke" in log_text, log_text[-400:])
        leaked = [s for s in secrets_seen if s and s in log_text]
        check("audit log never contains any minted PIN, proof, plaintext token, or view key", not leaked, leaked)

    finally:
        for s in (srv, srv_to, srv_nl, srv_v6):
            try:
                s.shutdown()
                s.server_close()
            except Exception:
                pass
        A.LOG_PATH = old_log_path
        A.VIEW_KEY_PATH = old_view_key_path
        for d in (tmpdir, t_tmpdir, nl_tmpdir, v6_tmpdir):
            shutil.rmtree(d, ignore_errors=True)

    print("\n%d/%d checks passed" % (PASS, PASS + FAIL))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
