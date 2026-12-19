# iOS pairing, reconfigure and device removal

Date: 2026-12-19. Status: implemented; checked on hardware with the 0.1.11.0 pre-release (2026-12-19), released in
0.1.11.1.

## Goal

- **Pair with the iOS DEVIsmart app.** Today pairing with a code works with the Android app only;
  iPhone users can only import a `devi_config.json`.
- **Reconfigure** an existing house: pair it again with a code, keeping its key, to refresh the
  list of thermostats (a thermostat added in the app, a renamed house).
- **Remove** a thermostat that is no longer in the house from Home Assistant.

Houses already set up are not affected: same key, same entities and ids, no migration, nothing to
do.

## Sources

- Upstream infestdead/devireg-ha `4fe0086` (iOS pairing) and `92c8bd0` ("No answer from the app"),
  themselves ported from soundvibe/ha-danfoss PR #45 (Java add-on for Danfoss Icon, Apache-2.0,
  `danfoss-addon/LICENSE`). This fork's `sdg/` has diverged from upstream (hardening, servers found
  by DNS, the add-on import), so the change is rewritten in this fork's style, not applied as a
  diff. Commits name the upstream commits and soundvibe/ha-danfoss; files that take its design get
  an attribution line.
- Not taken from upstream `4fe0086`: its decoding of the incoming call drops this fork's type
  checks (`bytes(int)` allocates that many bytes), and its wait for the app's call can run up to
  15 s past the 60 s limit.
- soundvibe/ha-danfoss has no re-pairing, no device removal, and a grid client this fork already
  does better (backoff, pings, DNS). Only its pairing and two size checks are taken.

## Why iOS pairing fails today

After the code is accepted (`grid.pair_remote`), Home Assistant has the phone's key and must get
the house from the app, over `dominion-configuration-1.0`:

- the Android app waits for Home Assistant to call it (what the fork does now);
- the iOS app calls Home Assistant instead. The grid forwards that call only if Home Assistant
  registered the phone as a known peer (`MSG_PAIRINGS`, 22). The fork does not register it and
  ignores incoming calls (`MSG_INCOMING_CALL`, 12).

## Grid: registering the phone and incoming calls (`sdg/grid.py`)

- **`MSG_PAIRINGS` (22)**: message type byte, then protobuf. Field 1 is a per-connection sequence
  number (uint32, from 0); field 2, repeated, each paired peer's raw 32-byte id (not hex). The whole
  list is sent each time. Sent in `pair_remote` once the pairing tunnel is ready, before the code.
  The grid's reply (21) is logged at debug.
- **Incoming call (12)**: `{1 id, 2 peer {3 peer id (hex string), 4 endpoint {1 host, 2 port},
  5 tunnel id}, 3 protocol}`. Decoded with this fork's checks: every field type-checked, a call with
  no valid id is dropped without an answer.
- **Reply (13)**: `{1 id, 2 result}`, 1 = accept, 0 = refuse.
- **During a pairing** (an explicit "accepting calls" window on the grid connection):
  - calls are queued, at most 4; the decision and the queueing happen together;
  - a call is accepted only from the paired phone on `dominion-configuration-1.0`; any other call,
    or one arriving with the queue full, is refused;
  - when the window closes, calls still queued are refused, so the app gets an answer instead of a
    timeout.
- **Outside a pairing**: incoming calls stay ignored and logged, as today. Nothing changes for the
  houses' connections.

## Tunnel: the server side (`sdg/tunnel.py`)

`Tunnel.accept(host, port, tunnel_id, our keys, timeout)` does the CurveCP handshake as the server,
on the relay given in the call:

- forward request as for an outgoing tunnel (HOLD ignored);
- TELL optional; we answer WELC with our long-term public key;
- HELO: at least 32 + 8 + 80 bytes, opened with the client's short-term key and our long-term key;
- COOK: 16-byte random nonce, box("CurveCPK", our short-term public key + a random 96-byte cookie).
  The cookie stays in memory (no minute key) and is compared in constant time when VOCH arrives;
- VOCH: at least 216 bytes; the vouch must open with the client's long-term key and contain the
  short-term key from HELO; trailing data ignored;
- **REDY carries a single zero byte: the iOS app drops the call when REDY is empty**;
- one server nonce counter, from 0, for REDY and MESG; the client's nonces must strictly increase
  from HELO through VOCH to every MESG (a replayed message is rejected);
- once open, it behaves like an outgoing tunnel (`send`, `receive`, `close`).
- The client's long-term key (authenticated by VOCH) must be the paired phone's; both keys are
  logged at debug, so a mismatch can be diagnosed (upstream `c27a63a` saw the iOS app present
  another key on *our* call to it).
- `Tunnel.send` refuses a message too big for one frame (over 65,501 bytes) with a clear error
  (today an `OverflowError`).

## Getting the house (`fetch_house_config`)

- Two attempts run together, **with a strict 60 s overall limit**:
  - our call to the phone (the Android way), with its existing retries;
  - the phone's call to us (the iOS way): wait up to 30 s for an accepted call, then
    `Tunnel.accept`.
- On both tunnels **we send the request** (`phoneName`, `phonePublicKey`, `chunkedMessage`) and read
  the chunked reply: the phone never sends the house unasked.
- The first success wins; the other attempt is cancelled and its tunnel closed. Each accepted call
  gets a fresh tunnel, so a failed one does not block the next.
- If both fail, the error of our own call is raised. If the app never answered either way, a new
  `PeerSilent` error ("No answer from the app") maps to `app_refused`, like the app closing the
  connection; its message already says what to do ("The app did not send the house. Make sure the
  DEVIsmart app is open on the Share house screen and try again with a new code.").
- **Chunked reply hardening**: the declared total is capped at 1 MiB and must be above 0; a reply
  cut short is an error. Bytes past the declared total are ignored, as before (the code review of
  0.1.11.1 put this back: refusing them could break pairing with an app that pads its last chunk).

## Reconfigure (`config_flow.py`)

- Home Assistant's standard **Reconfigure** (⋮ on the entry), `async_step_reconfigure`.
- Form: the code from the app, and the name Home Assistant shows in the app (default "Home
  Assistant", as when pairing).
- Pairs with **the entry's key**, not a new one, through the same path as pairing (iOS and Android).
- **The house's connection is stopped during the pairing** (also a house waiting to retry its
  setup, which would otherwise connect mid-pairing): with the same key, two grid connections
  would share one identity, and the iPhone's call or the registration could reach the other one.
  The thermostats are unavailable for under a minute. The connection is started again afterwards,
  whether the pairing succeeded or failed.
- Checks once the house is received:
  - at least one thermostat in common with the entry, else abort `wrong_house`;
  - no thermostat already in *another* entry, else abort `already_configured`.
- Then the entry's thermostat list and house name are replaced and the entry reloads. Its title
  follows the new house name, unless the user renamed the entry.
- A new thermostat appears with its entities; one no longer in the house stays, unavailable (see
  below).
- Errors as for pairing (invalid code, app refused / did not answer, cannot connect, no
  thermostats), translated.

## Removing a thermostat

- `async_remove_config_entry_device`: the device page's **Delete** is allowed for a thermostat that
  is no longer in the entry's list, and refused for one still in it (it would come back at the next
  reload).
- Works for houses set up today too.

## Tests (fake SDG)

- Pairing the iOS way (the phone calls us) and the Android way (we call the phone); the race: the
  first success wins, the other is closed.
- `MSG_PAIRINGS` bytes: sequence number, raw peer ids.
- Incoming calls: accepted from the phone on the configuration protocol; refused from another peer
  or on another protocol; refused when the queue is full; queued calls refused when the window
  closes; ignored outside pairing; a call with no valid id dropped.
- Server handshake: success; HELO not for our key; wrong cookie; vouch not matching; a key other
  than the phone's; a replayed MESG; REDY carries one zero byte.
- The 60 s limit holds when the app never calls; `PeerSilent` maps to `app_refused`.
- Chunked reply: too big, zero, cut short; bytes past the total ignored.
- `Tunnel.send` over 65,501 bytes.
- Reconfigure: keeps the key, replaces the rooms and house name, keeps a renamed title, reloads; the
  connection is stopped then started again, also on failure; `wrong_house`; `already_configured`.
- Device removal: allowed for a thermostat gone from the list, refused for one in it.

## Hardware checks

With the 0.1.11.0 pre-release and the user's iPhone; they go into `ESSAI.md` as a new section.

1. Reconfigure with a code from the iOS app: the house arrives (the iOS way, seen in the debug
   log), the seven thermostats are unchanged.
2. In the app, a thermostat's list of users shows no second "Home Assistant".
3. Entities, history and automations are intact after the reload; the thermostats were unavailable
   for under a minute.

Results (2026-12-19, iPhone, Reconfigure of the house paired by the Java add-on as `ha-user`):

- the house arrived over the app's call (the iOS way) under a second after the code was accepted;
  the caller's key was the paired phone's;
- no second user: the thermostats' pairing table (`MDG_PAIRING_n_*`) still has 3 entries, the
  Home Assistant key in the same slot with the same name, and `MDG_PAIRING_COUNT` is still 3;
- entities, history and automations intact; six thermostats back within 20 s, the Bureau after
  about a minute (the grid refused it twice first), so the README and the form say "about a minute";
- a wrong code gives "code refused" and the house comes back by itself.

Added after the checks: the debug log of these messages showed the saved Wi-Fi key and the pairings
in clear. Payloads of the WIFI and MDG codes the fork does not decode are now hidden in debug logs
(`dominion.loggable`); the diagnostics were not affected (they only carry decoded values).

## Documentation

- README: pairing works with the Android and iOS apps; Reconfigure (when and how); deleting a
  thermostat gone from the house.
- `docs/PROTOCOL.md`: `MSG_PAIRINGS` (22) and its reply (21), the incoming call (12) and its reply
  (13), the server handshake and the one-byte REDY.
- Translations (English, French): the reconfigure step, `wrong_house`.
- Version 0.1.11.0 (pre-release), then 0.1.11.1.
