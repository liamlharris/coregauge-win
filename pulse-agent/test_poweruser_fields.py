"""Power-user round battery — Windows port (additive /snapshot fields).

Mirrors pulse-linux test_poweruser_fields.py 1:1 (schema stays 1; the N7
state-machine scenarios are the SAME scripts and assertions — the Linux
machine is the reference implementation). Windows differences:
  * the N7 fakes drive subprocess.Popen (the Windows _smi uses Popen for
    the kill()+communicate(timeout=1) timeout path — reviewer r22 pointer
    c) and stub _resolve_nvidia_smi (the resolver caches — pointer b);
  * per-core/swap fakes patch psutil instead of /proc files;
  * PSI is Linux-only: the snapshot-shape check asserts pressure is null
    (platform contract) and a resolver section replaces the PSI section.

Red/green verifiable like the other batteries: run against a pre-change
backup with PULSE_AGENT_PY=agent.py.bak (expect exit 1 — the new helpers
do not exist). Green: default path, expect exit 0.

Never touches config.json, never binds a port, never prints the token.
The snapshot-shape test calls Sampler._collect() once (real psutil; ~1 s)
and asserts key presence/types only.
"""
import importlib.util
import os
import subprocess as _sp
import sys
import time as _time
from types import SimpleNamespace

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


# ---- 1. throttle bitmask parsing (NVML bit table, PROTOCOL.md order) -------
# r16-N2: NVML bits do NOT follow the vocabulary order -- the parser maps
# via THROTTLE_BITS. The single-bit cases below FAIL on the old positional
# map (mutation-verified on the Linux mirror: 0x4 -> sw_thermal,
# 0x2 -> sw_power_cap, etc).
check(mod._parse_throttle_reasons("0x0") == [],
      "throttle: empty mask -> [] (not throttled)")
check(mod._parse_throttle_reasons("0x0000000000000001") == ["gpu_idle"],
      "throttle: 0x1 -> gpu_idle (the real on-wire format)")
check(mod._parse_throttle_reasons("0x4") == ["sw_power_cap"],
      "throttle: 0x4 -> sw_power_cap (positional map said sw_thermal)")
check(mod._parse_throttle_reasons("0x2") == ["applications_clocks_setting"],
      "throttle: 0x2 -> applications_clocks_setting (positional said power_cap)")
check(mod._parse_throttle_reasons("0x20") == ["sw_thermal_slowdown"],
      "throttle: 0x20 -> sw_thermal_slowdown (positional said hw_power_brake)")
check(mod._parse_throttle_reasons("0x48") == ["hw_slowdown",
                                              "hw_thermal_slowdown"],
      "throttle: 0x48 combined -> PROTOCOL order")
check(mod._parse_throttle_reasons("0x102") == ["applications_clocks_setting",
                                               "display_clocks_setting"],
      "throttle: 0x102 -> bits 1+8 in PROTOCOL order (old map: sw_power_cap)")
check(mod._parse_throttle_reasons("0x1FF") == mod.THROTTLE_VOCAB,
      "throttle: bits 0-8 -> full vocabulary in order")
check(mod._parse_throttle_reasons("0x100000000") == [],
      "throttle: unknown bit 32 SKIPPED (never invented)")
check(mod._parse_throttle_reasons("garbage") is None,
      "throttle: unparseable -> None")
check(mod._parse_throttle_reasons("") is None and
      mod._parse_throttle_reasons(None) is None,
      "throttle: empty/None -> None")

# ---- 2. per-core times (fake psutil, ordered by index) ----------------------
# Windows convention (PROTOCOL.md): busy = user + system per LOGICAL core;
# interrupt/dpc time lives INSIDE kernel time — adding it would double-count
# (same rule as the aggregate _cpu_times). Ordering = psutil percpu index
# order (the logical layout). A core with total 0 (offline) is dropped; a
# psutil exception yields None.
real_cputimes = mod.psutil.cpu_times
FAKE_CORES = [
    SimpleNamespace(user=10.0, system=5.0, idle=80.0),   # busy 15 / total 95
    SimpleNamespace(user=7.0, system=7.0, idle=70.0),    # busy 14 / total 84
    SimpleNamespace(user=20.0, system=5.0, idle=70.0),   # busy 25 / total 95
    SimpleNamespace(user=0.0, system=0.0, idle=0.0),     # offline -> dropped
]
mod.psutil.cpu_times = lambda percpu=False: list(FAKE_CORES)
try:
    pc = mod._cpu_times_per_core()
    check(pc == [(15.0, 95.0), (14.0, 84.0), (25.0, 95.0)],
          f"perCore: index-order + busy=user+system, offline dropped (got {pc})")
finally:
    mod.psutil.cpu_times = real_cputimes


def _cputimes_boom(percpu=False):
    raise RuntimeError("no percpu on this box")


mod.psutil.cpu_times = _cputimes_boom
try:
    check(mod._cpu_times_per_core() is None, "perCore: psutil raises -> None")
finally:
    mod.psutil.cpu_times = real_cputimes


# ---- 3. nvidia-smi resolver (r22 pointer b: never a bare name) --------------
# Windows CreateProcess searches the application directory and cwd BEFORE
# PATH, so a bare "nvidia-smi" can be hijacked by a planted exe. The
# resolver yields an absolute System32/NVSMI path or None (cached for the
# process life). On a host without the exe (e.g. this Linux test box) the
# result is None; on the PC it must be an existing absolute path.
saved_path = mod._NVIDIA_SMI_PATH
saved_resolved = mod._NVIDIA_SMI_RESOLVED
try:
    mod._NVIDIA_SMI_PATH = None
    mod._NVIDIA_SMI_RESOLVED = False
    got = mod._resolve_nvidia_smi()
    check(got is None or (os.path.isabs(got) and os.path.isfile(got)),
          "N7-W: resolver yields None or an existing ABSOLUTE path (never bare)")
    check(got != "nvidia-smi",
          "N7-W: resolver never a bare name (CreateProcess hijack guard)")
    # cache: the second call must not re-probe the filesystem
    real_isfile = os.path.isfile
    probes = []

    def _counting_isfile(p):
        probes.append(p)
        return real_isfile(p)

    os.path.isfile = _counting_isfile
    try:
        again = mod._resolve_nvidia_smi()
    finally:
        os.path.isfile = real_isfile
    check(again == got and not probes,
          "N7-W: resolver caches (second call: 0 filesystem probes)")
finally:
    mod._NVIDIA_SMI_PATH = saved_path
    mod._NVIDIA_SMI_RESOLVED = saved_resolved


# ---- 4. swap counters (fake psutil.swap_memory) ------------------------------
real_swap = mod.psutil.swap_memory
try:
    mod.psutil.swap_memory = lambda: SimpleNamespace(total=32 * 2**30,
                                                     free=16 * 2**30)
    check(mod._swap_counters() == (32 * 2**30, 16 * 2**30),
          "swap: psutil total/free in bytes")
    mod.psutil.swap_memory = lambda: SimpleNamespace(total=0, free=0)
    check(mod._swap_counters() == (0, 0), "swap: no pagefile -> (0, 0)")
finally:
    mod.psutil.swap_memory = real_swap


# ---- 5. snapshot shape (one real collect; key presence + types) -------------
s = mod.Sampler({})
try:
    snap = s._collect()
except Exception as e:  # a dead collect is itself a failure
    snap = None
    print(f"FAIL snapshot: _collect raised {e!r}")
    FAILS.append("snapshot: collect")

if snap is not None:
    check(snap.get("schema") == 1, "snapshot: schema stays 1 (additive)")
    cpu = snap.get("cpu", {})
    check("perCore" in cpu, "snapshot: cpu.perCore key present")
    if cpu.get("perCore") is not None:
        import multiprocessing
        ncpu = multiprocessing.cpu_count()
        check(len(cpu["perCore"]) == ncpu,
              f"snapshot: perCore length == cpu_count ({ncpu})")
        check(all(isinstance(v, (int, float)) and 0.0 <= v <= 100.0
                  for v in cpu["perCore"]),
              "snapshot: perCore values 0-100")
    mem = snap.get("memory", {})
    check("swap" in mem, "snapshot: memory.swap key present")
    if mem.get("swap") is not None:
        check({"usedGB", "totalGB"} <= set(mem["swap"]),
              "snapshot: swap shape {usedGB,totalGB}")
    # Windows platform contract (PROTOCOL.md): PSI is Linux-only; the
    # Windows agent emits null — a fabricated 0.0 would violate the
    # null-means-unavailable convention (r16-N6).
    check("pressure" in snap and snap["pressure"] is None,
          "snapshot: pressure present and null (Windows contract)")
    gpu = snap.get("gpu")
    if gpu is not None:
        check("powerW" in gpu and "throttleReasons" in gpu,
              "snapshot: gpu.powerW + gpu.throttleReasons keys")
        if gpu.get("throttleReasons") is not None:
            check(all(r in mod.THROTTLE_VOCAB for r in gpu["throttleReasons"]),
                  "snapshot: throttleReasons only pinned names")
    # legacy keys untouched
    check({"usage", "temperature", "clockSpeed", "cores"} <= set(cpu),
          "snapshot: legacy cpu keys intact")
    check({"usedGB", "totalGB"} <= set(mem),
          "snapshot: legacy memory keys intact")

# ---- N7 state machine (r20: the reviewer caught a real-driver bug) ---------
# Real nvidia-smi prints the invalid-field message to STDOUT with rc=2 and
# leaves stderr EMPTY (verified live on the LINUX host, 620.85.02) — a
# stderr-only diagnostic can never settle power_only on a real driver.
# _smi's diagnostic is stdout+stderr since r20. The WINDOWS nvidia-smi
# wording/rc is not yet captured from the real PC (pending power-on) — the
# fakes below mirror the Linux captures; _is_invalid_field is a substring
# check, so minor wording drift still matches.
#
# Windows fakes drive subprocess.Popen (the Windows _smi: kill() +
# communicate(timeout=1) timeout path — reviewer r22 pointer c) and stub
# _resolve_nvidia_smi (pointer b). Restored in finally.


class _FakeProc:
    def __init__(self, rc, stdout, stderr=""):
        self.returncode = rc
        self._stdout = stdout
        self._stderr = stderr

    def communicate(self, timeout=None):
        return self._stdout, self._stderr

    def kill(self):
        self.returncode = 1


class _TimeoutProc:
    """Hung driver: communicate() raises like a real NVML kernel hang."""
    returncode = None

    def communicate(self, timeout=None):
        raise _sp.TimeoutExpired(["nvidia-smi"], timeout or 2)

    def kill(self):
        pass


class _FakeSMI:
    """Scripted nvidia-smi: script entries consumed in call order;
    calls records the query-field strings seen. Entry shapes:
    (rc, stdout, stderr) tuples, or "timeout"."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, cmd, **kw):
        q = cmd[1].split("=", 1)[1] if len(cmd) > 1 else ""
        self.calls.append(q)
        entry = self.script.pop(0) if self.script else (0, "")
        if entry == "timeout":
            return _TimeoutProc()
        return _FakeProc(*entry)


def _fresh_sampler():
    s = mod.Sampler.__new__(mod.Sampler)
    s._clock = _time.monotonic       # r22: injectable clock (sweep tests)
    s._smi_style = None
    s._smi_backoff_until = None
    s._gpu_main_backoff_until = None  # r25-B2: main-query deadline
    s._power_only_set_at = None
    s._gpu_power_unsupported = False
    s._combined_fails = 0
    s._combined_retry_at = None
    return s


class _NoDx:
    """DxGpus on a PC without an AMD or Intel GPU."""

    def read(self):
        return [], {}, {}, {}


def _run_cycle(s, fake):
    real_popen = mod.subprocess.Popen
    real_resolve = mod._resolve_nvidia_smi
    # r23-B1: the timeout scenarios trip the wedge latch — save/restore so
    # one scenario never contaminates the next.
    real_wedge_until = mod._gpu_wedge_until
    real_wedge_logged = mod._gpu_wedge_logged
    mod.subprocess.Popen = fake
    mod._resolve_nvidia_smi = lambda: r"C:\fake\nvidia-smi.exe"
    try:
        # One entry per card; these scenarios script a single card.
        return (s._poll_gpu_extras() or [(None, None)])[0]
    finally:
        mod.subprocess.Popen = real_popen
        mod._resolve_nvidia_smi = real_resolve
        mod._gpu_wedge_until = real_wedge_until
        mod._gpu_wedge_logged = real_wedge_logged


# Real-capture shapes (stdout message, empty stderr):
INVALID_MODERN = (2, 'Field "clocks_event_reasons.active" is not a valid field to query.', "")
INVALID_LEGACY = (2, 'Field "clocks_throttle_reasons.active" is not a valid field to query.', "")
BUSY = (1, "", "NVML busy")
POWER_OK = (0, "127.03\n")

# 1. Invalid-field on STDOUT settles power_only — next cycle costs ONE spawn.
s = _fresh_sampler()
fake = _FakeSMI([INVALID_MODERN, INVALID_LEGACY, POWER_OK, POWER_OK])
_run_cycle(s, fake)
check(s._smi_style == "power_only",
      "N7: invalid-field on stdout settles power_only (real capture)")
calls_before = len(fake.calls)
pw2, _ = _run_cycle(s, fake)
check(len(fake.calls) == calls_before + 1,
      "N7: settled power_only costs 1 spawn/cycle")
check(pw2 == 127.0, "N7: power_only still reports powerW (rounded 1 dp)")

# 2. Transient first-probe error does NOT settle (Q1b) — style stays None.
s = _fresh_sampler()
fake = _FakeSMI([BUSY, BUSY, POWER_OK])
_run_cycle(s, fake)
check(s._smi_style is None,
      "N7: transient first-probe error does not settle power_only")

# 3. Reprobe stamps its start (Q2b): after a failed reprobe the next
#    cycle must NOT reprobe again (1 spawn, not 3).
s = _fresh_sampler()
s._smi_style = "power_only"
s._power_only_set_at = _time.monotonic() - 601
fake = _FakeSMI([BUSY, BUSY, POWER_OK, POWER_OK])
_run_cycle(s, fake)  # reprobe fires; transient errors; power ok; no settle
check(s._smi_style == "power_only"
      and s._power_only_set_at >= _time.monotonic() - 5,
      "N7: failed reprobe stamps _power_only_set_at (no per-cycle reprobe)")
calls_before = len(fake.calls)
_run_cycle(s, fake)  # reprobe NOT due -> power only
check(len(fake.calls) == calls_before + 1,
      "N7: cycle after failed reprobe costs 1 spawn (not 3)")

# 4. Degraded mode (Q2a): settled spelling failing 3x in a row drops to
#    power-only per cycle; the combined query retries after the window.
s = _fresh_sampler()
s._smi_style = "modern"
fake = _FakeSMI([BUSY, POWER_OK] * 4)
for _ in range(3):
    _run_cycle(s, fake)  # combined error + power ok -> fails 1, 2, 3
check(s._combined_fails == 3, "N7: 3 combined failures counted")
calls_before = len(fake.calls)
_run_cycle(s, fake)  # degraded: power only, no combined probe
check(len(fake.calls) == calls_before + 1
      and fake.calls[-1] == "power.draw",
      "N7: degraded mode = 1 power-only spawn/cycle")
s._combined_retry_at = _time.monotonic() - 1  # window elapsed
fake.script = [BUSY, POWER_OK]
_run_cycle(s, fake)  # retry: combined probed again
check("power.draw,clocks_event_reasons.active" in fake.calls,
      "N7: combined query retried after the degraded window")

# 5. All queries failing -> 30 s backoff; next cycle costs ZERO spawns (Q1a).
s = _fresh_sampler()
fake = _FakeSMI([BUSY, BUSY, BUSY])
_run_cycle(s, fake)
check(s._smi_backoff_until is not None,
      "N7: all-failing driver sets the 30 s backoff")
calls_before = len(fake.calls)
_run_cycle(s, fake)  # inside the backoff window: no spawns
check(len(fake.calls) == calls_before,
      "N7: backoff window costs 0 spawns")

# 6. Path D (r21): undetermined discovery failing with NON-invalid messages
#    + working power must degrade after 3 cycles — was: 3 spawns per cycle
#    forever (90 spawns in 60 s, reviewer-measured with a fake clock).
s = _fresh_sampler()
fake = _FakeSMI([BUSY, BUSY, POWER_OK] * 5)
for _ in range(3):
    _run_cycle(s, fake)  # discovery fails; count 1, 2, 3 -> retry window
check(s._combined_fails == 3 and s._smi_style is None,
      "N7-D: 3 undetermined failures counted, style stays None")
calls_before = len(fake.calls)
_run_cycle(s, fake)  # degraded: power only
check(len(fake.calls) == calls_before + 1
      and fake.calls[-1] == "power.draw",
      "N7-D: degraded discovery = 1 power-only spawn/cycle")
s._combined_retry_at = _time.monotonic() - 1  # window elapsed
fake.script = [BUSY, BUSY, POWER_OK]
_run_cycle(s, fake)  # retry: discovery runs again
check("power.draw,clocks_event_reasons.active" in fake.calls
      and "power.draw,clocks_throttle_reasons.active" in fake.calls,
      "N7-D: discovery retried after the degraded window")

# 7. Path A (r21): power "[N/A]" + power_only settled must not spawn
#    power.draw every cycle — was: 10 wasted spawns over 10 cycles.
NA = (0, "[N/A]\n")
s = _fresh_sampler()
fake = _FakeSMI([INVALID_MODERN, INVALID_LEGACY, NA, NA])
_run_cycle(s, fake)
check(s._smi_style == "power_only" and s._gpu_power_unsupported,
      "N7-A: [N/A] power settles power_only + unsupported flag")
calls_before = len(fake.calls)
pwA, _ = _run_cycle(s, fake)
check(len(fake.calls) == calls_before and pwA is None,
      "N7-A: unsupported power costs 0 spawns/cycle")

# 8. r22 (reviewer Q1): modern-invalid + legacy-BUSY must NOT settle
#    power_only on modern's evidence alone — a <530 driver with a busy
#    legacy query at boot used to lose 10 min of throttle data.
s = _fresh_sampler()
fake = _FakeSMI([INVALID_MODERN, BUSY, POWER_OK, INVALID_MODERN, BUSY, POWER_OK])
pw1, _ = _run_cycle(s, fake)
check(s._smi_style is None and s._combined_fails == 1 and pw1 == 127.0,
      "N7-E: modern-invalid + legacy-busy counted, NOT settled, power flows")
_run_cycle(s, fake)
check(s._smi_style is None and s._combined_fails == 2,
      "N7-E: second mixed-evidence cycle counted, still not settled")

# 9. r22-c: CRLF captures must still settle (OEM codepage / \r\n line
#    endings; splitlines+strip handle both).
s = _fresh_sampler()
fake = _FakeSMI([
    (2, 'Field "clocks_event_reasons.active" is not a valid field to query.\r\n', ""),
    (2, 'Field "clocks_throttle_reasons.active" is not a valid field to query.\r\n', ""),
    (0, "127.03\r\n"),
])
_run_cycle(s, fake)
check(s._smi_style == "power_only",
      "N7-CRLF: \\r\\n invalid-field captures still settle power_only")

print()
# ---- 10. r23-B1: wedge latch — a killed nvidia-smi that STILL won't
# exit (kernel-stuck driver). The sampler must return bounded, the latch
# must stop spawning for the cooldown, and the log-once flag must fire.
import time as _t2


class _WedgeProc:
    """communicate() times out EVERY time — even after kill()."""
    returncode = None

    def communicate(self, timeout=None):
        raise _sp.TimeoutExpired(["nvidia-smi"], timeout or 2)

    def kill(self):
        pass


s_w = mod.Sampler.__new__(mod.Sampler)
s_w._clock = _t2.monotonic
s_w._smi_style = None
s_w._smi_backoff_until = None
s_w._gpu_main_backoff_until = None  # r25-B2
s_w._power_only_set_at = None
s_w._gpu_power_unsupported = False
s_w._combined_fails = 0
s_w._combined_retry_at = None
s_w._gpu = None
s_w._dx = _NoDx()
s_w._last_gpu_poll = 0.0

real_popen_w = mod.subprocess.Popen
real_resolve_w = mod._resolve_nvidia_smi
real_wedge_until_w = mod._gpu_wedge_until
real_wedge_logged_w = mod._gpu_wedge_logged
real_main_timeout_w = mod._GPU_MAIN_TIMEOUT
mod._gpu_wedge_until = 0.0
mod._gpu_wedge_logged = False
mod._GPU_MAIN_TIMEOUT = 0.3  # keep the test fast
mod.subprocess.Popen = lambda cmd, **kw: _WedgeProc()
mod._resolve_nvidia_smi = lambda: r"C:\fake\nvidia-smi.exe"
try:
    t0 = _t2.monotonic()
    s_w._poll_gpu(t0)
    elapsed = _t2.monotonic() - t0
    check(elapsed < 3.0,
          f"r23-B1 wedge: _poll_gpu returns bounded on a kernel-stuck "
          f"driver ({elapsed:.2f}s)")
    check(mod._gpu_wedge_until > _t2.monotonic(),
          "r23-B1 wedge: latch set (10 min cooldown)")
    check(mod._gpu_wedge_logged, "r23-B1 wedge: log-once flag set")
    spawns_w = [0]

    def _count_popen(cmd, **kw):
        spawns_w[0] += 1
        return _WedgeProc()

    mod.subprocess.Popen = _count_popen
    s_w._gpu_main_backoff_until = None  # isolate the latch from the backoff gate
    s_w._last_gpu_poll = 0.0       # force the 2 s gate open
    s_w._poll_gpu(_t2.monotonic())
    check(spawns_w[0] == 0,
          "r23-B1 wedge: latched calls spawn nothing — next tick still runs")
    check(s_w._gpu is None, "r23-B1 wedge: gpu object dropped on wedge")
    # the backoff gate ALONE must block spawns (latch cleared): a hung
    # driver must not cost a 6 s spawn every cycle even before the latch.
    mod._gpu_wedge_until = 0.0
    spawns_g = [0]

    def _count_popen_g(cmd, **kw):
        spawns_g[0] += 1
        return _WedgeProc()

    mod.subprocess.Popen = _count_popen_g
    s_w._gpu_main_backoff_until = _t2.monotonic() + 30  # backoff active, latch off
    s_w._last_gpu_poll = 0.0
    s_w._poll_gpu(_t2.monotonic())
    check(spawns_g[0] == 0,
          "r23-B1 backoff gate: main query skips during backoff (latch off)")
finally:
    mod.subprocess.Popen = real_popen_w
    mod._resolve_nvidia_smi = real_resolve_w
    mod._gpu_wedge_until = real_wedge_until_w
    mod._gpu_wedge_logged = real_wedge_logged_w
    mod._GPU_MAIN_TIMEOUT = real_main_timeout_w

# ---- 11. r23-B1 static: EVERY nvidia-smi spawn goes through _gpu_spawn
# (no call site may use subprocess.run — its timeout path wedges).
import ast as _ast

with open(AGENT_PY, encoding="utf-8") as f:
    _tree = _ast.parse(f.read())
for _node in _ast.walk(_tree):
    if not isinstance(_node, _ast.FunctionDef):
        continue
    _mentions_smi = any(
        isinstance(c, _ast.Constant) and isinstance(c.value, str)
        and "nvidia-smi" in c.value for c in _ast.walk(_node))
    _has_run = any(
        isinstance(c, _ast.Call) and isinstance(c.func, _ast.Attribute)
        and c.func.attr == "run" and isinstance(c.func.value, _ast.Name)
        and c.func.value.id == "subprocess" for c in _ast.walk(_node))
    check(not (_mentions_smi and _has_run),
          f"static: {_node.name} does not spawn nvidia-smi via subprocess.run")

# ---- 12. r23-Q4: perCore clamp — Windows idle counters can step back.
# Baseline busy 15 / total 95; next sample busy 6 / total 106 -> dt +11
# but busy delta -9: -81.8% without the clamp, 0.0 with it. Patch the
# module-level seam _collect uses (patching psutil.cpu_times would break
# cpu_percent's internal _fields assert).
real_pcf = mod._cpu_times_per_core
mod._cpu_times_per_core = lambda: [(15.0, 95.0)]
s_clamp = mod.Sampler({})  # baseline from the first patch
mod._cpu_times_per_core = lambda: [(6.0, 106.0)]
try:
    snap_clamp = s_clamp._collect()
except Exception as e:
    snap_clamp = None
    check(False, f"perCore-clamp: _collect raised {e!r}")
finally:
    mod._cpu_times_per_core = real_pcf
if snap_clamp is not None:
    pc_vals = snap_clamp.get("cpu", {}).get("perCore")
    check(pc_vals == [0.0],
          f"perCore-clamp: backwards counter clamps to 0.0, never "
          f"negative (got {pc_vals})")

# ---- 13. r23-Q3: resolver "not found" rechecks after the window ----
# A FOUND path caches for the process lifetime; a negative result is
# rechecked every _NVIDIA_SMI_NEG_RECHECK seconds (isfile only, no
# spawn) so a driver installed mid-session is picked up.
saved_path13 = mod._NVIDIA_SMI_PATH
saved_resolved13 = mod._NVIDIA_SMI_RESOLVED
saved_neg13 = mod._NVIDIA_SMI_NEG_AT
probes13 = [0]
real_isfile13 = os.path.isfile
mod.os.path.isfile = lambda p: (probes13.__setitem__(0, probes13[0] + 1),
                                False)[1]
mod._NVIDIA_SMI_PATH = None
mod._NVIDIA_SMI_RESOLVED = True
mod._NVIDIA_SMI_NEG_AT = _time.monotonic()  # fresh negative cache
try:
    r1 = mod._resolve_nvidia_smi()
    check(r1 is None and probes13[0] == 0,
          "resolver-Q3: fresh negative cache -> no probes")
    mod._NVIDIA_SMI_NEG_AT = _time.monotonic() - 601  # age past window
    r2 = mod._resolve_nvidia_smi()
    check(r2 is None and probes13[0] >= 2,
          "resolver-Q3: stale negative cache -> rechecks (isfile only)")
finally:
    mod.os.path.isfile = real_isfile13
    mod._NVIDIA_SMI_PATH = saved_path13
    mod._NVIDIA_SMI_RESOLVED = saved_resolved13
    mod._NVIDIA_SMI_NEG_AT = saved_neg13

# ---- 14. r25-B2 static: _poll_gpu must be driven by the sampler clock.
# Production used to call _poll_gpu(time.time()) — wall clock — while
# extras compare against self._clock() (monotonic): one main-query
# timeout wrote a wall-clock deadline that blocked extras ~56 years
# (powerW/throttleReasons null until restart).
import ast as _ast14

with open(AGENT_PY, encoding="utf-8") as f:
    _tree14 = _ast14.parse(f.read())
_poll_sites14 = [
    n for n in _ast14.walk(_tree14)
    if isinstance(n, _ast14.Call) and isinstance(n.func, _ast14.Attribute)
    and n.func.attr == "_poll_gpu"
]
check(len(_poll_sites14) >= 1, "r25-B2: found the _poll_gpu call site")
for _site14 in _poll_sites14:
    _a14 = _site14.args
    _ok14 = (len(_a14) == 1 and isinstance(_a14[0], _ast14.Call)
             and isinstance(_a14[0].func, _ast14.Attribute)
             and _a14[0].func.attr == "_clock")
    check(_ok14, "r25-B2: _poll_gpu driven by self._clock(), never time.time()")

# ---- 15. r25-B2 scenario: ONE main-query timeout must not kill extras
# forever. Pre-fix: the main timeout wrote a wall-clock deadline into
# _smi_backoff_until while extras read it as monotonic — blocked ~56
# years. r25: one clock domain + a split deadline field.
_t15 = [1000.0]
s15 = mod.Sampler({}, clock=lambda: _t15[0])
s15._dx = _NoDx()
state15 = {"main": 0, "extras": 0}
check(hasattr(s15, "_gpu_main_backoff_until"),
      "r25-B2: Sampler init defines the main backoff field")


def _fake_spawn15(fields, timeout, clock=None):
    if fields == mod._GPU_QUERY_FIELDS:
        state15["main"] += 1
        if state15["main"] == 1:
            return "timeout", None, None       # cycle 1: main hangs
        return "ok", "RTX 5070 Ti, 45.0, 30.0, 1024, 8192\n", None
    state15["extras"] += 1
    return "ok", "127.0, 0x1\n", None          # combined: powerW + throttle
    # (extras rounds power to 1 decimal — round(float, 1))


real_spawn15 = mod._gpu_spawn
mod._gpu_spawn = _fake_spawn15
try:
    s15._poll_gpu(_t15[0])          # cycle 1: main timeout
    check(s15._gpu is None, "r25-B2: main timeout nulls the gpu object")
    check(s15._gpu_main_backoff_until is not None,
          "r25-B2: main backoff set on timeout")
    s15._poll_gpu(_t15[0] + 2.0)    # cycle 2: gated (2 s < 30 s)
    check(state15["main"] == 1,
          "r25-B2: gated cycles spawn nothing")
    _t15[0] += 31.0                 # past the 30 s backoff
    s15._poll_gpu(_t15[0])          # cycle 3: main ok + extras ok
    check(s15._gpu is not None, "r25-B2: gpu object rebuilt after backoff")
    check(state15["extras"] >= 1,
          "r25-B2: extras spawns again after a main timeout (the ~56-year block)")
    check(s15._gpu is not None and s15._gpu.get("powerW") == 127.0,
          "r25-B2: powerW recorded after recovery")
finally:
    mod._gpu_spawn = real_spawn15

# ---- 16. r25-Q2: the history recorder's OWN fallback query carries
# power.draw — idle-mode rows get gpuPowerW (no extra spawns). Tolerant
# parse: [N/A]/garbage -> None. A driver rejecting the 6th field falls
# back to 5 fields and remembers that.
class _Rec16:
    """Duck-typed HistoryRecorder for the unbound _gpu_snapshot call."""
    _nvidia_snapshot = mod.HistoryRecorder._nvidia_snapshot


sampler16 = mod.Sampler.__new__(mod.Sampler)
sampler16._clock = _time.monotonic
sampler16._gpus = []
sampler16._dx = _NoDx()
sampler16._last_gpu_poll = 0.0

rec16 = _Rec16()
rec16.sampler = sampler16
rec16._gpu_absent = False
rec16._gpu_absent_at = 0.0
rec16._gpu_history_fields = None

spawns16 = []
real_spawn16 = mod._gpu_spawn


def _fake_spawn16(fields, timeout, clock=None):
    spawns16.append(fields)
    if len(spawns16) == 1:
        return "ok", "RTX 5070 Ti, 45.0, 30.0, 1024, 8192, 127.03\n", None
    if len(spawns16) == 2:
        return "ok", "RTX 5070 Ti, 45.0, 30.0, 1024, 8192, [N/A]\n", None
    if len(spawns16) == 3:
        return ("error", None,
                'Field "power.draw" is not a valid field to query.\n')
    return "ok", "RTX 5070 Ti, 45.0, 30.0, 1024, 8192\n", None


mod._gpu_spawn = _fake_spawn16
try:
    gpus16 = mod.HistoryRecorder._gpu_snapshot(rec16)
    check(len(gpus16) == 1 and gpus16[0].get("powerW") == 127.03,
          "r25-Q2: fallback query carries powerW")
    check(spawns16[0] == mod._GPU_HISTORY_FIELDS,
          "r25-Q2: fallback queries the 6-field set (5 + power.draw)")
    gpus16 = mod.HistoryRecorder._gpu_snapshot(rec16)
    check(gpus16[0]["powerW"] is None,
          "r25-Q2: [N/A] power parses to None (never 0, never raises)")
    mod.HistoryRecorder._gpu_snapshot(rec16)   # invalid-field -> remembered
    check(rec16._gpu_history_fields == mod._GPU_QUERY_FIELDS,
          "r25-Q2: driver rejecting power.draw -> remembered 5-field fallback")
    gpus16 = mod.HistoryRecorder._gpu_snapshot(rec16)
    check(spawns16[3] == mod._GPU_QUERY_FIELDS,
          "r25-Q2: after fallback, spawns use the remembered 5-field set")
    check(len(gpus16) == 1 and gpus16[0].get("powerW") is None,
          "r25-Q2: 5-field fallback row: powerW null, other fields intact")
finally:
    mod._gpu_spawn = real_spawn16

# ---- 17. r25: per-episode wedge log — after the latch expires and a
# spawn succeeds, the log-once flag resets and "recovered" is logged.
class _OkProc17:
    returncode = 0

    def communicate(self, timeout=None):
        return "RTX 5070 Ti, 45.0, 30.0, 1024, 8192\n", ""

    def kill(self):
        pass


logs17 = []
real_log17 = mod.log
real_popen17 = mod.subprocess.Popen
mod.log = lambda m: logs17.append(m)
mod.subprocess.Popen = lambda cmd, **kw: _OkProc17()
# WIN: _gpu_spawn resolves nvidia-smi BEFORE the wedge latch — the
# Windows resolver finds nothing on a POSIX test host, so stub it
# (Linux has no resolver; its latch check comes first).
real_res17 = getattr(mod, "_resolve_nvidia_smi", None)
if real_res17 is not None:
    mod._resolve_nvidia_smi = lambda: "nvidia-smi"
try:
    mod._gpu_wedge_until = _t2.monotonic() + 600   # simulate a live latch
    mod._gpu_wedge_logged = True                   # already logged this episode
    st17, _, _ = mod._gpu_spawn(mod._GPU_QUERY_FIELDS, 0.3)
    check(st17 == "timeout", "r25 wedge-recovery: latched call suppressed")
    mod._gpu_wedge_until = _t2.monotonic() - 1     # expired
    st17, _, _ = mod._gpu_spawn(mod._GPU_QUERY_FIELDS, 0.3)
    check(st17 == "ok", "r25 wedge-recovery: spawn ok after latch expiry")
    check(mod._gpu_wedge_logged is False,
          "r25 wedge-recovery: log-once flag reset after recovery")
    check(any("recovered" in m for m in logs17),
          "r25 wedge-recovery: 'recovered' logged once per episode")
finally:
    mod.subprocess.Popen = real_popen17
    mod.log = real_log17
    if real_res17 is not None:
        mod._resolve_nvidia_smi = real_res17
    mod._gpu_wedge_logged = False
    mod._gpu_wedge_until = 0.0

# ---- 18. r25-Q4: the recorder's absent latch RE-ARMS every 600 s (a
# driver installed mid-session must reach history too — matches the
# sampler resolver's recheck window; a permanent latch kept history
# null forever while the sampler recovered within minutes).
rec18 = _Rec16()
rec18.sampler = sampler16
rec18._gpu_absent = True
rec18._gpu_absent_at = _time.monotonic()   # fresh latch
rec18._gpu_history_fields = None
spawns18 = []
real_spawn18 = mod._gpu_spawn


def _fake_spawn18(fields, timeout, clock=None):
    spawns18.append(fields)
    return "ok", "RTX 5070 Ti, 45.0, 30.0, 1024, 8192, 12.3\n", None


mod._gpu_spawn = _fake_spawn18
try:
    mod.HistoryRecorder._gpu_snapshot(rec18)
    check(spawns18 == [], "r25-Q4: fresh absent latch suppresses spawns")
    rec18._gpu_absent_at = _time.monotonic() - 601  # stale latch
    mod.HistoryRecorder._gpu_snapshot(rec18)
    check(len(spawns18) == 1, "r25-Q4: absent latch re-arms after 600 s")
    check(rec18._gpu_absent is False, "r25-Q4: latch cleared on re-arm")
finally:
    mod._gpu_spawn = real_spawn18

# ---- 19. system VRAM: nvidia-smi memory.used/memory.total (MiB) reach
# /snapshot as gpu.memoryUsedGB/memoryTotalGB (GiB floats, 2 dp); with no
# nvidia-smi the gpu object is null, nothing spawns, and the payload still
# serializes. Values below are a synthetic 16 GB card (no real-machine data).
import json as _json

check(mod._GPU_QUERY_FIELDS.split(",")[3:5] == ["memory.used", "memory.total"],
      "vram: main query carries memory.used,memory.total at cols 4-5")


def _fake_spawn19(fields, timeout, clock=None):
    if fields == mod._GPU_QUERY_FIELDS:
        return "ok", "NVIDIA GeForce RTX 5070 Ti, 48, 14, 15053, 16303\n", None
    return "ok", "285.3, 0x0\n", None


real_spawn19 = mod._gpu_spawn
mod._gpu_spawn = _fake_spawn19
try:
    snap19 = mod.Sampler({})._collect()
finally:
    mod._gpu_spawn = real_spawn19
g19 = snap19.get("gpu") or {}
check(g19.get("memoryUsedGB") == 14.7 and g19.get("memoryTotalGB") == 15.92,
      f"vram: MiB -> GB in /snapshot (got {g19.get('memoryUsedGB')}/"
      f"{g19.get('memoryTotalGB')})")
check(all(type(g19.get(k)) is float for k in ("memoryUsedGB", "memoryTotalGB")),
      "vram: memoryUsedGB/memoryTotalGB are floats (iOS decodes Double)")
check(_json.loads(_json.dumps(snap19))["gpu"]["memoryTotalGB"] == 15.92,
      "vram: survives JSON serialization")

real_res19, real_popen19 = mod._resolve_nvidia_smi, mod.subprocess.Popen
popens19 = []
mod._resolve_nvidia_smi = lambda: None          # no NVIDIA GPU / driver
mod.subprocess.Popen = lambda *a, **k: popens19.append(a) or real_popen19(*a, **k)
try:
    s19n = mod.Sampler({})
    s19n._dx = _NoDx()
    snap19n = s19n._collect()
finally:
    mod._resolve_nvidia_smi, mod.subprocess.Popen = real_res19, real_popen19
check("gpu" in snap19n and snap19n["gpu"] is None,
      "vram: no nvidia-smi -> gpu key present and null")
check(snap19n.get("gpus") == [], "vram: no nvidia-smi -> gpus is an empty list")
check(not any("nvidia-smi" in str(a) for a in popens19),
      "vram: no nvidia-smi -> zero nvidia-smi spawns")
check(_json.loads(_json.dumps(snap19n))["gpu"] is None,
      "vram: null-gpu snapshot serializes cleanly")


if FAILS:
    print(f"FAILURES: {len(FAILS)}")
    for f in FAILS:
        print(" -", f)
    sys.exit(1)
print("ALL PASS")
