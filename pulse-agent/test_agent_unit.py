"""Unit tests for PulseAgent audit fixes (process cap/interleave, stale _proc_map,
PDH retry, sidecar freshness, collect_now freshness, net/disk clamp, adaptive
live/idle cadence, and ?sort= / blank query params).

Runs completely offline without binding real external ports (or uses an
ephemeral localhost socket for ?sort= HTTP handler checks).
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest import mock

import psutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent

_tmpdir = tempfile.mkdtemp(prefix="pulse_unit_")
_REAL_LOG = agent.LOG_PATH
agent.LOG_PATH = os.path.join(_tmpdir, "test-unit.log")

PASS = 0


def check(name, cond, detail=""):
    global PASS
    assert cond, f"FAIL: {name} ({detail})"
    PASS += 1
    print(f"  ok: {name}")


def _make_sampler(cfg=None, clock=None, wall=None):
    with mock.patch("agent.get_os_version", return_value="TestOS"), \
         mock.patch("agent._cpu_times_per_core", return_value=[]):
        return agent.Sampler(cfg or {}, clock=clock, wall=wall)


def _invoke_snapshot(sampler, config, query):
    """Drive Handler._snapshot without a real socket."""
    sent = {}

    class FakeHandler:
        def __init__(self):
            self.server = SimpleNamespace(sampler=sampler, config=config)

        def _send(self, code, payload):
            sent["code"] = code
            sent["payload"] = payload

    h = FakeHandler()
    agent.Handler._snapshot(h, query)
    return sent["code"], sent["payload"]


try:
    # 1. Process-list cap: >cap processes with null GPU fields -> interleave CPU + memory
    #    and verify ?sort=memory returns the top-memory PID.
    fake_procs = []
    for i in range(150):
        pid = 1000 + i
        # High CPU on pids 1000..1079, low CPU + huge memory on pid 1149
        cpu_val = float(150 - i) if i < 80 else 0.1
        mem_bytes = (5000 if i == 149 else (100 + i)) * 1_000_000
        fake_procs.append((pid, f"proc{i}.exe", cpu_val, mem_bytes))

    class FakeProc:
        def __init__(self, pid, cpu_val, mem_bytes):
            self.pid = pid
            self._cpu = cpu_val
            self._mem = mem_bytes

        def cpu_percent(self, _interval=None):
            return self._cpu

        def memory_info(self):
            return SimpleNamespace(rss=self._mem)

    def make_fake_iter(items):
        return [SimpleNamespace(info={"pid": p, "name": n}) for p, n, _, _ in items]

    proc_lookup = {p: FakeProc(p, c, m) for p, _, c, m in fake_procs}
    sam = _make_sampler({"processListCap": 100, "topPerMetric": 60})
    with mock.patch.object(sam, "_gpu_process_stats", return_value=({}, {}, {})), \
         mock.patch("psutil.process_iter", side_effect=lambda *_: make_fake_iter(fake_procs)), \
         mock.patch("psutil.Process", side_effect=lambda pid: proc_lookup[pid]):
        # First call baselines cpu_percent -> 0; second call reads cpu_val
        sam._collect_processes()
        res = sam._collect_processes()

    check("process cap <= 100", len(res) == 100, len(res))
    pids = {e["pid"] for e in res}
    check("top memory pid (1149) kept when >cap and GPU null", 1149 in pids)
    check("top cpu pid (1000) kept", 1000 in pids)

    sam.snapshot = {"processes": res}
    code, payload = _invoke_snapshot(sam, sam.config, "sort=memory")
    check("?sort=memory returns 200", code == 200)
    check("?sort=memory puts top memory pid first",
          payload["processes"][0]["pid"] == 1149, payload["processes"][0])

    # Blank ?sort= -> 400
    code_blank, _ = _invoke_snapshot(sam, sam.config, "sort=")
    check("blank ?sort= -> 400", code_blank == 400)
    code_bad, _ = _invoke_snapshot(sam, sam.config, "sort=bogus")
    check("unknown ?sort= -> 400", code_bad == 400)

    # Also check GPU active interleaving when GPU fields are non-null
    sam_gpu = _make_sampler({"processListCap": 6, "topPerMetric": 4})
    gpu_mem = {1148: 4096.0, 1000: 60.0}
    gpu_util = {1147: 88.0}
    with mock.patch.object(sam_gpu, "_gpu_process_stats",
                           return_value=(gpu_mem, gpu_util, {1148: 3500.04})), \
         mock.patch("psutil.process_iter", side_effect=lambda *_: make_fake_iter(fake_procs)), \
         mock.patch("psutil.Process", side_effect=lambda pid: proc_lookup[pid]):
        sam_gpu._collect_processes()
        res_gpu = sam_gpu._collect_processes()
    gpu_pids = {e["pid"] for e in res_gpu}
    check("GPU active interleave keeps top cpu, mem, gpuMem, gpuUtil under cap=6",
          {1000, 1149, 1148, 1147}.issubset(gpu_pids), gpu_pids)
    check("a program's VRAM goes out next to all of its GPU memory: 0 when none of "
          "it is on a card, null when it doesn't use the GPU",
          {e["pid"]: (e["gpuMemoryMB"], e.get("vramMB", "missing")) for e in res_gpu
           if e["pid"] in (1148, 1000, 1149)}
          == {1148: (4096.0, 3500.0), 1000: (60.0, 0.0), 1149: (None, None)}, res_gpu)

    # 2. Stale _proc_map on reused PID
    sam_reuse = _make_sampler()
    calls = {"n": 0}

    class StaleProc:
        def cpu_percent(self, _=None):
            if calls["n"] >= 1:
                raise psutil.NoSuchProcess(555)
            return 10.0

        def memory_info(self):
            return SimpleNamespace(rss=10_000_000)

    class FreshProc:
        def cpu_percent(self, _=None):
            return 25.0

        def memory_info(self):
            return SimpleNamespace(rss=20_000_000)

    stale_obj = StaleProc()
    fresh_obj = FreshProc()
    with mock.patch.object(sam_reuse, "_gpu_process_stats", return_value=({}, {}, {})), \
         mock.patch("psutil.process_iter", side_effect=lambda *_: [SimpleNamespace(info={"pid": 555, "name": "reuse.exe"})]), \
         mock.patch("psutil.Process", side_effect=lambda pid: stale_obj if calls["n"] == 0 else fresh_obj):
        sam_reuse._collect_processes()
        check("reused pid cached initially", sam_reuse._proc_map.get(555) is stale_obj)
        calls["n"] = 1
        sam_reuse._collect_processes()
        check("stale proc popped on NoSuchProcess despite pid in seen",
              555 not in sam_reuse._proc_map)
        calls["n"] = 2
        out_reuse = sam_reuse._collect_processes()
        check("reused pid re-created with fresh Process",
              sam_reuse._proc_map.get(555) is fresh_obj and len(out_reuse) == 1)

    # 3. PDH retry deadline with fake win32pdh
    mono_t = [100.0]
    sam_pdh = _make_sampler(clock=lambda: mono_t[0])
    pdh_state = {"open_calls": 0, "fail": True, "closed": 0}

    class FakeWin32Pdh:
        PDH_FMT_DOUBLE = 1

        def OpenQuery(self):
            pdh_state["open_calls"] += 1
            if pdh_state["fail"]:
                raise RuntimeError("pdh busy")
            return "Q1"

        def AddCounter(self, q, path):
            return path

        def CollectQueryData(self, q):
            return None

        def GetFormattedCounterArray(self, handle, fmt):
            luid = "luid_0x00000000_0x0000D3A1_phys_0"
            if "Adapter Memory" in handle:
                return {luid: 1048576.0}
            if "Dedicated" in handle:
                return {f"pid_42_{luid}": 10 * 1048576.0}
            if "Local" in handle:
                return {f"pid_42_{luid}": 9 * 1048576.0}
            if "Shared" in handle:
                return {f"pid_42_{luid}": 2 * 1048576.0}
            return {
                f"pid_42_{luid}_eng_0_engtype_3D": 12.5,
                f"pid_42_{luid}_eng_1_engtype_3D": 7.5,
                f"pid_42_{luid}_eng_2_engtype_Copy": 5.0,
            }

        def CloseQuery(self, q):
            pdh_state["closed"] += 1

    with mock.patch.object(agent, "win32pdh", FakeWin32Pdh()):
        m1, u1, v1 = sam_pdh._gpu_process_stats()
        check("PDH fail returns empty and sets 60s retry",
              m1 == {} and u1 == {} and v1 == {} and sam_pdh._dx._pdh_retry_at == 160.0
              and sam_pdh._dx._pdh_query is None)
        mono_t[0] = 130.0
        sam_pdh._gpu_process_stats()
        check("PDH does not retry before deadline", pdh_state["open_calls"] == 1)
        pdh_state["fail"] = False
        mono_t[0] = 160.0
        m2, u2, _v2 = sam_pdh._gpu_process_stats()
        check("PDH retries at deadline (base collect)",
              pdh_state["open_calls"] == 2 and m2 == {} and u2 == {})
        mono_t[0] = 161.0
        m3, u3, v3 = sam_pdh._gpu_process_stats()
        check("PDH returns stats on post-warmup collect",
              round(m3[42], 1) == 12.0 and round(u3[42], 1) == 20.0)
        check("PDH: only memory on the card counts as VRAM", v3 == {42: 9.0}, v3)

    # 4. Sidecar temperature freshness (>10s stale -> None)
    def fake_sidecar_url(payload):
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(payload).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: False
        return resp

    now_wall = [1_700_000_000.0]
    with mock.patch("agent.time.time", side_effect=lambda: now_wall[0]):
        with agent._sidecar_lock:
            agent._sidecar_cache["ts"] = 0.0
            agent._sidecar_cache["temp"] = None
        with mock.patch("agent._NO_PROXY_OPENER.open",
                        return_value=fake_sidecar_url({"cpuTempC": 62.4, "updatedAt": now_wall[0] - 15.0})):
            check("sidecar stale (>10s) -> None", agent._sensor_sidecar_temperature() is None)
        with agent._sidecar_lock:
            agent._sidecar_cache["ts"] = 0.0
        with mock.patch("agent._NO_PROXY_OPENER.open",
                        return_value=fake_sidecar_url({"cpuTempC": 62.4, "updatedAt": now_wall[0] - 2.0})):
            check("sidecar fresh (<10s) -> 62.4", agent._sensor_sidecar_temperature() == 62.4)

    # 5. Adaptive live/idle cadence + collect_now() 2s freshness guard
    clk = [1000.0]
    wl = [2000.0]
    sam_cad = _make_sampler(
        {"liveWindowSeconds": 10.0, "idleUpdateSeconds": 60.0},
        clock=lambda: clk[0], wall=lambda: wl[0],
    )
    collect_count = {"n": 0}
    sam_cad._collect = lambda: (collect_count.__setitem__("n", collect_count["n"] + 1) or {"n": collect_count["n"]})

    check("initially live", sam_cad._is_live() is True)
    wl[0] = 2010.0
    check("at exact liveWindowSeconds boundary still live", sam_cad._is_live() is True)
    wl[0] = 2010.1
    check("past liveWindowSeconds -> idle", sam_cad._is_live() is False)
    sam_cad.note_activity()
    check("note_activity restores live", sam_cad._is_live() is True)

    # collect_now() when snapshot is None collects once; within <=2.0s skips; >2.0s collects
    sam_cad.collect_now()
    check("collect_now collects when snapshot is None", collect_count["n"] == 1)
    clk[0] = 1001.5
    sam_cad.collect_now()
    check("collect_now skips when snapshot_age <= 2.0", collect_count["n"] == 1)
    clk[0] = 1002.5
    sam_cad.collect_now()
    check("collect_now collects when snapshot_age > 2.0", collect_count["n"] == 2)

    # 6. Negative network/disk counter deltas clamp to 0.0
    clk_nd = [500.0]
    sam_nd = _make_sampler(clock=lambda: clk_nd[0])
    sam_nd._last_net = SimpleNamespace(bytes_recv=10_000, bytes_sent=5_000)
    sam_nd._last_disk = SimpleNamespace(read_bytes=20_000, write_bytes=30_000)
    sam_nd._last_tick = 499.0
    with mock.patch("psutil.cpu_percent", return_value=10.0), \
         mock.patch("psutil.cpu_freq", return_value=None), \
         mock.patch("agent._cpu_times_per_core", return_value=[]), \
         mock.patch("psutil.virtual_memory", return_value=SimpleNamespace(total=16e9, available=8e9)), \
         mock.patch("agent._swap_counters", return_value=(0, 0)), \
         mock.patch("psutil.net_io_counters", return_value=SimpleNamespace(bytes_recv=100, bytes_sent=50)), \
         mock.patch("psutil.disk_io_counters", return_value=SimpleNamespace(read_bytes=100, write_bytes=50)), \
         mock.patch("psutil.disk_usage", side_effect=OSError("no C")), \
         mock.patch.object(sam_nd, "_poll_gpu"), \
         mock.patch.object(sam_nd, "_cpu_temperature", return_value=None), \
         mock.patch.object(sam_nd, "_collect_processes", return_value=[]):
        snap_nd = sam_nd._collect()
    check("negative net delta clamped to 0.0",
          snap_nd["network"]["downloadKBs"] == 0.0 and snap_nd["network"]["uploadKBs"] == 0.0)
    check("negative disk delta clamped to 0.0",
          snap_nd["disk"]["readMBs"] == 0.0 and snap_nd["disk"]["writeMBs"] == 0.0)

    # 7. Windows 11 keeps ProductName "Windows 10 ..." in the registry
    check("build 22000+ is Windows 11",
          agent._windows_name("Windows 10 Pro", "24H2", 26100) == "Windows 11 Pro 24H2")
    check("Windows 10 build stays Windows 10",
          agent._windows_name("Windows 10 Home", "22H2", 19045) == "Windows 10 Home 22H2")
    check("Server name untouched",
          agent._windows_name("Windows Server 2025 Standard", "", 26100)
          == "Windows Server 2025 Standard")

    # 8. config.json saved with a UTF-8 BOM (Notepad, PowerShell 5) keeps its token
    bom_cfg = os.path.join(_tmpdir, "bom.json")
    with open(bom_cfg, "w", encoding="utf-8-sig") as f:
        json.dump({"token": "bom-token", "port": 9123}, f)
    cfg_bom = agent.load_config(bom_cfg)
    os.remove(bom_cfg)
    check("BOM config is read", (cfg_bom["token"], cfg_bom["port"]) == ("bom-token", 9123))

    # 8b. First run loads the config from two threads; both must end up with
    # the token that was saved, or the agent refuses the app.
    race_cfg = os.path.join(_tmpdir, "race.json")
    agree = True
    for _ in range(100):
        got = []
        threads = [threading.Thread(target=lambda: got.append(agent.load_config(race_cfg)["token"]))
                   for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        with open(race_cfg, encoding="utf-8") as f:
            agree = agree and got == [json.load(f)["token"]] * 2
        os.remove(race_cfg)
    check("simultaneous first loads share one saved token", agree)

    # 9. Localized console output that the default codec rejects must not
    # break /power or the first-run firewall check (0x81 = u-umlaut in cp850,
    # undefined in cp1252 and invalid UTF-8).
    import pulse_agent_main
    real_run = subprocess.run

    def fake_tool(rc):
        code = f"import sys; sys.stderr.buffer.write(b'f\\x81r'); sys.stdout.buffer.write(b'f\\x81r'); sys.exit({rc})"
        return lambda args, **kw: real_run([sys.executable, "-c", code], **kw)

    def invoke_power(action):
        sent = {}
        h = SimpleNamespace(server=SimpleNamespace(config={"powerDelaySeconds": 10}),
                            _client_ip=lambda: "test",
                            _send=lambda code, payload: sent.update(code=code, payload=payload))
        agent.Handler._power(h, {"action": action})
        return sent["code"], sent["payload"]

    with mock.patch("subprocess.run", side_effect=fake_tool(1116 % 256)):
        code, payload = invoke_power("cancel")
        check("undecodable shutdown.exe output is still reported",
              code == 200 and payload["ok"] is False and payload["detail"].startswith("f"), payload)
        check("undecodable netsh output is not a crash",
              pulse_agent_main.rule_exists(8770) is False)
    with mock.patch("subprocess.run", side_effect=fake_tool(0)):
        code, payload = invoke_power("restart")
        check("restart reports its countdown",
              (code, payload) == (200, {"ok": True, "action": "restart", "delaySeconds": 10}), payload)

    # 10. An install from before LAN discovery gets one prompt for its rule.
    prompts = []
    with mock.patch.object(pulse_agent_main, "app_dir", lambda: _tmpdir), \
            mock.patch.object(pulse_agent_main, "_rule_exists", lambda name: name != pulse_agent_main.DISCOVERY_RULE), \
            mock.patch.object(pulse_agent_main, "is_admin", lambda: False), \
            mock.patch.object(pulse_agent_main, "elevate_and_add", lambda port, rule: prompts.append(rule)), \
            mock.patch.object(agent, "load_config", lambda: {"discoveryEnabled": True}):
        pulse_agent_main.ensure_discovery_rule(8770)
        pulse_agent_main.ensure_discovery_rule(8770)
    os.remove(os.path.join(_tmpdir, "discovery_rule_asked"))
    check("discovery firewall rule is asked for once", prompts == [pulse_agent_main.DISCOVERY_RULE], prompts)
    with mock.patch.object(pulse_agent_main, "_rule_exists", lambda name: False), \
            mock.patch.object(pulse_agent_main, "_add_rule", lambda name, *m: prompts.append(m) or "TCP" in m[0]):
        check("first run adds both rules", pulse_agent_main.add_rule(8770) and
              [m[0] for m in prompts[1:]] == ["protocol=UDP", "protocol=TCP"], prompts)

    print(f"ALL AGENT UNIT TESTS PASSED ({PASS} checks)")
finally:
    agent.LOG_PATH = _REAL_LOG
    try:
        os.remove(os.path.join(_tmpdir, "test-unit.log"))
        os.rmdir(_tmpdir)
    except OSError:
        pass
