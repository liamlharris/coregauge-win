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

Every agent endpoint except `GET /health` and the browser page requires the header
`X-Pulse-Token: <token>`, compared in constant time; wrong or missing → 401
plus an `AUDIT 401` line in `agent.log` with the client IP. The token is
generated on first run (uuid4 hex), stored in `config.json` and never logged.
Kill/power gating (`enableKill`, `enablePower`, the system denylist, power
delay) is enforced by the agent on every call — LAN or relay.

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