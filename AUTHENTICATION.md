# Authentication

Who proves what to whom in CoreGauge: the LAN token, the relay handshake, and
pairing. This file is the auth story only — endpoints, payloads and key sets
live in [pulse-agent/PROTOCOL.md](pulse-agent/PROTOCOL.md).

Two planes, one agent:

- **LAN** — a phone on the same network talks to the agent directly.
- **Relay** — the agent dials out to `relay.coregauge.app` and the phone
  reaches it through the tunnel from anywhere.

The agent is a dumb pipe on both planes: it enforces its own token auth and
its kill/power guards, and nothing else. Everything above the pipe
(entitlement, plan limits) is enforced server-side at the relay.

## LAN: X-Pulse-Token

Every agent endpoint except `GET /health`, the browser page (`GET /`), and the
LAN-only pairing routes (`GET /pair/discover`, `POST /pair`) requires the header
`X-Pulse-Token: <token>`, compared in constant time; wrong or missing → 401
plus an `AUDIT 401` line in `agent.log` with the client IP. The agent accepts
either the master token generated on first run (uuid4 hex, stored in
`config.json` and never logged) or any per-device token issued by PIN pairing
(stored as a SHA-256 hash in `paired_devices.json`).
Kill/power gating (`enableKill`, `enablePower`, the system denylist, power
delay) is enforced by the agent on every call — LAN or relay.

## Pair with a PIN

Devices on the same LAN can pair without copying the master token or scanning a
QR code:

1. **Start a PIN on the host PC.** Open **Setup** in CoreGauge (under **Pair a
   device**, or click **New code**), or run `CoreGaugeAgent.exe --pair`
   (`python agent.py --pair`) in a terminal. The agent generates a one-shot
   4-digit PIN valid for 120 seconds and prints/shows it locally only (never
   logged).
2. **Pair from the other device.** In CoreGauge on another PC, open **Setup**,
   enable **Monitor another PC**, and click **Scan LAN** (probes
   `GET /pair/discover`) or enter the host's IP and the 4-digit code under
   **Add PC by IP + 4-digit code**. QR links and manual host/port/token entry
   remain available under **QR link or manual token**.
3. **Scoped token + revocation.** `POST /pair` consumes the PIN immediately and
   mints a unique 64-hex token for that device. The agent stores only its
   SHA-256 hash in `paired_devices.json` (`0600`), so each device can be revoked
   individually from **Setup → Pair a device → Paired devices → Revoke** without
   rotating the master token. When the relay is enabled and registered,
   `POST /pair` also mints and returns `relayUrl` and `deviceToken` inline
   (best-effort) so away-from-home access works without re-pairing.

Safeguards: 4 wrong guesses return `401` with remaining attempts; the 5th clears
the PIN and enforces a 60-second cooldown (`429`). All `/pair*` routes refuse
relay-proxied traffic (`403`), and `/pair/start`, `/pair/devices`, and
`/pair/revoke` are loopback-only and require `X-Pulse-Token`. Wire shapes live
in [pulse-agent/PROTOCOL.md](pulse-agent/PROTOCOL.md).

## LAN: the browser page's view-only key

`GET /` is a page that shows this PC's readings in a browser. Its link carries a
separate random key (22 characters, `view_key.json`) that the page
sends as `X-CoreGauge-View-Key`. The agent accepts it for `GET /snapshot` and
`GET /history` and nothing else, and the relay tunnel doesn't pass it on. So
someone with the link can see the readings and program names from the same
network, and can't end a program or shut the PC down.

The key is made the first time someone asks for a link in the app. Making a new
link replaces it, and every older link stops working. `webViewer: false` in
`config.json` turns the page and the key off.

## Agent registration (agentId + agentSecret)

On the first relay connect the agent POSTs `/agent/register` with its
`agent_id.json` id. The relay answers **once** with an `agentSecret`; the
agent stores it in `relay_secret.json` (git-ignored, never logged) and the
relay keeps only its SHA-256 hash. If the local secret is lost while the id
is already registered, the relay answers 409 and an operator must reset it —
LAN keeps working regardless.

## Device tokens: `--relay-pair`

`python agent.py --relay-pair` authorizes with the agent secret and asks the
relay to mint a `deviceToken` (256-bit random; the relay stores only its
SHA-256 hash; revocable). The agent prints a 4-digit code plus the pairing
link and QR — terminal only, never `agent.log`:

    coregauge://pair?relay=…&agentId=***&deviceToken=***&token=***&name=…&code=…&host=…&port=…

- `deviceToken` — what the phone presents to the relay for API access.
- `token` — the agent's LAN `X-Pulse-Token`, so the app can also go direct.
- `host` / `port` — the agent's LAN address, so the phone can prefill
  direct-LAN pairing from the QR alone.
- `code` — the 4-digit code the user matches in the app while pairing.

`code=` has two meanings. In a LAN link (no `relay=`/`deviceToken=`) it is
the deterministic hash of `host:port:token` and clients reject a mismatch.
In a `--relay-pair` link (both `relay=` and `deviceToken=` present) it is a
random PIN; clients skip the hash check and just show it for matching.

**The link and QR are secrets** — they carry the LAN token and the device
token. Treat them like passwords.

## Device tokens for LAN-paired phones: `POST /relay/device-token`

A phone paired from the Windows app's QR holds only the LAN token. While it
is on the LAN it calls `POST /relay/device-token` with that token; the agent
mints a `deviceToken` with its agent secret (the same relay call as
`--relay-pair`) and returns `relayUrl`/`agentId`/`deviceToken`. So someone can
pair once, use CoreGauge free on the LAN, buy Premium later, and have relay
access with no re-pairing: the phone already holds a device token, uploads its
receipt to the relay, and the relay unlocks (or, on expiry, 402s) that token.
Nothing is sent to the PC on purchase or expiry; the agent never gates.

The route is LAN-only: the agent stamps every relay-replayed request with
`X-CoreGauge-Via-Relay`, which a relay frame cannot set or clear, and the
route answers 403 when it is present. Full contract: pulse-agent/PROTOCOL.md.

## Relay connect

The agent holds a WebSocket tunnel to `wss://<relayUrl>/agent/connect` with
headers `X-Agent-Id: <agent_id.json id>` and
`Authorization: Bearer *** The relay verifies the secret (SHA-256,
constant-time) before bridging anything.

Phone → relay → agent requests arrive as JSON frames the agent replays
against its **own** HTTP server over loopback. The relay forwards only
`X-Pulse-Token`, `Content-Type` and `Accept`, so the agent's LAN auth,
denylist and gating apply unchanged (details: pulse-agent/PROTOCOL.md →
"Relay transport").

## Premium entitlement (server-side)

Plan gating is enforced **at the relay, never in the agent**: an unentitled
device token is refused with `402 relay subscription required` (the
`RELAY_SUBSCRIPTION_PRODUCTS` env configures the subscription products on the
relay side). Billing is currently a permissive stub (free during testing),
but the enforcement point is the relay — flipping `relayEnabled` on or off in
an agent config never changes what anyone is entitled to.