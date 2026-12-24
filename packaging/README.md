# Two Windows builds

| | Website and GitHub | Microsoft Store |
|---|---|---|
| File | `CoreGauge-Setup.exe` | `CoreGauge_<version>_x64.msix` |
| Built by | [installer/](installer/), Installer workflow | [msix/](msix/README.md), Store package workflow |
| Updates | by itself, from GitHub releases | by the Store |
| CPU temperature | offers the PawnIO driver | only where Windows exposes it |

The app is the same program in both. `store::is_packaged()` tells them apart while it runs.

## The Store build never mentions the driver

Most desktops give programs no CPU temperature without a kernel driver. The website build offers one, [PawnIO](https://pawnio.eu): a pop-up when there is no reading, and a note with a direct download link in Setup. Someone who answers "Not now" keeps the note and doesn't see the pop-up again.

The Store build must not do any of that. Store policies 10.2.3 and 10.2.4 (read in December 2026) don't allow an app to send people to a driver or another program's installer without an agreement with Microsoft, and our Store listing says the package has no driver or service. So:

- `cputemp::available()` in `src/cputemp.rs` is false in a Store install. The pop-up, the note and the download link all depend on it.
- The sensor modules (`pawnio\`) are only in `CoreGauge-Setup.exe`. `test_msix.ps1` fails if they end up in the Store package.
- Don't mention the driver in the Store listing or its screenshots.

## How CPU temperature works in the website build

1. The person installs PawnIO from its own download link. We don't ship it. It is a signed driver by another developer, not by Microsoft.
2. **Turn on** asks for administrator rights once. It copies `CoreGauge.exe` and one sensor module to `C:\Program Files\CoreGauge CPU temperature` and adds a scheduled task of the same name. PawnIO only answers administrators, and a program that runs as one must sit where other programs can't replace it.
3. The task serves the reading on `127.0.0.1:8771`, where the agent already looks for a temperature (see "CPU temperature source" in `pulse-agent/PROTOCOL.md`).

**Turn off** in Setup, or uninstalling CoreGauge, removes the task and the folder. PawnIO stays, because other programs may use it; it is listed under Windows' installed apps.

PCs that already show a temperature, for example through AMD's Ryzen Master helper (`sensor_sidecar.py`), see none of this.

An app update doesn't replace the copy in Program Files, since that takes administrator rights. After a change to the helper, turning it off and on again installs the new one.

`installer/get_pawnio_modules.ps1` downloads the modules at a pinned version and checks their SHA-256. They are LGPL-2.1; their notice and licence are in `installer/pawnio/` and ship with them.
