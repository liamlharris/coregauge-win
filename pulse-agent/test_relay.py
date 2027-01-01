"""Relay transport test: a stdlib fake relay (RFC6455 server side) drives a real
agent over WSS-less loopback. Asserts: register+connect, frames replay through the
real handler (auth 401, kill 403 when disabled / 200 + AUDIT when enabled), reconnect
after the relay drops, no secret in agent.log, and ZERO relay traffic when relayEnabled=false."""
import argparse, base64, hashlib, json, os, shutil, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import agent as A

PORT, RPORT, TOK = 8793, 8794, "tok-relay-test"
PORT_ON = 8795  # enabled phase gets its own port: agent keeps allow_reuse_address=False, so POSIX TIME_WAIT from the off phase blocks a rebind
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # POSIX: 0 (3.14 raises on nonzero)
PASS = 0
def check(name, cond, info=""):
    global PASS
    assert cond, f"FAIL: {name} {info}"
    PASS += 1; print("  ok:", name)

def start_agent(agent_src, port, token, *, prefix="pulse_relay_", config=None, wait_snapshot=True):
    """Copy agent_src to a temp dir, write config.json, start it, wait for /snapshot 200."""
    tmp = tempfile.mkdtemp(prefix=prefix)
    dst = os.path.join(tmp, "agent.py")
    shutil.copyfile(agent_src, dst)
    cfg = {"port": port, "token": token, "enableKill": False, "enablePower": False,
           "sampleIntervalSeconds": 0.5,
           "relayEnabled": False, "discoveryEnabled": False}  # explicit: prod default is ON — tests must
                                   # never ride the real relay by accident
    if config:
        cfg.update(config)
    with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    proc = subprocess.Popen([sys.executable, dst], cwd=tmp,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    deadline = time.time() + 20
    while time.time() < deadline:
        if proc.poll() is not None:
            err = proc.stderr.read(); proc.stderr.close()
            shutil.rmtree(tmp, ignore_errors=True)
            raise RuntimeError(f"agent exited early rc={proc.returncode}: {err[-400:]}")
        if not wait_snapshot:
            break
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/snapshot",
                                         headers={"X-Pulse-Token": token})
            with urllib.request.urlopen(req, timeout=1) as r:
                if r.status == 200:
                    return tmp, proc
        except OSError:
            pass
        time.sleep(0.2)
    stop_agent(tmp, proc)
    raise RuntimeError(f"agent never became ready on port {port}")

def stop_agent(tmp, proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill(); proc.wait(timeout=5)
    if proc.stderr is not None:
        try:
            proc.stderr.close()
        except OSError:
            pass
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)

class FakeRelay:
    def __init__(self):
        self.conns = 0; self.registers = 0; self.sock = None; self.auth = None
        self.known = True; self.reject_all = False; self.proof = None  # R-5b modes
        self.early = b""  # bytes sent in the same segment as the 101 response
        self.mints = []; self.refuse_mint = False  # POST /agent/device-tokens
        self.next_mint_id = None  # optional iterator override for deviceTokenId
        self.deletes = []; self.revoked_ids = set()  # DELETE /agent/device-tokens/<id>
        self.srv = socket.socket(); self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", RPORT)); self.srv.listen(8)
        self.cv = threading.Condition(); self.replies = {}; self.events = []
        threading.Thread(target=self._accept, daemon=True).start()
    def _accept(self):
        while True:
            try: c, _ = self.srv.accept()
            except OSError: return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()
    def _serve(self, c):
        try:
            data = b""
            while b"\r\n\r\n" not in data: data += c.recv(4096)
            head, _, rest = data.partition(b"\r\n\r\n")
            line, *hl = head.decode().split("\r\n")
            h = {k.lower(): v for k, v in (x.split(": ", 1) for x in hl)}
            if line.startswith("POST /agent/register"):
                n = int(h["content-length"])
                while len(rest) < n: rest += c.recv(4096)
                self.registers += 1; self.known = True
                self.proof = json.loads(rest[:n]).get("tokenProof")
                body = json.dumps({"ok": True, "agentSecret": "s" * 64}).encode()
                c.sendall(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
                c.close(); return
            if line.startswith("POST /agent/device-tokens"):
                n = int(h.get("content-length", 0))
                while len(rest) < n: rest += c.recv(4096)
                ok = h.get("authorization") == "Bearer " + "s" * 64 and not self.refuse_mint
                self.mints.append((h.get("x-agent-id"), json.loads(rest[:n] or b"{}").get("label")))
                tid = next(self.next_mint_id) if (ok and self.next_mint_id is not None) else len(self.mints)
                st, body = (b"201 Created", json.dumps({"ok": True, "deviceToken": "d" * 43, "deviceTokenId": tid}).encode()) \
                    if ok else (b"401 Unauthorized", b'{"error":"invalid agent credentials"}')
                c.sendall(b"HTTP/1.1 %s\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (st, len(body), body))
                c.close(); return
            if line.startswith("DELETE /agent/device-tokens/"):
                path = line.split()[1]
                tid_str = path.rsplit("/", 1)[-1]
                ok = h.get("authorization") == "Bearer " + "s" * 64
                self.deletes.append((path, h.get("authorization")))
                if not ok:
                    st, body = b"401 Unauthorized", b'{"error":"invalid agent credentials"}'
                elif tid_str in ("11", "12"):
                    self.revoked_ids.add(int(tid_str))
                    st, body = b"200 OK", b'{"ok":true}'
                else:
                    st, body = b"404 Not Found", b'{"error":"device token not found"}'
                c.sendall(b"HTTP/1.1 %s\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (st, len(body), body))
                c.close(); return
            self.auth = (h.get("authorization"), h.get("x-agent-id"))
            err = "invalid agent credentials" if self.reject_all else None if self.known else "unknown agent"
            if err:
                b = json.dumps({"error": err}).encode()
                c.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(b), b)); c.close(); return
            if h.get("authorization") != "Bearer " + "s" * 64:
                c.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n"); c.close(); return
            acc = base64.b64encode(hashlib.sha1((h["sec-websocket-key"] + GUID).encode()).digest()).decode()
            c.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode() + self.early)
            self.sock = c; self.conns += 1
            while True:
                op, d = A._ws_recv(c, 600)
                if op == 9: A._ws_send(c, 10, d, mask=False)
                elif op == 1:
                    r = json.loads(d)
                    if r.get("type") == "event": self.events.append(r); continue
                    with self.cv: self.replies[r["id"]] = r; self.cv.notify_all()
        except (OSError, ConnectionError, ValueError): pass
    def call(self, method, path, headers=None, body=""):
        rid = os.urandom(4).hex()
        A._ws_send(self.sock, 1, json.dumps({"id": rid, "method": method, "path": path, "headers": headers or {}, "body": body}).encode(), mask=False)
        with self.cv:
            self.cv.wait_for(lambda: rid in self.replies, 8)
        return self.replies[rid]
    def drop(self):
        s, self.sock = self.sock, None; s.shutdown(socket.SHUT_RDWR); s.close()
    def wait_conns(self, n, t=15):
        end = time.time() + t
        while time.time() < end and self.conns < n: time.sleep(0.1)
        return self.conns >= n

def log_of(tmp):
    try: return open(os.path.join(tmp, "agent.log"), encoding="utf-8").read()
    except OSError: return ""

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", default=os.path.join(HERE, "agent.py"))
    args = ap.parse_args()
    fr = FakeRelay()
    # --- relayEnabled=false: zero relay traffic -----------------------------
    tmp, proc = start_agent(args.agent, PORT, TOK, prefix="pulse_relay_off_",
        config={"relayUrl": f"http://127.0.0.1:{RPORT}"})
    time.sleep(3)
    check("relayEnabled=false: no connect, no register", fr.conns == 0 and fr.registers == 0)
    check("relayEnabled=false: no relay secret file", not os.path.exists(os.path.join(tmp, "relay_secret.json")))
    h0 = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=5).read())
    check("relayEnabled=false: no relay key in /health", "relay" not in h0, sorted(h0))
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/relay/device-token", data=b"{}", method="POST",
                                 headers={"X-Pulse-Token": TOK, "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=5); st = 200
    except urllib.error.HTTPError as e:
        st = e.code
    check("relayEnabled=false: /relay/device-token -> 409, no relay traffic", st == 409 and fr.registers == 0, st)
    stop_agent(tmp, proc)
    # --- enabled ---------------------------------------------------------------
    tmp, proc = start_agent(args.agent, PORT_ON, TOK, prefix="pulse_relay_on_",
        config={"relayEnabled": True, "enableKill": True, "relayUrl": f"http://127.0.0.1:{RPORT}"})
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                              creationflags=CREATE_NO_WINDOW)
    try:
        check("registers once + connects", fr.wait_conns(1) and fr.registers == 1)
        aid = json.load(open(os.path.join(tmp, "agent_id.json")))["agentId"]
        check("connect sends X-Agent-Id (agent_id.json) + bearer", fr.auth == ("Bearer " + "s" * 64, aid), fr.auth)
        if os.name == "nt":
            print("  SKIP  secret file is 0600 (Windows: POSIX mode bits not enforced)")
        else:
            check("secret file is 0600", oct(os.stat(os.path.join(tmp, "relay_secret.json")).st_mode & 0o777) == "0o600")
        h1 = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT_ON}/health", timeout=5).read())
        check("relay enabled: /health advertises relay.connected=true", h1.get("relay", {}).get("connected") is True, h1)
        check("a relay that didn't ask for alerts: /health doesn't offer them", h1["features"] == ["history"], h1)
        r = fr.call("GET", "/snapshot?limit=5", {"X-Pulse-Token": TOK})
        check("snapshot via relay -> 200 real snapshot", r["status"] == 200 and "cpu" in json.loads(r["body"]), r)
        r = fr.call("GET", "/snapshot", {"X-Pulse-Token": "wrong"})
        check("bad token -> 401 from agent's own auth", r["status"] == 401, r)
        r = fr.call("GET", "/snapshot")
        check("missing token -> 401", r["status"] == 401, r)
        r = fr.call("POST", "/processes/kill", {"X-Pulse-Token": TOK, "Content-Type": "application/json"}, json.dumps({"pid": 1}))
        check("kill pid 1 refused by agent policy", r["status"] in (400, 403), r)
        r = fr.call("POST", "/processes/kill", {"X-Pulse-Token": TOK, "Content-Type": "application/json"}, json.dumps({"pid": victim.pid}))
        check("kill via relay -> 200", r["status"] == 200, r)
        check("kill is AUDITed in agent.log", "AUDIT" in log_of(tmp) and str(victim.pid) in log_of(tmp))
        r = fr.call("GET", "/nope", {"X-Pulse-Token": TOK})
        check("unknown path -> agent's 404", r["status"] == 404, r)
        # --- POST /relay/device-token: LAN-paired phone gets relay access -----
        def lan_mint(token=TOK, body=b'{"name": "Bill\'s iPhone\\n"}', extra=None):
            req = urllib.request.Request(f"http://127.0.0.1:{PORT_ON}/relay/device-token", data=body, method="POST",
                                         headers={"X-Pulse-Token": token, "Content-Type": "application/json", **(extra or {})})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"{}")
        st, j = lan_mint()
        check("LAN /relay/device-token -> 200 with relay pairing info",
              st == 200 and j.get("deviceToken") == "d" * 43 and j.get("agentId") == aid
              and j.get("relayUrl") == f"http://127.0.0.1:{RPORT}" and j.get("deviceTokenId") == 1, (st, j))
        check("mint used agent secret + agentId, label from name (control chars stripped)",
              fr.mints[-1] == (aid, "Bill's iPhone"), fr.mints)
        check("mint is AUDITed without the device token", "AUDIT relay device token minted id=1" in log_of(tmp)
              and "d" * 43 not in log_of(tmp))
        st, j = lan_mint(body=b"{}")
        check("no name -> default label", st == 200 and fr.mints[-1][1] == "Phone", (st, fr.mints))
        n = len(fr.mints)
        st, _ = lan_mint(token="wrong")
        check("LAN /relay/device-token bad token -> 401, no mint", st == 401 and len(fr.mints) == n)
        r = fr.call("POST", "/relay/device-token", {"X-Pulse-Token": TOK, "Content-Type": "application/json"}, "{}")
        check("/relay/device-token through the relay -> 403, no mint", r["status"] == 403 and len(fr.mints) == n, r)
        r = fr.call("POST", "/relay/device-token", {"X-Pulse-Token": TOK, "x-coregauge-via-relay": "", "X-CoreGauge-Via-Relay": ""}, "{}")
        check("frame can't clear the via-relay stamp -> still 403", r["status"] == 403 and len(fr.mints) == n, r)
        fr.refuse_mint = True
        st, j = lan_mint()
        check("relay refuses the mint -> 502", st == 502, (st, j))
        fr.refuse_mint = False
        fr.drop()
        check("reconnects after relay drop", fr.wait_conns(2))
        r = fr.call("GET", "/health", {"X-Pulse-Token": TOK})
        check("works after reconnect", r["status"] == 200, r)
        # --- relay-pushed Premium state -> /health relay.premium ---------------
        def health():
            return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT_ON}/health", timeout=5).read())
        def push(obj):
            A._ws_send(fr.sock, 1, json.dumps(obj).encode(), mask=False)
        def wait_premium(want, t=5):
            end = time.time() + t
            while time.time() < end:
                if health()["relay"].get("premium") == want: return True
                time.sleep(0.1)
            return False
        check("no push yet -> no relay.premium in /health", "premium" not in health()["relay"])
        exp = "2027-01-21T00:00:00Z"
        push({"type": "entitlement", "mode": "enforced", "entitled": True, "expires": exp})
        check("entitlement push -> /health relay.premium", wait_premium({"mode": "enforced", "entitled": True, "expires": exp}))
        check("today's relay: the PC doesn't offer alerts", health()["features"] == ["history"], health())
        push({"type": "entitlement", "mode": "enforced", "entitled": True, "expires": None, "alerts": True})
        check("a relay that takes alerts: /health features say so",
              wait_premium({"mode": "enforced", "entitled": True, "expires": None})
              and health()["features"] == ["history", "alertEvents"], health())
        push({"type": "entitlement", "mode": "bogus", "entitled": "yes"})
        push({"type": "entitlement", "mode": "enforced", "entitled": False, "expires": None})
        check("malformed push ignored, expiry push -> entitled false",
              wait_premium({"mode": "enforced", "entitled": False, "expires": None}))
        check("premium changes logged", "relay: premium active" in log_of(tmp) and "relay: premium inactive" in log_of(tmp))
        r = fr.call("GET", "/health", {"X-Pulse-Token": TOK})
        check("replay still works after pushes", r["status"] == 200, r)
        fr.drop()
        check("reconnects after drop (premium phase)", fr.wait_conns(3))
        check("new connection without a push -> premium unknown again", "premium" not in health()["relay"])
        # The real relay pushes entitlement right behind the 101 response; both
        # can arrive in one read, and the frame must not be swallowed.
        ent = json.dumps({"type": "entitlement", "mode": "enforced", "entitled": True, "expires": None}).encode()
        fr.early = bytes([0x81, len(ent)]) + ent
        fr.drop()
        check("reconnects with a push glued to the 101", fr.wait_conns(4))
        check("push glued to the 101 is not lost", wait_premium({"mode": "enforced", "entitled": True, "expires": None}))
        fr.early = b""
        r = fr.call("GET", "/snapshot?x=\u20ac", {"X-Pulse-Token": TOK})
        check("unencodable path -> 400 reply, not a silent timeout", r["status"] == 400, r)
        r = fr.call("GET", "/health")
        check("stream still in sync", r["status"] == 200, r)
        # --- POST /pair inline mint + scoped POST /relay/device-token -> POST /pair/revoke revokes both on relay ---
        fr.deletes.clear(); fr.revoked_ids.clear(); fr.next_mint_id = iter([11, 12])
        def _post_json(path, body, tok=None):
            hdrs = {"Content-Type": "application/json"}
            if tok: hdrs["X-Pulse-Token"] = tok
            req = urllib.request.Request(f"http://127.0.0.1:{PORT_ON}{path}",
                                         data=json.dumps(body).encode(), method="POST", headers=hdrs)
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        st_ps, j_ps = _post_json("/pair/start", {}, tok=TOK)
        j_pd = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT_ON}/pair/discover", timeout=5).read())
        proof_r = A.compute_pairing_proof(j_ps["code"], "127.0.0.1", PORT_ON, j_pd["pairNonce"])
        st_pr, j_pr = _post_json("/pair", {"proof": proof_r, "nonce": j_pd["pairNonce"], "label": "RelayPaired"})
        check("POST /pair with relay enabled mints inline deviceToken (id=11) without exposing deviceTokenId",
              st_ps == 200 and st_pr == 200 and j_pr.get("deviceToken") == "d" * 43 and "deviceTokenId" not in j_pr, j_pr)
        scoped_tok = j_pr["token"]; cid_r = j_pr["clientId"]
        st_dt2, j_dt2 = lan_mint(token=scoped_tok, body=b'{"name": "RelayPairedUpgrade"}')
        check("scoped POST /relay/device-token mints id=12", st_dt2 == 200 and j_dt2.get("deviceTokenId") == 12, (st_dt2, j_dt2))
        stored_devs = json.load(open(os.path.join(tmp, "paired_devices.json"), encoding="utf-8"))["devices"]
        check("paired_devices.json stores both relayDeviceTokenIds [11, 12]",
              len(stored_devs) == 1 and stored_devs[0].get("relayDeviceTokenIds") == [11, 12], stored_devs)
        st_rv, j_rv = _post_json("/pair/revoke", {"id": cid_r}, tok=TOK)
        check("POST /pair/revoke revokes both relay device tokens (11 & 12) and returns relayRevoked=True",
              st_rv == 200 and j_rv == {"ok": True, "id": cid_r, "relayRevoked": True, "viewLinkInvalidated": False}
              and [p for p, _ in fr.deletes] == ["/agent/device-tokens/11", "/agent/device-tokens/12"]
              and fr.revoked_ids == {11, 12},
              (st_rv, j_rv, fr.deletes))
        fr.next_mint_id = None
        lg = log_of(tmp)
        check("state-change log lines, no secret",
              "relay: connected" in lg and "relay: disconnected" in lg
              and "s" * 64 not in lg and scoped_tok not in lg and j_ps["code"] not in lg)
    finally:
        victim.kill(); stop_agent(tmp, proc)
    # --- R-5b: in-process RelayClient against relay-side 401s -------------------
    rtmp = tempfile.mkdtemp(prefix="pulse_relay_r5b_")
    A.RELAY_SECRET_PATH = os.path.join(rtmp, "relay_secret.json")
    logs = []; A.log = logs.append; A.RelayClient.BACKOFF_CAP = 0.05
    cfg = {"relayUrl": f"http://127.0.0.1:{RPORT}", "port": PORT_ON, "token": TOK}
    def stale_secret():
        with open(A.RELAY_SECRET_PATH, "w") as f: json.dump({"agentSecret": "s" * 64}, f)
    try:
        stale_secret(); fr.known = False; c0, r0 = fr.conns, fr.registers
        rc = A.RelayClient(cfg, "agent-r5b"); rc.start()
        ok = fr.wait_conns(c0 + 1); rc.stop(); rc.join(5)
        check("unknown agent -> re-register once with tokenProof -> connected",
              ok and fr.registers == r0 + 1 and fr.proof == hashlib.sha256(TOK.encode()).hexdigest(), (fr.registers, fr.proof))
        # --- alert events: only for Premium, kept until the relay acks ---------
        stale_secret(); fr.events.clear(); c0 = fr.conns
        rc = A.RelayClient(cfg, "agent-events"); rc.start(); fr.wait_conns(c0 + 1)
        def tell(o): A._ws_send(fr.sock, 1, json.dumps(o).encode(), mask=False)
        def got_events(n, t=5):
            end = time.time() + t
            while time.time() < end and len(fr.events) < n: time.sleep(0.05)
            return list(fr.events)
        OLD_RELAY = {"type": "entitlement", "mode": "enforced", "entitled": True, "expires": None}
        PREMIUM = {**OLD_RELAY, "alerts": True}
        ev = {"event": "job", "at": A._rfc3339(time.time()), "part": "gpu", "seconds": 900, "usage": 91.5}
        rc.notify(ev); time.sleep(0.5)
        check("no Premium -> the relay hears nothing", fr.events == [], fr.events)
        tell(OLD_RELAY); time.sleep(0.5)
        check("Premium, but a relay without alerts -> it hears nothing", fr.events == [], fr.events)
        tell({**PREMIUM, "entitled": False}); time.sleep(0.5)
        check("a relay with alerts, but no Premium -> it hears nothing", fr.events == [], fr.events)
        tell(PREMIUM)
        check("Premium -> the waiting event is sent as one frame", got_events(1) == [{"type": "event", **ev}], fr.events)
        fr.drop(); fr.wait_conns(c0 + 2); time.sleep(0.2); tell(PREMIUM)
        check("no ack -> sent again after the reconnect", got_events(2)[1:] == [{"type": "event", **ev}], fr.events)
        tell({"type": "eventAck", "event": "job", "at": "another"}); time.sleep(0.2)
        check("an ack for another event changes nothing", rc._events == {"job": ev}, rc._events)
        tell({"type": "eventAck", "event": "job", "at": ev["at"]}); time.sleep(0.2)
        check("acked -> forgotten", rc._events == {}, rc._events)
        rc.stop(); rc.join(5)
        stale_secret(); fr.reject_all = True; logs.clear()
        rc = A.RelayClient(cfg, "agent-r5b"); rc.start(); rc.join(15)
        check("always-401 -> thread exits after 5 with one log line", not rc.is_alive() and
              sum("credentials rejected 5x" in l for l in logs) == 1, logs)
    finally:
        fr.reject_all = False; shutil.rmtree(rtmp, ignore_errors=True)
    print(f"PASS {PASS} checks")

if __name__ == "__main__":
    main()
