#!/usr/bin/env python3
"""Build the Microsoft Store package (CoreGauge_<version>_x64.msix).

Needs identity.json filled in, a release CoreGauge.exe, the agent built with CoreGaugeAgentStore.spec, and
the Windows SDK tools (makepri.exe, makeappx.exe). See README.md. The result
is unsigned on purpose: the Store signs it after certification.
"""
import argparse
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def cargo_version() -> str:
    text = (ROOT / "Cargo.toml").read_text(encoding="utf-8")
    return re.search(r'(?m)^version = "(\d+\.\d+\.\d+)"', text).group(1)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exe", type=Path, default=ROOT / "target/release/CoreGauge.exe")
    ap.add_argument("--agent-dir", type=Path, default=ROOT / "pulse-agent/dist/CoreGaugeAgent")
    ap.add_argument("--sdk-bin", type=Path, required=True, help="folder with makeappx.exe and makepri.exe")
    ap.add_argument("--runner", default="", help="command prefix for the SDK tools (e.g. wine)")
    ap.add_argument("--out", type=Path, default=ROOT / "dist")
    args = ap.parse_args()

    # From Partner Center > CoreGauge > Product identity; not secret.
    identity = json.loads((HERE / "identity.json").read_text(encoding="utf-8"))
    if "PLACEHOLDER" in str(identity):
        print("WARNING: identity.json still has placeholders; Partner Center will reject this package")
    for needed in (args.exe, args.agent_dir / "CoreGaugeAgent.exe"):
        if not needed.is_file():
            ap.error(f"missing {needed}")
    if b"vcruntime140" in args.exe.read_bytes().lower():
        ap.error(f"{args.exe} needs the Visual C++ runtime, which a clean PC lacks; "
                 'build it with RUSTFLAGS="-C target-feature=+crt-static"')

    version = cargo_version() + ".0"  # the Store reserves the fourth part
    manifest = (HERE / "AppxManifest.xml").read_text(encoding="utf-8")
    for key, value in {
        "IDENTITY_NAME": identity["identity_name"],
        "PUBLISHER": identity["publisher"],
        "PUBLISHER_DISPLAY_NAME": identity["publisher_display_name"],
        "VERSION": version,
    }.items():
        manifest = manifest.replace("{{%s}}" % key, escape(value, {'"': "&quot;"}))

    def sdk(tool: str, *argv: object) -> None:
        cmd = args.runner.split() + [str(args.sdk_bin / tool), *map(str, argv)]
        done = subprocess.run(cmd, cwd=work, capture_output=True, text=True, errors="replace")
        if done.returncode:
            raise SystemExit(f"{tool} failed ({done.returncode})\n{done.stdout}\n{done.stderr}")

    args.out.mkdir(parents=True, exist_ok=True)
    out = args.out.resolve() / f"CoreGauge_{version}_x64.msix"
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        stage = work / "stage"
        shutil.copytree(HERE / "Assets", stage / "Assets")
        shutil.copy2(args.exe, stage / "CoreGauge.exe")
        shutil.copy2(ROOT / "LICENSE", stage / "LICENSE.txt")
        shutil.copytree(args.agent_dir, stage / "pulse-agent")
        shutil.copy2(HERE / "priconfig.xml", work)
        (stage / "AppxManifest.xml").write_text(manifest, encoding="utf-8")
        # Relative paths, so the tools behave the same natively and under Wine.
        sdk("makepri.exe", "new", "/pr", "stage", "/cf", "priconfig.xml",
            "/mn", "stage\\AppxManifest.xml", "/of", "stage\\resources.pri", "/o")
        sdk("makeappx.exe", "pack", "/d", "stage", "/p", "out.msix", "/o")
        shutil.copy2(work / "out.msix", out)
    print(f"{out}  ({out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
