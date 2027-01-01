# CoreGauge agent for Windows

The background agent of [CoreGauge for Windows](../README.md). It serves this PC's readings (CPU and
GPU load, temperatures, memory, disk, network, processes) and its process and power controls to the
CoreGauge apps. The [CoreGauge installer](https://github.com/liamlharris/coregauge-win/releases/latest)
includes it. "Pulse" in file names and settings is CoreGauge's earlier name.

## Status (2026-12-12 overnight)

- Agent code is hardened and fully tested: **86/86 conformance checks**,
  **stress/race suite green**, **smoke tests green** (real data, end-to-end kill,
  denylist, power-cancel), and a **3600-second live soak green** (`test_soak.py`:
  3599 requests at 1 req/s + hostile mix, p95 latency 0.126 s, +0.5 MB memory,
  threads 5→6 bounded, zero sampler errors — no leaks under sustained polling;
  the earlier 5-minute, 30-minute and 1-hour soaks were green too).
- **Concurrent-kill race fixed** (found by the stress suite): TerminateProcess
  on an already-dead process succeeds silently while any handle is open, so two
  simultaneous kills of one pid could BOTH answer 200. `agent.py` now serializes
  check-and-kill (`_kill_lock`) and remembers killed pids for 5 s keyed by
  `create_time` (a pid the OS reused for a different process stays killable);
  duplicates answer 404. Pinned by `test_kill_race.py` (red/green-verified vs
  the pre-fix code).
- `agent.log` now **rotates at 2 MB** (one `agent.log.1` backup kept) so the
  24/7 audit trail can never grow unbounded — added 2026-12-12, unit-tested
  (threshold, single-generation backup, no-op safety).
- **Hand-edited `config.json` can no longer break the agent** — added 2026-12-12.
  All numeric/bool config values are sanitized once at load: invalid → default,
  out-of-range → clamped, `"false"`/`"no"`/`0` → False (never Python truthiness),
  non-dict root → run-on-defaults without overwriting the file. Every correction
  is logged. Plus a **sampler watchdog**: if the sampler thread ever dies the
  agent restarts it (a dead sampler would mean permanent 503s the supervisor
  can't see, since the process stays healthy). Unit-tested — 27 checks
  (`test_config_sanitize.py`).
- **Hostile/flaky-client HTTP hardening** — added 2026-12-12, found by the new
  `test_adversarial.py` battery (16 checks at the time, now 23 — red/green-verified against a
  pre-fix build):
  - a request body that stalls mid-upload (flaky Wi-Fi) used to kill the
    handler thread on an uncaught timeout — now answered **408** + close;
  - `Transfer-Encoding: chunked` bodies used to be left unread, desyncing
    the keep-alive connection (request-smuggling class: the red test proved
    a smuggled follow-up request got processed) — now refused uniformly
    (400) before auth, connection closed;
  - write-side socket timeouts no longer raise;
  - `handle_error` now routes connection-level hiccups to one `agent.log`
    line and real handler bugs to the full traceback in `agent.log` —
    stderr is a null device under pythonw, so tracebacks there were
    invisible. The battery asserts the live instance produces zero
    unhandled tracebacks under the full abuse mix.
- **JSON-body + parser hardening round 2** — added 2026-12-12 ~22:05, found
  by the new `test_adversarial2.py` battery (26 checks: deep nesting,
  invalid UTF-8, NaN/Infinity, header case/OWS, absolute-form URIs, nul/BOM/
  LF-only request lines, duplicate/missing Host, 60 KB header values, 300
  headers, TLS garbage, Expect: 100-continue, HTTP/1.0 close semantics,
  CL:0 pipelining — red/green-verified against the pre-fix build):
  - **deeply nested JSON bodies** (arrays nest at 2 bytes/level, so the
    ~17k-level `RecursionError` threshold is reachable at ~34 KB — well
    under the 64 KB body cap) escaped the `ValueError`-only catch: no HTTP
    response + a full traceback in `agent.log` per request (log-flood
    vector). Now caught → uniform 400, keep-alive stays valid;
  - **OWS-padded token headers** (valid token with extra spaces) got a
    spurious 401 — RFC 9110 §5.5 says surrounding whitespace is not part
    of the field value; the token is now stripped before the constant-time
    compare (cannot weaken auth: the exact token bytes are still required).
  Full regression after the fix: conformance 86/86, adversarial 23/23,
  audit 15/15, kill-edge 34/34, config-sanitize 27/27, sampler-restart 8/8,
  smoke green — redeployed via supervisor restart, 5-min soak on the new
  build green.
- **Wire-format alignment: RFC 3339 `Z` timestamps** — added 2026-12-12
  ~22:20. PROTOCOL.md documents snapshot timestamps as `...Z`, but the
  agent emitted a `+00:00` offset instead (the Swift integration kit had
  been built around that deviation). The agent now emits canonical RFC
  3339 UTC (`%Y-%m-%dT%H:%M:%SZ`), and the conformance check was
  strengthened from a prefix match to the exact form (red proved the
  deviation, green after the fix). Full regression on the new build:
  conformance 86/86, adversarial 23/23 + 26/26, audit 15/15, kill-edge
  34/34, config-sanitize 27/27, sampler-restart 8/8, log-rotation 13/13,
  supervisor restart-chain 3/3, smoke green; zero tracebacks in agent.log.
- **Protocol contract consistency** — added 2026-12-12 (doc audit,
  red/green-verified): PROTOCOL.md promised "malformed JSON → 400" but the
  code silently treated it as an empty object — the outcome was route-
  dependent (400 "invalid pid" on /processes/kill, **404** on unknown
  routes). Now a uniform `400 {"error":"malformed JSON"}` after auth,
  before routing; the body is fully consumed, so keep-alive stays valid
  (verified: 400 then 200 on the same connection). Empty body still means
  `{}`. PROTOCOL.md also corrected/extended for the hardening above
  (408 stalled body, TE-400, 30 s socket timeout, power `ok:false` +
  `returncode`/`detail` shape, pid ≤ 4 is 400 not 403) and the conformance
  suite tightened to match — now **86 checks** (new ones red-verified
  against the pre-fix build).
- **Sampler-restart wiring bug found and fixed** — added 2026-12-12
  (code audit, red/green-verified): the sampler watchdog existed to survive
  an unforeseen sampler-thread death, but `main()` assigned `server.sampler`
  once and `_restart_sampler()` rebound only a *local* — so after a restart
  the HTTP handlers kept reading the **dead** instance and served its frozen
  (or None) snapshot forever: the watchdog's recovery path was broken. Now
  the restart swaps `server.sampler` (handlers read it per request), carries
  the last good snapshot over (clients see ≤1 tick of slightly-old data, not
  errors), the liveness probe follows `server.sampler` (no restart storm on
  repeated deaths), and the interval is an injectable constant. New
  `test_sampler_restart.py` (8 checks, drives `main()` in-process with
  stubs — no port bound): red against the pre-fix build on exactly the swap
  assertion, green after the fix.
- **Keep-alive framing desync found and fixed** — added 2026-12-12
  (code audit, red/green-verified): the auth check and every GET respond
  BEFORE reading any request body, so a request that announced a body
  (Content-Length > 0) left those bytes on the socket — on HTTP/1.1
  keep-alive the server then parsed the leftover body bytes as the next
  request line. The red test proved it: a follow-up request pipelined
  inside the unread body got its own 200 (self-smuggling class). Fix: any
  response that leaves an announced body unread (a 401 on a POST with
  Content-Length, any GET that announces a body) closes the connection;
  an unparseable Content-Length is now a uniform 400 + close instead of
  being silently treated as 0. Battery extended to **19 checks** (the 3
  new ones red against the pre-fix build, all green after).
- **Duplicate Content-Length + TE-on-GET smuggling found and fixed** —
  added 2026-12-12 (code audit, red/green-verified): two more framing
  desyncs in the same class. (1) Duplicate `Content-Length` headers with
  *different* values: the headers object's `.get()` silently trusted the
  FIRST header, so `CL: 4` + `CL: <n>` read only 4 bytes and left the rest
  on the socket — the red test proved a pipelined request hidden inside
  the "unread" remainder got its own response. (2) `Transfer-Encoding`
  was refused on POST but ignored on GET — a chunked GET left its body
  bytes to desync the connection (red test: the smuggled follow-up got a
  200). Fix: Content-Length is now parsed per RFC 9110 §8.6 on every verb
  (identical duplicates / comma-joined form accepted as one length;
  unparseable, empty, or conflicting values → uniform 400 + close), and
  the TE refusal covers GET too. Side findings pinned by guard checks:
  Python 3.14 gives HTTP/0.9 requests a plain dict for `self.headers`
  (no `get_all` — header access is duck-typed), and stdlib `send_error`
  already emits `Connection: close`, so 501-with-body can't desync.
  Battery extended to **23 checks** (the 2 smuggling proofs red against
  the pre-fix build, all green after).
- It is **currently running** on port **8770** (`0.0.0.0`)
  under a **supervisor** (`supervise_agent.py`) that auto-restarts it within
  ~1 s if it ever crashes or is killed — verified by hard-kill test 2026-12-12.
- The agent **refuses to kill its own supervision chain** (its parent process
  and anything whose cmdline names `supervise_agent.py`), so a mistargeted
  kill request can never disable auto-restart — added 2026-12-12 after a
  conformance-test discovery bug exposed the gap (test fixed too).
- **Logon autostart is installed (no admin needed)**: `Startup\PulseAgent.vbs`
  (hidden pythonw supervisor) starts the agent at every logon — the same house
  pattern as the other daemons on this PC. Verified end-to-end 2026-12-12:
  vbs-launched supervisor stood by behind a running tree, then took over in
  ~2 s after the old tree was hard-killed (health back in ~8 s). The
  supervisor now re-checks the port before EVERY spawn, so duplicate
  instances (vbs + logon task racing at logon) can never crash-loop.
- **One thing needs you:** Windows Firewall still has no rule for the agent, so
  the iPhone cannot reach it over the LAN yet. Run **`FIX_FIREWALL.bat` as
  Administrator** (right-click → Run as administrator). It opens the firewall
  for port 8770 (the only admin-requiring step left) and, optionally,
  registers a redundant `PulseAgentSupervisor` logon task. That is the only gate.

## Running it

- Normally: it is already running (under `supervise_agent.py`, which restarts
  it automatically) and **autostarts at every logon** via
  `Startup\PulseAgent.vbs` (hidden, no admin). If it is ever stopped:
  double-click **`run_agent.bat`** (keep the window open), or
  `python agent.py` in this folder. For unattended operation prefer
  `python supervise_agent.py` (see its docstring for stop rules).
- Requires: Python 3 + `psutil` (`pip install psutil`).

LAN discovery (on by default): the agent announces this PC on the local network (mDNS, UDP 5353) so the
phone app lists it by itself. Set `"discoveryEnabled": false` and restart to disable.

LAN PIN pairing: `python agent.py --pair` (or `CoreGaugeAgent.exe --pair`) reads the master token from
`config.json`, calls loopback `POST /pair/start` on the running agent, and prints a one-shot 4-digit
pairing PIN and its remaining seconds (120 s) to stdout only (never logged). Clients on the same LAN
redeem it via `POST /pair` for a per-device 64-hex token; only its SHA-256 hash is saved in
`paired_devices.json` (git-ignored, `0600`), and devices can be revoked individually from the app.
Details: [PROTOCOL.md](PROTOCOL.md) ("Pairing") and [AUTHENTICATION.md](../AUTHENTICATION.md#pair-with-a-pin).

Browser page (on by default): `python agent.py --view-link` prints the link and QR code of a
view-only page with this PC's readings, for devices without the app (the app shows the same link
in Setup). `--new-view-link` makes a new link and ends the old one. The key is in `view_key.json`
(git-ignored); there is none until someone asks for a link. Set `"webViewer": false` and restart
to turn the page off. Details: PROTOCOL.md, "Browser page".

Relay (on by default): `"relayEnabled": true` and
`"relayUrl": "https://relay.coregauge.app"` (defaults) in `config.json`; set
`"relayEnabled": false` and restart to disable. On first connect the agent registers its `agent_id.json` id with the
relay and stores the returned secret in `relay_secret.json` (git-ignored,
never logged). Pair a phone with `python agent.py --relay-pair` (prints a
4-digit code, the pairing link, and a QR if `qrencode` is installed). The LAN
service is unaffected if the relay is unreachable. Full auth story:
[AUTHENTICATION.md](../AUTHENTICATION.md).

## Files

| File | Purpose |
|---|---|
| `agent.py` | The agent (HTTP server + 1 Hz sampler) |
| `supervise_agent.py` | Auto-restart supervisor for the agent (logs to `supervisor.log`) |
| `PROTOCOL.md` | Wire protocol spec for the app (endpoints, JSON shapes, auth) |
| `config.json` | Settings + the shared **token** — do NOT copy, commit or share it |
| `paired_devices.json` | SHA-256 hashes and metadata of PIN-paired client tokens (git-ignored, `0600`) |
| `agent.log` | Audit trail (who called kill/power, 401 rejections) |
| `FIX_FIREWALL.bat` | Run once **as admin**: opens the firewall for port 8770 + registers the agent's logon task |
| `run_agent.bat` | Manual launcher |
| `test_smoke.py` | End-to-end smoke tests (safe: kills only its own test process; power = cancel only) |
| `test_conformance.py` | 86 protocol/security checks against the LIVE agent on :8770 (power = cancel only; kill only self-spawned dummies + rejection cases; token never printed) |
| `test_stress.py` | Concurrency, kill-race, hostile-traffic and keep-alive stress (same safety rules) |
| `test_kill_race.py` | Concurrent-kill race + duplicate-kill guard battery (25 checks) on an isolated instance (:8892, kill enabled, power disabled): barrier-synchronized N-way concurrent kills of one dummy → exactly one 200, rest 404, victim dead; /snapshot stays 200 during a race; sequential duplicate kill (handle open) → 404; guard is per-pid; post-TTL re-kill → 404; self/parent/denylist kills still 403; exact `AUDIT KILL ok` audit count; post-battery health + zero tracebacks. Kills only self-spawned dummies; protected targets are refused by design. `--agent <path>` (red/green-verified vs the pre-fix backup: 4 race rounds show `[200, 200, ...]` double-kills) |
| `test_soak.py` | Long-run stability soak of the LIVE agent (default 300 s): latency, memory-leak and thread-growth budgets, log-error delta. Read-only against the agent process; matches the DEPLOYED agent specifically (cmdline must mention the PulseAgent dir, so concurrent temp-dir test instances can never be monitored by mistake). All output is teed to `soak_result.txt` so results survive the launching session (cron runs cannot poll other sessions' stdout) |
| `test_config_sanitize.py` | Unit tests for config sanitization + sampler watchdog (27 checks). Never touches the real config; log writes redirected to a temp file |
| `test_sampler_restart.py` | Sampler-restart wiring: drives `main()` in-process with stubs — swap, snapshot carry-over, no restart storm (8 checks). No port bound, real config/log untouched |
| `test_sampler_period.py` | Sampler PERIOD battery (3 checks): the update period must track the configured `sampleIntervalSeconds` regardless of `_collect()` cost (0.6-1.0 s on real hardware — nvidia-smi + full process scan + temp sensors); the old loop slept the full interval AFTER collect, stretching the period to ~1.7-2.0 s vs the promised ~1 Hz. Drives `Sampler.run()` in a daemon thread with a fake `_collect`: A) interval 1.0 + collect 0.6 → median gap ≤1.25 s; B) collect 1.3 s > interval → back-to-back, no added sleep; C) fast collect → period ≈ interval, no busy loop. `PULSE_AGENT_PY=<path>` runs it against another agent.py (red/green-verified vs `agent.py.bak-period-20261213`: 1.60 s gaps, 4 ticks/5.5 s) |
| `test_snapshot_accuracy.py` | Data-integrity battery (18 checks) vs the LIVE agent on :8770 — every other battery pins HTTP behaviour; this one pins the NUMBERS the app renders. Read-only against the agent (GET /snapshot + /health only; never kill/power): schema + identity (pcName == platform.node, RFC3339-Z timestamp age, uptime vs boot_time ±5 s, cores == cpu_count), memory totalGB exact + usedGB ±0.5 GB of psutil, disk capacity within slack + all rates finite ≥0, gpu field ranges + memoryTotalGB cross-checked against nvidia-smi directly, sampler ticking (uptime strictly advances over 3 s), CPU reacts to a 4-core spin (+≥8 pts over idle mean — noise-proof on a busy desktop), spin process listed with Task-Manager-normalized cpuUsage in the single-core window, disk writeMBs reacts to a stretched ~6 s write burst (shorter bursts finish between sampler ticks), process-list invariants (cap 100, unique pids, types/ranges, isSystem rules, ≥80% of listed pids alive), /health still ok after. Self-contained side effects only: spin children + burst temp file, both cleaned up; token never printed |
| `test_log_rotation.py` | agent.log rotation unit tests (13 checks): threshold rotate-before-append, one backup kept, rotation failure never raises (read-only/locked backup), unwritable log path survives, missing file recreated. LOG_PATH redirected to a temp dir; red/green-proven vs mutated rotation |
| `test_audit_log.py` | Audit-trail coverage (15 checks) on an isolated instance (:8872, kill/power enabled): 401 GET/POST rejections, kill ok / self-refused / supervision-chain / denylist denials, and power cancel all land in agent.log with `AUDIT` prefix + source IP; the spawned dummy is verifiably terminated. Kills only self-spawned processes; every other target is refused by design; power = cancel only. `--agent <path>` runs it against another agent.py (red/green-verified vs an audit-disabled mutant) |
| `test_kill_edge.py` | Kill/power payload + routing edge cases (34 checks) on an isolated instance (:8873, kill/power enabled): pid type validation (missing/string/float/`true` — the Python bool-is-int gotcha, caught only by the `pid<=4` guard), pid boundaries (0/4/-1), out-of-range 2**40 -> clean 404, extra fields ignored, Content-Type leniency; power action validation (missing/int/null/case) + idempotent double-cancel (200 ok=False, never schedules); routing strictness (trailing slash, case, query stripped, GET/POST-only routes, HEAD->501, keep-alive survives 404); duplicate token header wrong-first-wins; concurrent kill-vs-snapshot race. Kills only self-spawned dummies; power = cancel only. `--agent <path>` (red/green-verified: isinstance-removed mutant fails the 3 type checks, routing-normalizing mutant fails the 3 routing checks) |
| `test_adversarial.py` | Malformed/hostile raw-socket battery (23 checks) against an isolated agent copy on :8871 with kill/power disabled — garbage lines, HTTP/0.9, oversized URIs, chunked + duplicate-Content-Length smuggling (conflicting duplicates refused, identical accepted), TE-on-GET, stalled bodies, unread-body keep-alive desync (401/GET pending body, bad Content-Length), junk floods. `PULSE_ADV_AGENT=<path>` runs it against another agent.py (red/green) |
| `test_adversarial2.py` | JSON-body + header/parser edge-case battery (26 checks) against an isolated agent copy on :8874 with kill/power disabled — deeply nested JSON (RecursionError under MAX_BODY → uniform 400 + keep-alive valid), object nesting over the cap → 413, invalid UTF-8, trailing garbage, top-level arrays, NaN/Infinity, lowercase + OWS-padded token headers, absolute-form URIs (no route/auth bypass), nul-byte/BOM/LF-only/double-space request lines, duplicate/missing Host, 60 KB header values, 300 headers (clean 431), TLS-ClientHello garbage, Expect: 100-continue, HTTP/1.0 close semantics, CL:0 pipelining, keep-alive burst after abuse. Asserts zero handler errors in agent.log AND zero tracebacks on stderr. `PULSE_ADV2_AGENT=<path>` runs it against another agent.py (red/green) |
| `test_adversarial3.py` | URL/path-semantics + verb/protocol-edge + slow-client battery (28 checks) against an isolated agent copy on :8877 with kill/power disabled — query-string token never authenticates, unauth unknown paths answer 401 not 404 (route existence never leaks), traversal/percent-encoding/case/unicode paths → uniform 404 with zero token/config leak, 70 KB request line → stdlib 414, 60 KB query ignored, verb sweep + lowercase verb → 501, HTTP/0.9 body-only GET / 400 non-GET, Expect: 100-continue interim, pipelined pair, HTTP/2.0 → 505, bad version/4-word lines → 400, non-ASCII/empty/OWS-only token headers → 401, 12 silent sockets → handler threads reaped after the idle timeout with the server still answering, partial-header sockets closed, 400/401/404/413 all JSON with matching Content-Length, global no-leak sweep over every response. **No agent changes needed** — pinned existing behavior; red/green-proven vs a MAX_BODY mutant (fails exactly the two 413 checks). `PULSE_ADV3_AGENT=<path>` runs it against another agent.py |
| `test_verb_framing.py` | Verb-framing battery (13 checks) against an isolated agent copy on :8889 with kill/power disabled — unsupported verbs (anything not GET/POST) must NEVER desync a keep-alive connection: PUT with an announced body (Content-Length / chunked / ambiguous duplicate / unparseable CL) + pipelined follow-up → exactly ONE 501 (stdlib HTML + `Connection: close`) then EOF, the pipelined bytes never parsed; arbitrary verb (FOO) identical; named sweep PUT/DELETE/PATCH/OPTIONS/TRACE/CONNECT/HEAD all 501+close+EOF; body-less PUT + pipelined GET → only the 501 answered (send_error closes unconditionally); 501 shape pinned as stdlib HTML/text-html (a switch to JSON must force a PROTOCOL.md update); zero token leak; instance healthy afterwards. NOTE: answers are frame-split via Content-Length, NOT line-scanned — a JSON-bodied answer without trailing newline glues the next status line onto one segment (a naive line scan produced false passes during red/green). `PULSE_VERB_AGENT=<path>` runs it against another agent.py (red/green-verified vs a naive do_PUT JSON-501 mutant: fails exactly the 8 framing/shape checks — desync evidence `HELLOGET` / `400 ('0')` visible in FAIL details — sanity checks stay green) |
| `test_wire_shapes.py` | Wire-shape contract battery (26 checks) against an isolated instance (:8875, kill/power enabled): pins the EXACT response-body key sets the Swift app draft decodes — SnapshotDTO + every nested DTO (incl. nullable cpu temperature/clockSpeed, gpu object-or-null, 100-process cap + per-item ProcessDTO keys), HealthResp, kill success `{ok, killed:{pid,name}}` pinned STRICTLY, power cancel-with-nothing-pending → HTTP 200 ok:false with NO delaySeconds, idempotent second cancel, AgentErrorDTO on 404/400. Exists because the 2026-12-12 live reconcile found two real app-draft decode bugs; any agent-side field add/rename must fail here and force a draft update. Kills only self-spawned dummies; power = cancel only. `--agent <path>` (red/green-verified: extra-killed-field mutant fails exactly the strict-key check; delaySeconds-on-ok:false mutant fails exactly the two power-shape checks) |
| `test_supervisor.py` | Supervisor regression: graceful-stop paths (fast) + crash→restart-with-backoff chain (`--restart`, ~22 s). Never touches the live agent on :8770 |
| `test_view_page.py` | Browser page and its view-only key (59 checks) on isolated instances (:8881, :8882): what the key opens, that it can't end programs, use power or make links, renewing, the command line, and `webViewer: false`. CI runs it on Windows |
| `test_gpus.py` | AMD, Intel and multi-GPU readings: usage, memory, temperature and order, with stand-ins for Windows' counters. On Windows it also checks the real calls and constants (no particular GPU needed); CI runs it there |
| `test_alerts.py` | Smart Alert events (37 checks): when a long GPU or CPU job counts as finished, the limits for heat, memory, CPU and disk, unexpected restarts, repeats, and what waits for the relay. Made-up samples: no server, no sleeping |
| `test_relay.py` | Relay transport battery on isolated instances (:8793 + a stdlib fake relay on :8794): relayEnabled=false sends zero relay traffic and writes no secret; enabled registers once, sends X-Agent-Id + bearer, replays frames through the real handler (snapshot 200, bad/missing token 401, kill policy 403/400, kill 200 + AUDIT, unknown path 404), reconnects after the relay drops, logs state changes with no secret. `--agent <path>` runs it against another agent.py |
| `test_pairing_store.py` | Unit tests for `paired_devices.json` (SHA-256-only storage, atomic writes, constant-time token match, `lastUsedAt` flush throttling, revoke, and `Handler._authorized` integration) |
| `test_pairing_session.py` | Fake-clock unit tests for 120 s one-shot 4-digit PIN lifecycle, 4-wrong/401 + 5th/429 60 s cooldown, concurrency, and no-PIN logging |
| `test_pairing_endpoints.py` | Ephemeral-port HTTP battery for `GET /pair/discover`, `POST /pair`, loopback `POST /pair/start`, `GET /pair/devices`, `POST /pair/revoke`, relay 403 guard, framing/JSON errors, inline relay mint, and `--pair` CLI |

## Safety rules baked in

- Token auth (constant-time compare) on everything except `/health`, the browser page, and LAN-only `/pair/discover` + `/pair`. Paired client tokens are stored only as SHA-256 hashes in `paired_devices.json` and can be revoked individually.
- The browser page's link has its own key, which reads and does nothing else.
- Kill denylist: critical Windows processes can never be killed via the API.
- Kill supervision-chain guard: the agent's parent / `supervise_agent.py`
  processes are always refused (403, audited).
- Power actions are audited; tests only ever use `cancel`.
- The agent refuses to kill itself.
- LAN/home-network only — never port-forward this port.

## Tailscale (optional, future)

Your iPhone is already a Tailscale peer, and the agent also binds the Tailscale
IP — so once the firewall rule exists, connecting from the phone over Tailscale
(outside the LAN) may work without extra setup. Not tested; ask the agent.