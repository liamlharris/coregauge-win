"""PairedDevices store: schema, atomic 0600 writes, SHA-256 only, unreadable-file preservation, 60 s lastUsedAt flush throttle, revoke, concurrency."""
import hashlib, http.client, json, os, shutil, stat, sys, tempfile, threading
from types import SimpleNamespace
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import agent as A

tmpdir = tempfile.mkdtemp(prefix="pulse_pair_store_")
A.LOG_PATH = os.path.join(tmpdir, "test.log")

try:
    # 1. Default path reuses the same directory as config.json / agent_id.json
    assert os.path.dirname(A.PAIRED_DEVICES_PATH) == os.path.dirname(A.CONFIG_PATH)
    assert os.path.dirname(A.PAIRED_DEVICES_PATH) == os.path.dirname(A.AGENT_ID_PATH)
    assert os.path.basename(A.PAIRED_DEVICES_PATH) == "paired_devices.json"

    # Fake clocks
    mono = [1000.0]
    wall = [1767000000.0]
    path = os.path.join(tmpdir, "paired_devices.json")

    # 2. Empty start when file does not exist; does not create file on init
    store = A.PairedDevices(path=path, clock=lambda: mono[0], wall=lambda: wall[0])
    assert store.list() == []
    assert not os.path.exists(path)
    assert store.match("anything") is None

    # 3. add() writes exact schema atomically, stores SHA-256 only (never plaintext)
    tok1 = "a" * 64
    tok2 = "b" * 64
    rec1 = store.add(tok1, label="Liam's iPhone", ip="192.168.1.45", device_id="dev-1")
    rec2 = store.add(tok2, label="iPad", ip="192.168.1.46")
    assert rec1["id"] == "dev-1"
    assert rec1["tokenSha256"] == hashlib.sha256(tok1.encode()).hexdigest()
    assert os.path.exists(path)
    assert not os.path.exists(path + ".tmp")  # atomic replace cleaned up tmp

    raw = open(path, "r", encoding="utf-8").read()
    assert tok1 not in raw and tok2 not in raw, "plaintext token leaked to disk"
    on_disk = json.loads(raw)
    assert on_disk["version"] == 1
    assert len(on_disk["devices"]) == 2
    assert set(on_disk["devices"][0].keys()) == {
        "id", "label", "tokenSha256", "createdAt", "lastUsedAt", "ip"
    }
    assert on_disk["devices"][0]["tokenSha256"] == hashlib.sha256(tok1.encode()).hexdigest()
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    # 4. list() returns copies without tokenSha256
    listed = store.list()
    assert len(listed) == 2
    assert "tokenSha256" not in listed[0]
    listed[0]["label"] = "mutated"
    assert store.list()[0]["label"] == "Liam's iPhone"

    # 5. match() constant-time SHA-256 + lastUsedAt throttled to >= 60 s
    saves = []
    real_replace = A.os.replace
    def spy_replace(src, dst):
        saves.append((mono[0], dst))
        return real_replace(src, dst)
    A.os.replace = spy_replace
    try:
        # Advance 10 s (< 60 s): updates in memory, does NOT flush to disk
        mono[0] += 10.0
        wall[0] += 10.0
        hit = store.match(tok1)
        assert hit is not None and hit["id"] == "dev-1"
        assert len(saves) == 0, saves
        # In-memory lastUsedAt updated; on-disk still has creation timestamp
        assert store.list()[0]["lastUsedAt"] != on_disk["devices"][0]["lastUsedAt"]
        disk_mid = json.loads(open(path, "r", encoding="utf-8").read())
        assert disk_mid["devices"][0]["lastUsedAt"] == on_disk["devices"][0]["lastUsedAt"]

        # Rapid polling up to 59.9 s since add(): still 0 disk writes
        mono[0] = 1059.9
        wall[0] += 49.0
        assert store.match(tok1)["id"] == "dev-1"
        assert len(saves) == 0, saves

        # At 60.0 s since last flush: flushes to disk once
        mono[0] = 1060.0
        wall[0] += 1.0
        hit2 = store.match(tok1, ip="192.168.1.99")
        assert hit2["ip"] == "192.168.1.99"
        assert len(saves) == 1, saves
        disk_after = json.loads(open(path, "r", encoding="utf-8").read())
        assert disk_after["devices"][0]["lastUsedAt"] == hit2["lastUsedAt"]
        assert disk_after["devices"][0]["ip"] == "192.168.1.99"

        # Next match 30 s later does NOT flush
        mono[0] = 1090.0
        wall[0] += 30.0
        assert store.match(tok2)["id"] == rec2["id"]
        assert len(saves) == 1, saves

        # Non-matching, empty, None, non-ASCII tokens return None and never crash
        assert store.match("c" * 64) is None
        assert store.match("") is None
        assert store.match(None) is None
        assert store.match("héllo-\ud800") is None
        assert len(saves) == 1, saves

        # flush() persists dirty lastUsedAt immediately; second flush is a no-op
        assert store.flush() is True
        assert len(saves) == 2, saves
        assert store.flush() is False
        assert len(saves) == 2, saves
    finally:
        A.os.replace = real_replace

    # 6. Reload from disk preserves devices and verifies tokens
    reloaded = A.PairedDevices(path=path, clock=lambda: mono[0], wall=lambda: wall[0])
    assert len(reloaded.list()) == 2
    assert reloaded.match(tok1)["id"] == "dev-1"
    assert reloaded.match(tok2)["id"] == rec2["id"]

    # 7. remove(), revoke(), pop(), match_id(), and optional relayDeviceTokenIds
    assert reloaded.match_id(tok1) == "dev-1"
    assert reloaded.match_id("c" * 64) is None

    # add_relay_device_token_id validates positive ints, deduplicates, persists, and exposes defensive copies
    assert reloaded.add_relay_device_token_id("dev-1", True) is False
    assert reloaded.add_relay_device_token_id("dev-1", 0) is False
    assert reloaded.add_relay_device_token_id("dev-1", -5) is False
    assert reloaded.add_relay_device_token_id("dev-1", "7") is False
    assert reloaded.add_relay_device_token_id("does-not-exist", 7) is False
    assert reloaded.add_relay_device_token_id("dev-1", 7) is True
    assert reloaded.add_relay_device_token_id("dev-1", 7) is True  # dedup
    assert reloaded.add_relay_device_token_id("dev-1", 12) is True
    # Entry without relay ids omits relayDeviceTokenIds from list()
    reloaded2 = A.PairedDevices(path=path, clock=lambda: mono[0], wall=lambda: wall[0])
    by_id = {d["id"]: d for d in reloaded2.list()}
    assert by_id["dev-1"].get("relayDeviceTokenIds") == [7, 12], by_id
    assert "relayDeviceTokenIds" not in by_id[rec2["id"]], by_id
    by_id["dev-1"]["relayDeviceTokenIds"].append(999)
    assert [d for d in reloaded2.list() if d["id"] == "dev-1"][0]["relayDeviceTokenIds"] == [7, 12]

    # add(..., relay_device_token_ids=...) persists deduplicated positive ints
    tok3 = "1" * 64
    rec3 = reloaded2.add(tok3, label="WithRelay", ip="192.168.1.47",
                         device_id="dev-3", relay_device_token_ids=[21, 21, 22])
    assert rec3["relayDeviceTokenIds"] == [21, 22]

    # pop() removes device, persists, returns metadata with relayDeviceTokenIds (no tokenSha256)
    popped = reloaded2.pop("dev-1")
    assert popped is not None and popped["id"] == "dev-1"
    assert popped["relayDeviceTokenIds"] == [7, 12]
    assert "tokenSha256" not in popped
    assert reloaded2.pop("dev-1") is None
    assert reloaded2.match("dev-1") is None and reloaded2.match_id(tok1) is None

    assert reloaded2.remove("does-not-exist") is False
    assert reloaded2.remove("dev-3") is True
    assert reloaded2.revoke(rec2["id"]) is True
    assert reloaded2.revoke(rec2["id"]) is False
    assert reloaded2.match(tok2) is None
    assert json.loads(open(path, "r", encoding="utf-8").read())["devices"] == []

    # Backwards-compatible loader handles legacy entries without relayDeviceTokenIds and empty []
    compat_path = os.path.join(tmpdir, "compat_devices.json")
    with open(compat_path, "w", encoding="utf-8") as f:
        json.dump({
            "version": 1,
            "devices": [
                {
                    "id": "legacy-1", "label": "Legacy", "tokenSha256": "a" * 64,
                    "createdAt": "2025-01-01T00:00:00Z", "lastUsedAt": "2025-01-01T00:00:00Z",
                    "ip": "192.168.1.10",
                },
                {
                    "id": "empty-2", "label": "Empty", "tokenSha256": "b" * 64,
                    "createdAt": "2025-01-01T00:00:00Z", "lastUsedAt": "2025-01-01T00:00:00Z",
                    "ip": "192.168.1.11", "relayDeviceTokenIds": [],
                },
            ],
        }, f)
    compat_store = A.PairedDevices(path=compat_path, clock=lambda: mono[0], wall=lambda: wall[0])
    assert len(compat_store.list()) == 2
    assert all("relayDeviceTokenIds" not in d for d in compat_store.list())
    assert compat_store.pop("legacy-1")["relayDeviceTokenIds"] == []

    # 8. Unreadable / corrupt file is left completely untouched (even across add/remove)
    for name, content in [
        ("bad_json.json", "{not valid json"),
        ("wrong_ver.json", json.dumps({"version": 99, "devices": []})),
        ("bad_list.json", json.dumps({"version": 1, "devices": "nope"})),
        ("bad_hash.json", json.dumps({"version": 1, "devices": [{"id": "x", "tokenSha256": "short"}]})),
        ("bad_relay_ids_type.json", json.dumps({"version": 1, "devices": [{
            "id": "x", "label": "X", "tokenSha256": "a" * 64,
            "createdAt": "2025-01-01T00:00:00Z", "lastUsedAt": "2025-01-01T00:00:00Z",
            "ip": "127.0.0.1", "relayDeviceTokenIds": "not-a-list",
        }]})),
        ("bad_relay_ids_elem.json", json.dumps({"version": 1, "devices": [{
            "id": "x", "label": "X", "tokenSha256": "a" * 64,
            "createdAt": "2025-01-01T00:00:00Z", "lastUsedAt": "2025-01-01T00:00:00Z",
            "ip": "127.0.0.1", "relayDeviceTokenIds": [True],
        }]})),
        ("bad_relay_ids_zero.json", json.dumps({"version": 1, "devices": [{
            "id": "x", "label": "X", "tokenSha256": "a" * 64,
            "createdAt": "2025-01-01T00:00:00Z", "lastUsedAt": "2025-01-01T00:00:00Z",
            "ip": "127.0.0.1", "relayDeviceTokenIds": [0],
        }]})),
    ]:
        bad = os.path.join(tmpdir, name)
        with open(bad, "w", encoding="utf-8") as f:
            f.write(content)
        s_bad = A.PairedDevices(path=bad, clock=lambda: mono[0], wall=lambda: wall[0])
        assert s_bad.list() == []
        s_bad.add("d" * 64, label="Temp", ip="127.0.0.1")
        assert s_bad.match("d" * 64) is not None  # works in memory
        assert open(bad, "r", encoding="utf-8").read() == content, f"{name} was modified"

    # 9. Empty token rejected by add()
    for bad_tok in ("", None, 123):
        try:
            store.add(bad_tok)
            raise AssertionError("expected ValueError")
        except ValueError:
            pass

    # 10. Thread safety under concurrent add / match / list / revoke
    conc_path = os.path.join(tmpdir, "concurrent.json")
    conc = A.PairedDevices(path=conc_path)
    errors = []
    def worker(i):
        try:
            tok = f"{i:064x}"
            r = conc.add(tok, label=f"dev-{i}", ip="10.0.0.1")
            for _ in range(10):
                assert conc.match(tok) is not None
                conc.list()
            assert conc.revoke(r["id"]) is True
        except Exception as e:
            errors.append(e)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert conc.list() == []

    # 11. Handler._authorized: master token OR paired-device token (whitespace
    #     stripped, constant-time, revocation, non-ASCII safety, real HTTP server)
    auth_path = os.path.join(tmpdir, "auth_devices.json")
    auth_mono = [2000.0]
    auth_wall = [1767001000.0]
    auth_store = A.PairedDevices(path=auth_path, clock=lambda: auth_mono[0],
                                 wall=lambda: auth_wall[0])
    master_tok = "master-" + "9" * 32
    paired_tok = "f" * 64
    paired_rec = auth_store.add(paired_tok, label="Test Phone", ip="192.168.1.50")

    fake_sampler = SimpleNamespace(
        _pc_name="TestPC",
        _is_live=lambda: True,
        note_activity=lambda: None,
        snapshot={"schema": 1, "pcName": "TestPC", "processes": []},
        snapshot_age=lambda: 0.0,
    )
    srv = A.PulseServer(("127.0.0.1", 0), A.Handler)
    srv.config = {"token": master_tok, "webViewer": False}
    srv.sampler = fake_sampler
    srv.paired_devices = auth_store
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    def _get_snapshot(headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/snapshot", headers=headers or {})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
        finally:
            conn.close()

    try:
        # Master token works (exact + with surrounding whitespace)
        st, body = _get_snapshot({"X-Pulse-Token": master_tok})
        assert st == 200 and body["pcName"] == "TestPC", (st, body)
        st, _ = _get_snapshot({"X-Pulse-Token": f"  {master_tok}\t "})
        assert st == 200, st

        # Paired-device token works (exact + with surrounding whitespace)
        auth_mono[0] += 10.0
        auth_wall[0] += 10.0
        st, body = _get_snapshot({"X-Pulse-Token": paired_tok})
        assert st == 200 and body["pcName"] == "TestPC", (st, body)
        assert auth_store.list()[0]["ip"] == "127.0.0.1"
        st, _ = _get_snapshot({"X-Pulse-Token": f"\t {paired_tok}  "})
        assert st == 200, st

        # Relay-proxied request must not overwrite stored LAN IP with 127.0.0.1
        auth_store._devices[0]["ip"] = "192.168.1.50"
        st, _ = _get_snapshot({"X-Pulse-Token": paired_tok, A._VIA_RELAY_HDR: "1"})
        assert st == 200, st
        assert auth_store.list()[0]["ip"] == "192.168.1.50"

        # Missing, empty, wrong, and non-ASCII tokens -> 401
        for bad_hdrs in (
            {},
            {"X-Pulse-Token": ""},
            {"X-Pulse-Token": "   "},
            {"X-Pulse-Token": "e" * 64},
            {"X-Pulse-Token": master_tok + "x"},
        ):
            st, _ = _get_snapshot(bad_hdrs)
            assert st == 401, (bad_hdrs, st)

        # Direct Handler._authorized check: non-ASCII / surrogate header -> False,
        # master token sets _auth_device_id=None, paired token sets _auth_device_id=dev_id
        fake_h = SimpleNamespace(
            headers={"X-Pulse-Token": "café-\ud800"},
            server=srv,
            _hdr_all=lambda _name: [],
            _client_ip=lambda: "127.0.0.1",
        )
        assert A.Handler._authorized(fake_h) is False
        assert fake_h._auth_device_id is None

        fake_master = SimpleNamespace(
            headers={"X-Pulse-Token": master_tok},
            server=srv,
            _hdr_all=lambda _name: [],
            _client_ip=lambda: "127.0.0.1",
        )
        assert A.Handler._authorized(fake_master) is True
        assert fake_master._auth_device_id is None

        fake_paired = SimpleNamespace(
            headers={"X-Pulse-Token": paired_tok},
            server=srv,
            _hdr_all=lambda _name: [],
            _client_ip=lambda: "127.0.0.1",
        )
        assert A.Handler._authorized(fake_paired) is True
        assert fake_paired._auth_device_id == paired_rec["id"]

        # Revoked paired-device token immediately returns 401; master still 200
        assert auth_store.revoke(paired_rec["id"]) is True
        st, _ = _get_snapshot({"X-Pulse-Token": paired_tok})
        assert st == 401, st
        st, _ = _get_snapshot({"X-Pulse-Token": master_tok})
        assert st == 200, st

        # Server without paired_devices attribute still authenticates master cleanly
        srv.paired_devices = None
        st, _ = _get_snapshot({"X-Pulse-Token": master_tok})
        assert st == 200, st
        st, _ = _get_snapshot({"X-Pulse-Token": paired_tok})
        assert st == 401, st
    finally:
        srv.shutdown()
        srv.server_close()

    print("test_pairing_store: all ok")
finally:
    shutil.rmtree(tmpdir, ignore_errors=True)
