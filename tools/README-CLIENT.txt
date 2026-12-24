# CoreGauge — client PC package

**CoreGauge** is a small Windows companion for the **CoreGauge** PC-monitor agent.
It shows live CPU / GPU / memory / disk / network stats, the top processes,
and PC power controls — everything is served by the CoreGauge agent on the PC.

## Install (2 minutes)

1. Unzip anywhere on the PC (e.g. `C:\CoreGauge\`).
2. Place `CoreGauge.exe` **in the same folder as the CoreGauge agent** (next to the
   agent's `config.json`) — or anywhere on a machine that can reach the agent
   over the LAN.
3. Double-click `CoreGauge.exe`. It finds the agent automatically:

   | Priority | Location |
   |---|---|
   | 1 | `coregauge.json` next to the exe (your overrides — wins outright; a legacy `pulsewin.json` is still read when no `coregauge.json` exists) |
   | 2 | `config.json` next to the exe |
   | 3 | `../PulseAgent/config.json` (sibling folder) |
   | 4 | `%LOCALAPPDATA%\PulseAgent\config.json` |
   | default | `127.0.0.1:8770` |

4. If nothing is found (e.g. the agent runs on another PC), open **Setup** in
   the app, turn on **Monitor another PC** (opt-in, off by default), enter the
   agent's host and port, then **Test connection**.

## Notes

- **Token** — the agent's access token is never shown in the app. If the agent
  requires one and auto-discovery did not find it, type it once in Setup
  (leave the field empty later to keep the stored token).
- **Start with Windows** — enable it in Setup to launch CoreGauge automatically at
  sign-in. Per-user only (no admin needed), stored in the registry Run key (value `CoreGauge`).
  It starts **tray-only** (no window pops up) — click the CoreGauge tray icon to
  open the window.
- **Light theme** — enable the **Light theme** switch in Setup and press Save
  to switch the whole app to a light palette (persisted; dark is the default).
- **Remote agent** — only when the agent runs on a *different* PC: copy
  `pulsewin.example.json` to `coregauge.json` next to the exe and fill in the
  host/port. Do **not** place a `coregauge.json` next to the agent's own
  `config.json` — it takes priority and would hide the agent's token.
- **Remote access (relay)** — on the agent PC run `CoreGaugeAgent.exe --relay-pair`
  to pair a phone from anywhere (prints a 4-digit code and a pairing link/QR).
  `--relay-devices` lists paired devices; `--relay-revoke <id>` revokes one.
- **Safety** — kill and power actions always ask for confirmation, and the
  agent itself decides what is allowed (protected system processes never show
  a kill button; power/kill can be disabled in the agent's config).

## Requirements

Windows 10/11 x64. No runtime dependencies — single exe.

## License

Free software under the GNU General Public License, version 3: see `LICENSE.txt`.
Source code: https://github.com/liamlharris/coregauge-win
