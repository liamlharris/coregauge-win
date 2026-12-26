"""AMD, Intel and multi-GPU readings (DxGpus and the nvidia-smi rows).

The first part runs anywhere, with stand-ins for the performance counters and
the driver calls. The second runs only on Windows and talks to the real ones;
it needs no particular GPU, so it also passes on a PC (or CI runner) without.
"""
import ctypes
import glob
import os
import re
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent

agent.LOG_PATH = os.path.join(tempfile.mkdtemp(prefix="pulse_gpus_"), "test.log")

FAILS = []
GIB = 1024 ** 3


def check(name, cond, detail=""):
    print(("  ok: " if cond else "  FAIL: ") + name + ("" if cond else f" ({detail})"))
    if not cond:
        FAILS.append(name)


def luid(n):
    return f"luid_0x00000000_0x{n:08X}_phys_0"


class FakePdh:
    """win32pdh with scripted counter values."""
    PDH_FMT_DOUBLE = 1

    def __init__(self, engines=None, vram=None, mem=None, shared=None, local=None):
        self.values = {"Engine": engines or {}, "Adapter": vram or {},
                       "Process": mem or {}, "Shared": shared or {}, "Local": local}
        self.broken = set()
        self.opened = 0

    def OpenQuery(self):
        self.opened += 1
        return "query"

    def AddCounter(self, query, path):
        raise AssertionError("needs the names in Windows' own language")

    def AddEnglishCounter(self, query, path):
        if "Local" in path and self.values["Local"] is None:
            raise RuntimeError("no such counter")
        return path

    def CollectQueryData(self, query):
        pass

    def CloseQuery(self, query):
        pass

    def GetFormattedCounterArray(self, path, fmt):
        kind = path.split()[1].split("(")[0]
        if kind in self.broken:
            raise RuntimeError("instance went away")
        kind = next((k for k in ("Shared", "Local") if k in path), kind)
        return self.values[kind]


class FakeD3dkmt:
    def __init__(self, *gpus):
        self.gpus, self.closed, self.scans = gpus, [], 0
        self.temps = {g["handle"]: g.get("temp") for g in gpus}

    def adapters(self):
        self.scans += 1
        return [{k: v for k, v in g.items() if k != "temp"} for g in self.gpus]

    def temperature(self, handle):
        return self.temps[handle]

    def close(self, handle):
        self.closed.append(handle)


def gpu(n, name, vram_gib, address, temp=None, flags=agent._AdapterType.RENDER):
    maker = name.split("(")[0].split()[0] if name else "AMD"
    return {"handle": n, "luid": (0, n), "maker": maker, "name": name, "vram": int(vram_gib * GIB),
            "address": address, "flags": flags, "temp": temp}


def reader(d3dkmt, pdh, smi=None):
    """(DxGpus, its clock, read function) with the stand-ins in place."""
    t = [100.0]
    dx = agent.DxGpus(lambda: t[0], d3dkmt)

    def read(step=2.0):
        t[0] += step
        with mock.patch.object(agent, "win32pdh", pdh), \
             mock.patch.object(agent, "_resolve_nvidia_smi", lambda: smi):
            return dx.read()
    return dx, t, read


print("1. usage, memory, temperature and order")
RX = gpu(1, "AMD Radeon RX 7900 XTX", 24, (3, 0, 0), 57.0)
ARC = gpu(2, "Intel(R) Arc(TM) B580 Graphics", 12, (5, 0, 0), 48.5)
APU = gpu(3, "AMD Radeon(TM) Graphics", 0.5, (16, 0, 0))
pdh = FakePdh(
    engines={
        f"pid_10_{luid(1)}_eng_0_engtype_3D": 40.0,
        f"pid_11_{luid(1)}_eng_0_engtype_3D": 30.0,   # same engine: adds up
        f"pid_11_{luid(1)}_eng_1_engtype_Copy": 55.0,
        f"pid_11_{luid(2)}_eng_4_engtype_Compute_0": 99.9,
        f"pid_12_{luid(2)}_eng_4_engtype_Compute_0": 0.4,
    },
    vram={luid(1): 6 * GIB, luid(2): 3 * GIB, luid(3): 0.25 * GIB},
    mem={f"pid_11_{luid(1)}": 512 * 1048576.0, f"pid_11_{luid(2)}": 256 * 1048576.0,
         f"pid_12_{luid(3)}": 32 * 1048576.0},
    shared={f"pid_11_{luid(1)}": 100 * 1048576.0, f"pid_12_{luid(3)}": 300 * 1048576.0})
dx, t, read = reader(FakeD3dkmt(APU, ARC, RX), pdh)
check("the first read only sets the baseline", read()[0] == [])
gpus, mem, util, vram = read()
check("cards by PCI address, integrated GPU last",
      [g["name"] for g in gpus] == ["AMD Radeon RX 7900 XTX", "Intel Arc B580 Graphics",
                                    "AMD Radeon Graphics"], gpus)
check("usage is the busiest engine over all programs", gpus[0]["usage"] == 70.0, gpus[0])
check("usage never passes 100", gpus[1]["usage"] == 100.0, gpus[1])
check("a GPU nothing uses is at 0 %", gpus[2]["usage"] == 0.0, gpus[2])
check("memory of a card", (gpus[0]["memoryUsedGB"], gpus[0]["memoryTotalGB"]) == (6.0, 24.0))
check("an integrated GPU reports no memory of its own",
      (gpus[2]["memoryUsedGB"], gpus[2]["memoryTotalGB"]) == (0.0, 0.0))
check("temperature, or null without a sensor",
      [g["temperature"] for g in gpus] == [57.0, 48.5, None])
check("per program: memory over all GPUs, busiest engine type",
      mem == {11: 868.0, 12: 332.0} and util == {10: 40.0, 11: 99.9, 12: 0.4}, (mem, util))
check("a program's VRAM leaves out borrowed RAM and the integrated GPU's share",
      vram == {11: 768.0}, vram)
MIB = 1048576.0
dx, t, read = reader(FakeD3dkmt(APU, RX), FakePdh(
    # Read from an RTX 5070 Ti with a game open: the overlay's dedicated memory
    # was over 3 GB, of which it had only 76 MB on the card.
    mem={f"pid_20_{luid(1)}": 11364 * MIB, f"pid_21_{luid(1)}": 3232 * MIB,
         f"pid_22_{luid(3)}": 32 * MIB, f"pid_23_{luid(1)}": 64 * MIB},
    shared={f"pid_21_{luid(1)}": 1 * MIB},
    local={f"pid_20_{luid(1)}": 11364 * MIB, f"pid_21_{luid(1)}": 76 * MIB,
           f"pid_22_{luid(3)}": 300 * MIB}))
read()
_gpus, mem, _util, vram = read()
check("a program's VRAM is what it really has on the card, however much Windows calls dedicated",
      vram == {20: 11364.0, 21: 76.0, 23: 64.0}, vram)
check("and all of its GPU memory stays what Task Manager shows", mem[21] == 3233.0, mem)
KEYS = {"usage", "temperature", "memoryUsedGB", "memoryTotalGB", "name", "powerW",
        "throttleReasons"}
check("the shape clients expect", all(set(g) == KEYS for g in gpus))
check("name, usage and memory are never null", all(
    isinstance(g["name"], str) and all(isinstance(g[k], float) for k in (
        "usage", "memoryUsedGB", "memoryTotalGB")) for g in gpus))

print("2. NVIDIA cards come from nvidia-smi when it is there")
RTX = gpu(4, "NVIDIA GeForce RTX 4070", 12, (1, 0, 0), 60.0)
for smi, names in ((r"C:\Windows\System32\nvidia-smi.exe", ["AMD Radeon RX 7900 XTX"]),
                   (None, ["NVIDIA GeForce RTX 4070", "AMD Radeon RX 7900 XTX"])):
    dx, t, read = reader(FakeD3dkmt(RX, RTX), FakePdh(vram={luid(1): 0, luid(4): 0}), smi)
    read()
    check(f"nvidia-smi {'found' if smi else 'missing'}",
          [g["name"] for g in read()[0]] == names)

print("3. hybrid laptop: Windows says which GPU is which")
kinds = agent._AdapterType
IGPU = gpu(5, "Intel(R) UHD Graphics", 2, (0, 2, 0), flags=kinds.RENDER | kinds.INTEGRATED)
DGPU = gpu(6, "AMD Radeon RX 7600S", 0.9, (3, 0, 0), flags=kinds.RENDER | kinds.DISCRETE)
dx, t, read = reader(FakeD3dkmt(IGPU, DGPU), FakePdh(vram={luid(5): 0, luid(6): 0}))
read()
check("the separate card is the main one",
      [g["name"] for g in read()[0]] == ["AMD Radeon RX 7600S", "Intel UHD Graphics"])

dx, t, read = reader(FakeD3dkmt(gpu(7, "", 8, (3, 0, 0))), FakePdh(vram={luid(7): 0}))
read()
check("a card without a name goes by its maker", read()[0][0]["name"] == "AMD GPU")

print("4. counters and cards that come and go")
kmt = FakeD3dkmt(RX)
pdh = FakePdh(engines={f"pid_1_{luid(1)}_eng_0_engtype_3D": 33.0}, vram={luid(1): GIB})
dx, t, read = reader(kmt, pdh)
read(), read()
pdh.broken = {"Engine"}
check("a failed read keeps the last usage for a moment", read()[0][0]["usage"] == 33.0)
check("but not for long", [read(6.0)[0], read(6.0)[0]][1] == [])
pdh.broken = set()
check("and it comes back", read()[0][0]["usage"] == 33.0)
check("sampler and recorder share a read", read(0.0) is dx._result and kmt.scans == 1)
read(61.0)
check("the list is refreshed, and the old handles closed",
      kmt.scans == 2 and kmt.closed == [1])
pdh.values["Engine"], pdh.values["Adapter"] = {}, {luid(9): GIB}  # driver update
check("a GPU without counters is left out", read()[0] == [])
kmt.gpus = [gpu(9, "AMD Radeon RX 7900 XTX", 24, (3, 0, 0))]
kmt.temps[9] = None
check("and found again soon under its new id",
      [len(read(5.0)[0]) for _ in range(3)][-1] == 1, kmt.scans)

print("5. nothing to read")
dx, t, read = reader(FakeD3dkmt(RX), None)
check("no pywin32: no GPU, no error", read() == ([], {}, {}, {}) == read())
broken = FakeD3dkmt(RX)
broken.adapters = mock.Mock(side_effect=OSError("driver"))
dx, t, read = reader(broken, FakePdh(mem={f"pid_7_{luid(1)}": 1048576.0}))
read()
check("a driver error leaves the program list alone",
      read() == ([], {7: 1.0}, {}, {7: 1.0}))

print("6. several NVIDIA cards, and the snapshot")
SMI = "NVIDIA RTX A6000, 61, 12, 1024, 49140\nNVIDIA GeForce RTX 3060, 71, 98, 2048, 12288\n"


def fake_spawn(fields, timeout, clock=None):
    if fields == agent._GPU_QUERY_FIELDS:
        return "ok", SMI, None
    if fields == agent._GPU_HISTORY_FIELDS:
        return "ok", "".join(f"{row}, 100.0\n" for row in SMI.splitlines()), None
    return "ok", "80.5, 0x0\n[N/A], 0x4\n", None


sampler = agent.Sampler({})
sampler._dx = mock.Mock(read=lambda: ([{
    "usage": 5.0, "temperature": None, "memoryUsedGB": 0.0, "memoryTotalGB": 0.0,
    "name": "Intel UHD Graphics 770", "powerW": None, "throttleReasons": None}], {}, {}, {}))
with mock.patch.object(agent, "_gpu_spawn", fake_spawn):
    sampler._poll_gpu(time.monotonic() + 10.0)
    check("every card, NVIDIA first", [g["name"] for g in sampler._gpus] == [
        "NVIDIA RTX A6000", "NVIDIA GeForce RTX 3060", "Intel UHD Graphics 770"])
    check("power and throttling belong to their own card",
          [(g["powerW"], g["throttleReasons"]) for g in sampler._gpus]
          == [(80.5, []), (None, ["sw_power_cap"]), (None, None)], sampler._gpus)
    check("gpu is the first of gpus", sampler._gpu is sampler._gpus[0])

    clock = [1_700_000_000.0, 1000.0]
    sampler._gpus, sampler._last_gpu_poll = [], 0.0   # idle: the recorder asks itself
    rec = agent.HistoryRecorder(sampler, {"historyEnabled": True}, "test",
                                directory=tempfile.mkdtemp(prefix="pulse_gpus_"),
                                wall=lambda: clock[0], mono=lambda: clock[1])
    rec._collect_light()
    clock[0] += 15.0
    clock[1] += 15.0
    sample = rec._collect_light()
check("history: highest usage and temperature of all cards",
      (sample["gpuUsage"], sample["gpuTemp"]) == (98.0, 71.0), sample)
check("history: memory and power of the main card",
      (sample["gpuMemUsedGB"], sample["gpuPowerW"]) == (1.0, 100.0), sample)
check("one unreadable row leaves the others alone",
      [g and g["name"] for g in agent._parse_nvidia_rows(
          "GeForce GT 710, 40, [N/A], 100, 2048\n" + SMI)]
      == [None, "NVIDIA RTX A6000", "NVIDIA GeForce RTX 3060"])

if os.name == "nt":
    print("7. the real Windows calls")
    kit = os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Windows Kits", "10",
                       "Include", "*", "shared", "d3dkmthk.h")
    headers = sorted(glob.glob(kit))
    if headers:
        text = open(headers[-1], encoding="utf-8", errors="replace").read()
        for kind, name in ((agent._SegmentSizeInfo, "GETSEGMENTSIZE"),
                           (agent._AdapterAddress, "ADAPTERADDRESS"),
                           (agent._AdapterRegistryInfo, "ADAPTERREGISTRYINFO"),
                           (agent._AdapterType, "ADAPTERTYPE"),
                           (agent._DeviceIds, "PHYSICALADAPTERDEVICEIDS"),
                           (agent._AdapterPerfData, "ADAPTERPERFDATA")):
            found = re.search(rf"KMTQAITYPE_{name}\s*=\s*(\d+)", text)
            check(f"KMTQAITYPE_{name} is {kind.TYPE} in the Windows SDK",
                  found and int(found.group(1)) == kind.TYPE, found and found.group(1))
    else:
        print("  skipped: no Windows SDK")
    check("struct sizes", [ctypes.sizeof(s) for s in (
        agent._AdapterInfo, agent._EnumAdapters2, agent._QueryAdapterInfo,
        agent._AdapterPerfData)] == [20, 16, 24, 64])

    kmt = agent._D3dkmt()
    arg = agent._EnumAdapters2()
    check("the adapter list can be read",
          kmt._dll.D3DKMTEnumAdapters2(ctypes.byref(arg)) == 0 and arg.NumAdapters >= 1,
          arg.NumAdapters)
    infos = (agent._AdapterInfo * arg.NumAdapters)()
    arg.pAdapters = infos
    kmt._dll.D3DKMTEnumAdapters2(ctypes.byref(arg))
    for info in infos[:arg.NumAdapters]:
        print(f"    adapter LUID {info.LuidHigh:#x}:{info.LuidLow:#x}")
        for kind in (agent._AdapterType, agent._AdapterRegistryInfo, agent._SegmentSizeInfo,
                     agent._AdapterAddress, agent._DeviceIds, agent._AdapterPerfData):
            data = kind()
            ask = agent._QueryAdapterInfo(
                info.hAdapter, kind.TYPE,
                ctypes.cast(ctypes.pointer(data), ctypes.c_void_p), ctypes.sizeof(data))
            status = kmt._dll.D3DKMTQueryAdapterInfo(ctypes.byref(ask)) & 0xFFFFFFFF
            fields = {f: getattr(data, f) for f, *_ in kind._fields_}
            if kind is agent._AdapterRegistryInfo:
                fields = {f: bytes(v).decode("utf-16-le", "replace").split("\0")[0]
                          for f, v in fields.items()}
            print(f"      {kind.__name__}: status {status:#010x} {fields}")
        kmt.close(info.hAdapter)
    names = [g["name"] for g in kmt.adapters()]
    print(f"    usable GPUs: {names}")

    import win32pdh
    dx = agent.DxGpus()
    dx.read()
    time.sleep(1.2)
    gpus, mem, util, vram = dx.read()
    print(f"    read: {gpus}; {len(mem)} programs with GPU memory, "
          f"{len(vram)} on a card")
    check("a real read has the right shape", all(set(g) == KEYS for g in gpus), gpus)
    check("nothing failed on the way", not dx._failed)
    check("the English counter call exists", hasattr(win32pdh, "AddEnglishCounter"))

if FAILS:
    print(f"\n{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("\nALL GPU TESTS PASS")
