# Microsoft Store package

`build_msix.py` turns a release build into `dist/CoreGauge_<version>_x64.msix`, the file to upload to Partner Center. It is unsigned on purpose: the Store signs it after certification.

## Build one

Easiest: run the **Store package** workflow (Actions tab, "Run workflow"). It builds the app and agent on Windows, installs the package, checks that it works, and attaches the `.msix` to the run.

On a Windows PC with Rust, Python 3.12 and the Windows SDK:

```
$env:RUSTFLAGS = "-C target-feature=+crt-static"   # no Visual C++ runtime needed on the PC
cargo build --release
cd pulse-agent
python -m pip install -r ../packaging/msix/requirements.txt
python -m PyInstaller --noconfirm CoreGaugeAgentStore.spec
cd ..
python packaging/msix/build_msix.py --sdk-bin "C:\Program Files (x86)\Windows Kits\10\bin\<version>\x64"
```

`test_msix.ps1` (elevated) signs a copy with a throwaway certificate, installs it, checks it and cleans up.

## Files

| File | What it is |
|---|---|
| `identity.json` | Package identity from Partner Center > Product identity. Must match exactly or the upload is rejected. Not secret. |
| `AppxManifest.xml` | Manifest template |
| `Assets/`, `make_assets.py`, `icon-1024.png` | Package logos and their generator |
| `priconfig.xml` | makepri settings |

For an update, raise `version` in `Cargo.toml` first: the Store refuses a version it has seen.

## How a Store install differs from the zip

`src/store.rs` and `_store_data_dir()` in `pulse-agent/agent.py` switch these on when the process has package identity:

- Settings, token, logs and history live in `%LOCALAPPDATA%\PulseAgent`, which Windows redirects into the package's own storage and deletes on uninstall. The install folder is read-only.
- "Start with Windows" uses the manifest's startup task instead of the Run key.
- The firewall rules (the agent's port, and UDP 5353 for LAN discovery) come from the manifest, so there is no UAC prompt.
- The GitHub update check is off; the Store updates the app.
- Opening the app again shows the running window instead of starting a second copy.
- Quit also stops the agent. Closing the window keeps both running in the tray.
- CPU temperature shows only where Windows exposes it. The driver that the website build offers is never mentioned here, see [Two Windows builds](../README.md).
