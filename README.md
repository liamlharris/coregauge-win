<p align="center">
  <img src="Assets/Logo/coregauge-logo-transparent-256.png" alt="CoreGauge logo" width="128" height="128" />
</p>

# CoreGauge for Windows: PC temperature monitor and remote control

CoreGauge is a free, open source hardware monitor for Windows 10 and 11. It shows GPU temperature, GPU and CPU load, VRAM, memory, disk and network, and which programs use the most CPU, GPU and memory. From another computer on your network you can watch the same readings, end a frozen game, or restart and shut down the PC. An iPhone app is in beta.

**[Download CoreGauge-Setup.exe](https://github.com/liamlharris/coregauge-win/releases/latest/download/CoreGauge-Setup.exe)** (Windows 10 or 11, always the latest release)

[Website](https://coregauge.app/windows.html) · [Try the live demo](https://coregauge.app/demo.html) · [How it works](https://coregauge.app/how-it-works.html) · [iPhone app (beta)](https://coregauge.app/iphone.html) · [CoreGauge for Linux](https://github.com/liamlharris/coregauge-linux)

<p align="center">
  <img src="Assets/Screenshots/dashboard.png" alt="CoreGauge dashboard on Windows with CPU load, GPU load and temperature, VRAM, memory, disk and network" width="400" />
  <img src="Assets/Screenshots/processes.png" alt="CoreGauge process list on Windows sorted by CPU, with a button to end each process" width="400" />
</p>
<p align="center"><sub>The real app, showing sample data.</sub></p>

## What you can do with it

- **Check temperatures while you play.** GPU temperature, load, VRAM and power draw stay visible on a second computer, so nothing covers the game.
- **End a frozen game when Task Manager won't open.** Pick the process on the other computer and confirm. Windows' own processes are protected.
- **See what is using your GPU or CPU.** Sort processes by CPU, memory or GPU.
- **Keep an eye on a local AI model, render or long build.** Watch GPU load, temperature and VRAM without sitting at the PC. The agent keeps 48 hours of readings.
- **Restart or shut down from another room.** A short countdown gives you time to cancel.
- **Open it in a browser.** Any device on your network can show this PC's readings from a link, with no app. The page is view-only.
- **Watch several PCs.** The same app connects to other Windows PCs and to [Linux machines](https://github.com/liamlharris/coregauge-linux) that run CoreGauge.

Monitoring and control on your own network are free, with no account and no ads. Checking a PC from a phone away from home is part of [Premium](https://coregauge.app/pricing.html), which is bought in the iPhone app.

## Good to know before you install

- **CPU temperature:** most desktop PCs don't give it to programs without a driver. CoreGauge then shows n/a and offers [PawnIO](https://pawnio.eu), a free driver by another developer. Everything else works without it.
- **GPUs:** NVIDIA, AMD and Intel, including several at once. AMD and Intel support is new and was tested with simulated cards only. If yours reads wrong, please [open an issue](https://github.com/liamlharris/coregauge-win/issues).
- **Windows may warn you about the installer,** because it isn't code-signed yet. Its checksum is on the [release page](https://github.com/liamlharris/coregauge-win/releases/latest).
- **Relay:** the agent keeps an encrypted connection to our relay so access from a phone away from home can work. Set `relayEnabled` to `false` in the agent's `config.json` to turn it off. The [privacy policy](https://coregauge.app/privacy.html) says what the relay stores.

## Guides

They cover the free and built-in ways too, not only CoreGauge.

- [Game frozen, Task Manager won't open: how to close it](https://coregauge.app/guides/game-frozen-task-manager-wont-open.html)
- [CPU temperature not showing in Windows: why, and the fix](https://coregauge.app/guides/cpu-temperature-not-showing-windows.html)
- [How to monitor PC temps on your phone while gaming](https://coregauge.app/guides/monitor-pc-temperature-on-phone-while-gaming.html)
- [Check another PC's CPU and GPU temperature over the network](https://coregauge.app/guides/monitor-another-pc-temperature.html)
- [What is using my VRAM?](https://coregauge.app/guides/what-is-using-my-vram.html)
- [How to end a process on another PC at home](https://coregauge.app/guides/end-process-on-another-pc.html)

[All guides](https://coregauge.app/guides/)

Questions? See [support](https://coregauge.app/support.html). The rest of this page is for people who want the details or build it themselves.

## How it is built

The Windows package combines the [monitoring agent](pulse-agent/README.md) (`pulse-agent/`) and a lightweight Rust/Slint app (`CoreGauge.exe`). The agent serves this app and the phone, Mac and Linux clients over the local network, with a documented [HTTP/JSON API](https://coregauge.app/docs.html). The app is a single exe (~12 MB) that uses ~12 MB RAM in steady state and needs no runtime.

## Quick start (Host + Client PC)

1. Run `CoreGauge.exe` from the packaged folder (next to `CoreGaugeAgent.exe` or `pulse-agent/`), or anywhere on a machine that can reach a remote agent over the LAN.
2. When running in local mode (the default), if `127.0.0.1:<port>/health` is not already reachable, `CoreGauge.exe` automatically starts a sibling `CoreGaugeAgent.exe` or `pulse-agent/supervise_agent.py` detached in the background (`CREATE_NO_WINDOW`).
3. It auto-discovers the agent config in priority order (stopping at the first parseable match):

   | Priority | Location |
   |---|---|
   | 1 | `coregauge.json` next to the exe (your own overrides — wins outright; a legacy `pulsewin.json` is still read when no `coregauge.json` exists) |
   | 2 | `config.json` next to the exe |
   | 3 | `pulse-agent/config.json` |
   | 4 | `../PulseAgent/config.json` (sibling dir) |
   | 5 | `%LOCALAPPDATA%\PulseAgent\config.json` |
   | default | `127.0.0.1:8770` |

4. To monitor another PC instead, open **Setup** in the app, enable **Monitor another PC**, and either click **Scan LAN** or enter the host IP and the 4-digit PIN shown in **Setup → Pair a device** on the host PC (or printed by `CoreGaugeAgent.exe --pair`). Each paired device gets its own revocable token; see [Pair with a PIN](AUTHENTICATION.md#pair-with-a-pin). QR links and manual host/port/token fields remain under **QR link or manual token** (the token field never shows the saved secret — leave it empty to keep the current token, or type a new one to replace it).
5. Remote access (away from the LAN): pair a phone through the relay with `CoreGaugeAgent.exe --relay-pair` (or `python agent.py --relay-pair`) — it prints a 4-digit code and a pairing link/QR. `--relay-devices` lists paired devices; `--relay-revoke <id>` revokes one. Details in [pulse-agent/README.md](pulse-agent/README.md).
6. To watch this PC on a device without the app, such as an old tablet or a work laptop: open **Setup**, press **Show link** under **View in a browser**, then scan the QR code or open the link there. The page is view-only and works on your own network. Whoever has the link can see the readings; **Make a new link** ends the old one, and `"webViewer": false` in the agent's `config.json` turns the page off.
7. Optional: enable **Start with Windows** in Setup (per-user HKCU Run key, no admin needed).

## Features

- Live stat cards: CPU (usage/temp/clock/cores), GPU (usage/temp/VRAM), memory, disk R/W, network throughput, uptime + OS.
- **Remote access via relay (bundled agent)** — `relayEnabled` / `relayUrl` in the agent's `config.json` (default on) keep an outbound WSS connection to `relay.coregauge.app` so CoreGauge clients can reach this PC from anywhere without port-forwarding; pairing and details in [pulse-agent/README.md](pulse-agent/README.md).
- Top processes by CPU with a red **×** kill button — confirm dialog first; the agent enforces the real denylist (system processes, pid ≤ 4, the agent itself, its supervision chain). Protected processes never show a kill button.
- Power menu (shut down / restart / cancel pending) with a confirmation step; hidden entirely when the agent config disables power (`enablePower: false`).
- Kill/power controls are hidden when the agent config disables them (`enableKill` / `enablePower`).
- Toast messages report every kill/power result.
- **Start with Windows** toggle in Setup — writes the per-user Run key (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run\CoreGauge`, replacing any legacy `PulseWin` value) at the current exe path. The registry is the source of truth; the JSON copy in `coregauge.json` is informational.
- **Masked token field** — the saved agent token is never shown in the UI (safe for screenshots/screen-sharing); an empty field on save keeps the current token, typing one replaces it.
- **System tray** — closing the window hides CoreGauge into the tray (polling keeps running); left-click on the tray icon toggles the window, right-click opens its menu (**Show CoreGauge** / **Quit**). The in-app Quit button or the tray menu's Quit exits fully. Icon asset: `ui/tray-icon.png`, regenerated by `tools/make_tray_icon.py`.
- **Light theme** — the **Light theme** switch in Setup flips the whole interface palette (window, stat cards, dialogs, and the Fluent widget palette — buttons, inputs, switches) between dark and light, applied on **Save** and persisted in `coregauge.json` (`"light_theme": true`). Dark is the default. The OS title bar follows the Windows theme, not the app.

## Build

```
cargo build --release
```

Release profile: lto, codegen-units=1, strip, panic=abort. Debug builds work too; `target\debug\CoreGauge.exe` runs identically (config discovery and local host auto-start walk up to 3 levels, so dev runs find `pulse-agent/` or a sibling `PulseAgent` dir).

## Unified 2-in-1 packaging

`tools\package-client.ps1` builds the release exe and stages the unified 2-in-1 Windows Host+Client bundle in `dist\` — `CoreGauge.exe` + `pulse-agent/` host runtime (plus `CoreGaugeAgent.exe` if built in `pulse-agent\dist\`) + client README + example remote-agent override config:

```
powershell -NoProfile -ExecutionPolicy Bypass -File tools\package-client.ps1                # build + pack 2-in-1 bundle
powershell -NoProfile -ExecutionPolicy Bypass -File tools\package-client.ps1 -SkipBuild -Smoke
powershell -NoProfile -ExecutionPolicy Bypass -File tools\package-client.ps1 -ClientOnly     # omit host runtime (remote client only)
```

Output: `dist\CoreGauge-client.zip`. `-Smoke` runs `--smoke` against the local agent first and refuses to pack on failure.

## Store and website builds

They differ in updates and in CPU temperature: see [packaging/README.md](packaging/README.md).

## Microsoft Store package

See [packaging/msix/README.md](packaging/msix/README.md).

## Installer

`CoreGauge-Setup.exe` installs the app and agent for the current user in `%LOCALAPPDATA%\Programs\CoreGauge` (no admin; the agent asks once for its firewall rule on first run). On a first install it stops an older copy (portable or run from source with Python) and takes over its token and pairings. It cannot see a copy running as administrator; the app then says another copy is running. Uninstalling removes settings, token and history, but not the firewall rules, which would need admin.

The **Installer** workflow builds it, then installs, updates and uninstalls it on a clean Windows machine. Sources: `packaging/installer/`.

## Updates and publishing a release

CoreGauge checks `https://api.github.com/repos/liamlharris/coregauge-win/releases/latest` (public repo, no token) once a day while it runs. Drafts, prereleases and tags that are not `vX.Y.Z` are ignored. Until the first release exists the API returns 404 and the check is skipped quietly.

- **Installed with `CoreGauge-Setup.exe`:** it downloads the release's `CoreGauge-Setup.exe`, checks it against the release's `SHA256SUMS`, installs it silently and restarts, in the tray if it was in the tray. Settings and pairings stay. **Update automatically** in Setup turns this off (`"auto_update": false` in `coregauge.json`); the update button then installs on click.
- **Portable zip:** it only shows a notice that links to the release page.
- **Microsoft Store:** the Store updates it.

`PULSE_UPDATE_URL` overrides the API URL for testing; downloads must then come from the same folder as that URL.

To publish a release, which every installed copy will install within about a day:

1. Bump `version` in `Cargo.toml` and `Cargo.lock` (e.g. `1.1.1`) and merge to `main`.
2. Tag that commit and push the tag: `git tag v1.1.1 && git push origin v1.1.1`. The Installer workflow builds, tests and publishes it. The tag must match the version.

## Headless / testing flags

All of these exit without opening a window (except the `--ui-*` hooks and `-pulseTheme`, which open the window and drive it deterministically for screenshots):

| Flag | Purpose |
|---|---|
| `--smoke` | Discover config, probe `/health` + `/snapshot`, print results, exit. Exit 0 = pass. |
| `--poll-only` | Poll the agent headlessly (no window) at the configured interval, heartbeat every 30 s. Use for RAM/latency isolation — measure private bytes externally (`Get-Process … PrivateMemorySize64`). |
| `--no-timer` | Open the window but never start the UI timer (poller still runs). Diagnostic: isolates per-wakeup vs per-frame/event-loop RAM cost. |
| `--probe-kill` | Spawn a self-owned dummy (`ping`), ask the agent to kill it, verify it dies. Never touches anything else. |
| `--probe-power` | POST power `cancel` (harmless by protocol) and report. |
| `--autostart-check` | Print the HKCU Run-key state + exe path, exit. |
| `--autostart-on` | Point the Run key at the current exe, print the value, exit. |
| `--autostart-off` | Remove the Run key value, exit. |
| `--ui-kill-confirm` | Open the kill-confirm dialog on a real non-system process (for screenshots). |
| `--ui-power` | Open the power menu overlay. |
| `--ui-power-confirm` | Open the power overlay on the shutdown-confirm step. |
| `--ui-setup` | Open the Setup dialog (re-syncs the Start-with-Windows switch from the registry). |
| `-pulseTheme light\|dark` | Force the interface palette for deterministic captures (e.g. `CoreGauge.exe -pulseTheme light`). Not persisted. |

## Safety

- The agent is the source of truth for what may be killed/powered; CoreGauge only mirrors its flags for UX gating. A remote agent still answers 403 when disabled.
- Destructive actions always go through a confirm dialog; power shutdown/restart always confirm.
- Never registers anything machine-wide; autostart is per-user (HKCU) only.

## License

Copyright (C) 2026 William Harris

CoreGauge for Windows is free software. You can use, change and share it under the [GNU General Public License, version 3](LICENSE) (`GPL-3.0-only`). It comes with no warranty.

The CoreGauge name and logo are not included. The license gives you no right to use them as your own name or branding (GPL section 7(e)). You can pass on unmodified copies as they are; if you distribute a changed version, give it a different name and icon.

The app is built with [Slint](https://slint.dev), used under GPL-3.0. Other bundled libraries keep their own licenses, all compatible with GPL-3.0.
