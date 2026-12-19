#!/usr/bin/env python3
"""PC runtime-verification capture (r23-Q6) — run ONCE on the Windows PC
after power-on:  python capture_nvidia_smi.py

Records everything the ported agent needs that CANNOT be assumed from
Linux (reviewer warned: "don't assume Linux stdout/rc=2 carries over"):
  1. invalid-field wording for BOTH throttle spellings: exit code +
     stdout/stderr routing (the settle gate keys on "is not a valid
     field");
  2. console codepage (chcp) — the errors="replace" + text=True
     rationale;
  3. nvidia-smi speed: 20 cold + 20 warm runs (p50/p95/max). If the
     warm max exceeds ~1.5 s: raise _GPU_MAIN_TIMEOUT / the _smi
     timeout to 4 s (the spawn-rate invariant does not depend on the
     timeout value).
Writes capture_nvidia_smi.json next to itself; prints a summary.
Never prints the agent token; does not touch the agent.
"""
import json
import os
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SMI_ARGS = ["--query-gpu=power.draw,clocks_event_reasons.active",
            "--format=csv,noheader,nounits"]


def run_smi(smi, args, timeout=10):
    t0 = time.monotonic()
    try:
        p = subprocess.run([smi] + args, capture_output=True, text=True,
                           errors="replace", timeout=timeout)
        return {"rc": p.returncode, "stdout": p.stdout, "stderr": p.stderr,
                "seconds": round(time.monotonic() - t0, 3)}
    except subprocess.TimeoutExpired:
        return {"rc": None, "stdout": None, "stderr": None,
                "seconds": round(time.monotonic() - t0, 3), "timeout": True}


def main():
    out = {}
    # 0. locate nvidia-smi exactly the way the agent does
    smi = None
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    cand = os.path.join(system_root, r"System32", "nvidia-smi.exe")
    if os.path.isfile(cand):
        smi = cand
    else:
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        cand = os.path.join(pf, r"NVIDIA Corporation", "NVSMI",
                            "nvidia-smi.exe")
        if os.path.isfile(cand):
            smi = cand
    out["nvidia_smi_path"] = smi
    if smi is None:
        print("nvidia-smi NOT FOUND — is the driver installed?")
    else:
        out["version"] = run_smi(smi, ["--version"])
    # 1. invalid-field wording, both spellings
    invalid = {}
    for spell, field in (("modern", "clocks_event_reasons.active"),
                         ("legacy", "clocks_throttle_reasons.active")):
        r = run_smi(smi, ["--query-gpu=power.draw," + field,
                          "--format=csv,noheader,nounits"]) if smi else {}
        if r.get("rc") is not None:
            txt = ((r.get("stdout") or "") + (r.get("stderr") or "")).lower()
            r["has_invalid_field_phrase"] = "is not a valid field" in txt
        invalid[spell] = r
    out["invalid_field"] = invalid
    # 2. console codepage
    try:
        cp = subprocess.run(["chcp"], capture_output=True, text=True,
                            timeout=5)
        out["chcp"] = {"rc": cp.returncode, "stdout": cp.stdout.strip()}
    except Exception as e:
        out["chcp"] = {"error": str(e)}
    # 3. speed: 20 cold + 20 warm
    if smi:
        cold, warm = [], []
        for i in range(40):
            r = run_smi(smi, SMI_ARGS)
            (cold if i < 20 else warm).append(r["seconds"])

        def stats(xs):
            xs = sorted(xs)
            n = len(xs)
            return {"n": n, "p50": xs[n // 2],
                    "p95": xs[max(0, int(n * 0.95) - 1)], "max": xs[-1]}

        out["speed"] = {"cold": stats(cold), "warm": stats(warm)}
        out["speed"]["raise_timeout_to_4s"] = out["speed"]["warm"]["max"] > 1.5
    path = os.path.join(HERE, "capture_nvidia_smi.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    print(json.dumps(out, indent=1))
    print(f"\nwrote {path}")


if __name__ == "__main__":
    main()
