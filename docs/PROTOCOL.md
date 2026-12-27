# DEVIreg Smart protocol reference

A self-contained description of how this integration talks to Danfoss DEVIreg Smart thermostats,
so that the protocol does not have to be reverse engineered again. It gathers what the original
reverse engineering found (see [Sources](#11-sources)), what the official SecureDeviceGrid library
documents, and what was observed on seven real thermostats (firmware 1.0.127, November–December 2026).

Legend: **[ref]** = from the reference implementations or official docs, **[obs]** = observed on
hardware, **[fork]** = a choice of this integration. Code pointers are to `custom_components/devireg/`.

Contents:
1. Overview
2. Transport: SDG framing and CurveCP handshake
3. Relay forwarding (peer tunnels)
4. Grid control messages
5. Pairing with a one-time code
6. House configuration from the phone
7. Thermostat protocol (Dominion)
8. Code table
9. Limits and behaviour
10. Things never to do
11. Sources

## 1. Overview

DEVIreg Smart has no local API. The thermostats, the DEVIsmart app and this integration all connect
**out** to Trifork's SecureDeviceGrid (SDG, also called MDG) cloud, run for Danfoss:

```
 Home Assistant ──TCP 443──► grid server (control: calls, pings)
        │
        └──TCP──► relay server ◄──TCP── thermostat      (one end-to-end encrypted tunnel per thermostat)
```

- Every party (client, phone, thermostat, grid server) has a long-term Curve25519 key pair. A
  party's **peer ID** is its 32-byte public key, written as 64 hex characters.
- A client keeps **one grid connection** and opens **one tunnel per thermostat**, through a relay the
  grid designates. Tunnels are separate TCP connections: they survive a grid disconnection.
- A thermostat only accepts peers it is **paired** with. Pairing is done once, with a one-time code
  (OTP) from the app ("Share house"); the paired key is then the client's identity.
- Software layers: `sdg/tunnel.py` (framing, handshake, encryption), `sdg/grid.py` (grid control,
  pairing, house configuration), `dominion.py` (thermostat messages), `api.py` (house and thermostat
  model, reconnection).

## 2. Transport: SDG framing and CurveCP handshake

The transport is a CurveCP variant with its own packet format, used both to the grid and through
relays (`sdg/tunnel.py`). **[ref]**

### Framing

Every frame on TCP is `size (2 bytes, big-endian) ‖ content`. Encrypted packets have the content
`magic F0 9F 90 9F ‖ command (4 ASCII bytes) ‖ payload`. The few unencrypted relay messages (section 3)
have the content `type (1 byte) ‖ protobuf`.

### Handshake

All boxes are NaCl `crypto_box` (Curve25519, XSalsa20, Poly1305). Nonces are 24 bytes: a 16-byte
ASCII prefix plus an 8-byte big-endian counter, or an 8-byte prefix plus 16 bytes.

| Step | Command | Payload |
|---|---|---|
| client → server | `TELL` | empty: asks for the server's long-term public key |
| server → client | `WELC` | server long-term public key (32) |
| client → server | `HELO` | client short-term public key (32) ‖ nonce counter (8) ‖ box of 64 zero bytes, nonce `CurveCP-client-H`+counter, from client short-term key to server long-term key (80) |
| server → client | `COOK` | nonce (16) ‖ box, nonce `CurveCPK`+nonce, server long-term → client short-term, containing server short-term public key (32) ‖ cookie (96) |
| client → server | `VOCH` | cookie (96) ‖ nonce counter (8) ‖ box, nonce `CurveCP-client-I`+counter, with the short-term shared key, containing: client long-term public key (32) ‖ inner nonce (16) ‖ inner box (48) ‖ certificate |
| server → client | `REDY` | nonce (8) ‖ box, nonce `CurveCP-server-R`+nonce: a peer's license certificate, ignored |
| both | `MESG` | nonce (8) ‖ box, nonce `CurveCP-client-M` / `CurveCP-server-M`, containing `length (2, big-endian) ‖ data` |

- The **inner box** of `VOCH` proves the long-term key: it contains the client short-term public key,
  boxed from the client long-term key to the server long-term key, nonce `CurveCPV` + 16 random bytes.
- The short-term shared key (`crypto_box_beforenm(server short-term, client short-term secret)`) is the
  **session key**; pairing uses it (section 5).
- The client nonce counter starts at 0 and is shared by `HELO`, `VOCH` and every client `MESG`.
- **Certificate** (license key) at the end of the `VOCH` box: towards the **grid**, `01` (present) ‖
  `0B "certificate\0"` ‖ `80` ‖ 128 zero bytes, an empty license, as the original library sends it;
  towards a **peer**, a single `00`. The grid also accepts `VOCH` without it.
- The **grid server's** key received in `WELC` is not checked by OpenSDG nor by this fork (peer keys are,
  by this fork only: section 3). The official library is
  configured with *trusted server keys* and pins them. Thermostat tunnels are still authenticated
  end to end by the thermostat's own key (section 3). **[ref][fork]**

**Accepting a call (server side)** **[ref][fork]** (`Tunnel.accept`, from soundvibe/ha-danfoss):
after the forwarding request on the relay given in the call, the roles swap. `TELL` is optional and
answered with `WELC` (our long-term key). `COOK` carries a random 96-byte cookie, checked when
`VOCH` comes back. The vouch must be for the `HELO` short-term key; the caller's long-term key in it
is authenticated. **`REDY` must hold one zero byte: the iOS app drops the call when it is empty.**
The caller's nonces must strictly increase from `HELO` to every `MESG`; ours count from 0 over
`REDY` and `MESG`, with the `server` prefixes.

## 3. Relay forwarding (peer tunnels)

To reach a peer, the client asks the grid (`MSG_CALL_REMOTE`, section 4). The grid answers with a
relay `host:port` and a **tunnel ID**. The client then connects to the relay and, **before** the
handshake, sends one unencrypted message: **[ref]**

| Type | Name | Protobuf fields |
|---|---|---|
| 0 | `FORWARD_REMOTE` (client →) | 1 magic `fixed32 F09D8C95`, 2 protocol major `1`, 3 minor `0`, 4 tunnel ID (bytes), 5 signature `"Mdg-NaCl/binary"` |
| 1 | `FORWARD_HOLD` (→ client) | none; sometimes sent before the reply; ignore it |
| 2 | `FORWARD_REPLY` (→ client) | 1 signature, must be `"Mdg-NaCl/binary"` |
| 3 | `FORWARD_ERROR` (→ client) | 1 code: 1 server error, 2 syntax error, 3 bad token, 4 **peer timeout**, 5 bad version. Code 4 is seen when the peer is offline or already has two connections **[obs]** (not in the references) |

After `FORWARD_REPLY` the normal handshake (`TELL` …) runs end to end with the peer: `WELC` carries the
**peer's** long-term key. This fork checks it equals the peer ID it asked for, so a relay cannot hand it
another endpoint; OpenSDG does not. **[fork]** The phone's configuration tunnel is the exception: the
phone does not present the key it paired with (upstream issue #1), so it is not checked there.

Protocol names used in calls: `dominion-1.0` (thermostat), `dominion-configuration-1.0` (phone, house
configuration), `wifi-bootstrap` (local commissioning by the app, section 9).

## 4. Grid control messages

Inside `MESG` packets on the grid connection, each message is `type (1 byte) ‖ protobuf` (proto2).
**[ref]** (`library/control_protocol.proto` in OpenSDG)

| Type | Name | Direction | Fields |
|---|---|---|---|
| 1 | `PROTOCOL_VERSION` | both | 1 magic `fixed32 F09D8CA8`, 2 major `1`, 3 minor `0`, 4 repeated properties `{1 key, 2 value}` (optional client metadata) |
| 4 | `PING` | client → | 1 sequence, 2 last round trip in ms (absent on the first ping) |
| 5 | `PONG` | → client | 1 sequence |
| 10 | `CALL_REMOTE` | client → | 1 request ID, 2 peer ID (64 hex characters), 3 protocol name |
| 11 | `REMOTE_REPLY` | → client | 1 request ID, 2 result (0 OK, 1 refused), 3 peer info `{3 peer ID, 4 server {1 host, 2 port}, 5 tunnel ID}` |
| 12 | `INCOMING_CALL` | → client | 1 call ID, 2 peer info {3 peer ID (hex), 4 server {1 host, 2 port}, 5 tunnel ID}, 3 protocol |
| 13 | `INCOMING_CALL_REPLY` | client → | 1 call ID, 2 result (1 accept, 0 refuse) |
| 21 | `PAIRINGS_REPLY` | → client | 1 sequence (confirms the list) |
| 22 | `PAIRINGS` | client → | 1 sequence (per connection, from 0), 2 repeated peer ID (32 raw bytes, not hex): the peers that may call us; the whole list each time |
| 32 | `PAIR_REMOTE` | client → | 1 request ID, 2 server part of the OTP |
| 33 | `PAIR_REMOTE_REPLY` | → client | as `REMOTE_REPLY` |

The official library also knows these types, found by decompiling its Android build (`libmdglib.so`,
2026-12-24). This fork neither sends nor handles them, and their fields were not all decoded:

| Type | Purpose | Direction |
|---|---|---|
| 2 | disconnect | → client |
| 3 | redirect to another server: host, port, delay | → client |
| 30 | pairing | client → |
| 31 | token for a local pairing | → client |
| 53 | batch of secure log entries; never answered | client → |
| 80 | invoke a service | client → |
| 83 | register a push notification token | client → |

Session:
1. Handshake, then the client sends `PROTOCOL_VERSION`; the server answers with its own, which
   must have the same magic and version 1.0.
2. The client sends the first `PING` as soon as the server's version is accepted; OpenSDG and this fork
   count the connection as up at the first `PONG` (the Java port already at the server's version).
3. `PING` every 30 s, mandatory or the server drops the connection. The original library ignores
   stray `PONG`s whose sequence is not the last one sent.

Behaviour of this fork **[fork]** (`sdg/grid.py`), stricter than the references:
- A missing `PONG` 20 s after a `PING`, a failed `PING`, or a `CALL_REMOTE` with no answer at all
  closes the grid; the next tunnel opens a new one. Neither OpenSDG nor the Java port detect a dead
  grid; a half-open TCP connection could otherwise last until the operating system gives up on it
  (typically many minutes; not measured).
- A refusal (`result 1`, "code 1") keeps the grid: it means the peer is not on the grid right now
  (a thermostat reconnecting its own link). **[obs]** Refusals clear by themselves within 10 to 90 s.
- Garbled `PONG` or `INCOMING_CALL`: ignored, grid kept (as OpenSDG). A garbled call reply cannot be
  matched to its call: the grid is closed, failing pending calls at once.
- `INCOMING_CALL`: outside pairing, ignored without a reply (like the Java port; OpenSDG refuses
  with `result 0`) and recorded for pairing diagnostics. While pairing, up to four calls are queued;
  the paired phone's call on `dominion-configuration-1.0` is accepted, any other refused, and so are
  calls beyond four and those still queued when pairing ends. **[fork]** (from soundvibe/ha-danfoss)
- The grid forwards a call only from a peer the client listed with `PAIRINGS` (22). **[ref]**
  (soundvibe/ha-danfoss, iOS pairing)

**Grid servers.** The original libraries have four addresses; Danfoss runs eight (2026-11):
`77.66.11.90`, `77.66.11.92`, `77.66.7.41`, `77.66.7.42`, `5.179.92.171`, `5.179.92.172`,
`5.179.92.180`, `5.179.92.182`, port 443. The DNS name `mdg-danfoss.hosted.trifork.com` (IPv4) is the
source of truth; the fork merges its answer with the built-in list and shuffles the order. **[obs][fork]**
The same addresses also serve as relays (section 3), so blocking one in a firewall can cut tunnels
too **[obs]**. The official library first tries the last server that accepted its login (decompiled
library).

## 5. Pairing with a one-time code

The app shows an OTP of at least 7 digits (non-digits are dropped; OpenSDG and this fork also reject 32
digits or more, the official `MAX_OTP_BYTES`). The **last 3 digits** never leave
the client (local part); the rest (at least 4 digits) goes to the grid. **[ref]** (official API:
`LOCAL_PART_OTP_LEN 3`, `SERVER_PART_OTP_MIN_LEN 4`)

1. `PAIR_REMOTE` with the server part; the reply designates a relay and tunnel, opened as in section 3.
2. The phone sends, inside the tunnel, `03 ‖ X (32) ‖ nonce (32) ‖ Y (32)` (pairing challenge).
3. The client computes, with `otp` = all digits as ASCII, `my_key` / `peer_key` = long-term public
   keys, `session_key` = the tunnel's short-term shared key (section 2):

   ```
   digest     = SHA-512(otp ‖ my_key ‖ peer_key)
   key        = SHA-512(digest ‖ nonce)
   unmasked   = XSalsa20-XOR(Y, nonce[0:24], key[0:32])
   p1         = X25519(unmasked, X25519-base(session_key))
   rnd        = 32 random bytes
   response_X = X25519(rnd, p1)
   shared     = X25519(rnd, X)
   response_Y = SHA-512(SHA-512(X) ‖ shared)[0:32]
   expected   = SHA-512(SHA-512(response_X) ‖ shared)[0:32]
   ```
4. The client sends `04 ‖ response_X ‖ response_Y`. The phone answers `05 ‖ result (32)`, which must
   equal `expected`. The phone's peer ID is the key the tunnel presented.
5. The tunnel is closed. A wrong or expired code shows up as a refusal or a timeout.

Pairing uses one of the thermostats' **10 sharing slots**. The official library limits a pairing
window to 120 s. Reconfigure pairs again with the same key (whether that takes another slot is not
known yet).

## 6. House configuration from the phone

Right after pairing, the client calls the phone with `dominion-configuration-1.0` (`sdg/grid.py`,
`fetch_house_config`): **[ref][obs]**

- Request: compact JSON `{"phoneName": <name shown in the app>, "phonePublicKey": <client peer ID>,
  "chunkedMessage": true}`.
- Response: the first message starts with 4 zero bytes and the total length (4 bytes, little-endian),
  then the JSON follows in as many messages as needed. Without that prefix the message is the whole JSON.
- JSON: `houseName`, and `rooms[]` with `peerId` (thermostat, hex) and `roomName`, among other fields.
- The Android app waits for the client's call, and often refuses the first one (code 1) or hangs
  up: the fork retries (upstream issue #2). The iOS app hangs up and **calls the client** instead,
  on `dominion-configuration-1.0`, about 20 ms after the pairing result, which the grid forwards
  only because the client registered the phone with `PAIRINGS` (22) before the challenge. The
  client sends the same request on that call. **[ref][fork]** (soundvibe/ha-danfoss; upstream
  `4fe0086`) **[obs]** 2026-12-19: the iOS app called back about 10 ms after the pairing result
  and the house arrived over its call in under a second, from the paired phone's key.
- Pairing again with a key already paired (Reconfigure) adds no user: the thermostats keep the key
  in its slot, under its old name, and `MDG_PAIRING_COUNT` does not change. **[obs]** 2026-12-19
- Both ways run at once, the first to deliver the house wins, within 60 s in total; the app's call
  must come within 30 s and from the paired phone's key. The announced size is capped at 1 MiB; a
  reply is read up to its announced size, bytes after it are ignored. **[fork]**

The Devismart MQTT add-on stores the same identity in `devi_config.json` (`privateKey`, `peerId`,
`rooms[].devicePeerID`); the fork can import it instead of pairing again.

## 7. Thermostat protocol (Dominion)

Inside a `dominion-1.0` tunnel each `MESG` carries one or more **packets** (`dominion.py`). **[ref][obs]**

### Packets

```
received:  class (1) ‖ code (2, little-endian) ‖ length (1) ‖ payload
sent:      operation (1: 00 write, 01 read) ‖ class ‖ code ‖ length ‖ payload
read:      01 ‖ class ‖ code ‖ 00
```

- Several packets can share one message, in both directions; the app and this fork send a mode
  change, or a write followed by reads, in one message. The thermostat answers a read with the value.
- **The very first message of a tunnel starts with one garbage byte**, to drop (a firmware buffering
  quirk the app also works around). Only for `dominion-1.0`, only once per connection.
- Message classes: 0 `DEVICEGLOBAL`, 1 `TESTANDPRODUCTION`, 2 `WIFI`, 3 `MDG`, 4 `SOFTWAREUPDATE`,
  5 `DOMINION_SYSTEM`, 6 `DOMINION_HEATING`, 7 `DOMINION_SCHEDULER`, 8 `DOMINION_LOGS`. A code belongs
  to one class (the binding calls the class "kinda redundant"); send the right one. Whether the
  thermostat rejects a wrong class is not known. `dominion.message_class` gives the class of every
  named code, from `CODE_INFO` or, for codes not decoded, `_CLASS_ONLY`; a code in neither raises
  instead of being sent with a guessed class.

### Data types (little-endian)

| Type | Encoding |
|---|---|
| byte, bool | 1 byte (bool: 0 / non-zero) |
| short | signed 16 bits |
| int | 32 bits |
| decimal | signed 16 bits / 100 (two decimals); `0x8000` = no value (missing sensor) |
| version | 16 bits: major = high byte, minor = low byte; firmware shown as `major.minor.build` with `GLOBAL_SOFTWAREBUILDREVISION` |
| string, byte[] | length (1) ‖ data, in a **fixed-size field** padded with zeros; a never-set string may be all zeros |
| datetime | 6 bytes, **UTC**: second, minute, hour (& 63), day \| (weekday << 5, Monday = 1 … Sunday = 7), month, year − 2000 |
| interval | an array of 15 bytes: length `0E` ‖ valid flag (1) ‖ start datetime (6) ‖ valid flag (1) ‖ end datetime (6), as the binding's table says (15 bytes). Thermostats send the length byte and store what is written as is: a write without it reads back shifted by one byte (0.1.9.0 did that). The valid flag is 1; a date with flag 0 is ignored. Vacation dates are the thermostat's local time, not UTC |
| wizard info | array: length `06` ‖ sensor type ‖ regulation type ‖ floor type ‖ room type ‖ output power / 25 W (255 = external relay) ‖ unknown (always 1) |

Example **[obs]**: `SYSTEM_TIME` payload `10 22 17 41 0C 1A` = Tuesday 2026-12-01 23:34:16 UTC.

### State and commands

`SCHEDULER_CONTROL_INFO` (read) is the current state; `SCHEDULER_CONTROL_MODE` (write) is a command.

| State | Meaning | | Command | Effect |
|---|---|---|---|---|
| 0 | configuring | | 0 | weekly schedule on |
| 1 | manual | | 1 | weekly schedule off (manual) |
| 2 | at home (comfort period of the schedule) | | 2 | off on |
| 3 | away (economy period) | | 3 | off off |
| 4 | vacation | | 4 | frost protection (pause) on |
| 5 | fatal error | | 5 | frost protection off |
| 6 | pause (frost protection) | | 6 | temporary "at home" on |
| 7 | off | | 7 | temporary "at home" off |
| 8 | at home, temporary override | | | |

Changing mode (`api.py`, `mode_commands`) **[fork]**, like the app: preset None only ends the current
pause (command 5), vacation (`SCHEDULER_AWAY` with both dates invalid and
`SCHEDULER_AWAY_ISPLANNED = false`) or override (command 7), and turning on only leaves Off (command
3): the thermostat returns to its base mode by itself. An explicit mode first ends the current layer,
then sends the mode (manual 1, schedule 0, pause 4, off 2, vacation: `SCHEDULER_AWAY` cleared and
`SCHEDULER_AWAY_ISPLANNED = true`, which starts it now). A pause from an override is command 4
alone, as the app does: the override stays underneath (see below), so an explicit mode leaving a
pause on the schedule also sends command 7 after 5, as the app's "use the schedule" does. The
override ("comfort until the next period") is command 6 then `SETPOINT_TEMPORARY` = the comfort
setpoint, after command 0 if the base mode is manual. Presets are refused while off. In configuring
or fatal states, do not send mode commands.

**State after a command** **[obs]**: `SCHEDULER_CONTROL_INFO` read in the same message as the commands
is answered **before** they apply, with the old state. The thermostat then pushes each new state
(45–63 ms later through the cloud relay, 2026-12-11), including intermediate ones: leaving a pause
for manual (5, 1) gives 6 (the read-back), then 2 (the base mode, schedule), then 1. So the fork
waits (5 s at most) for the state of the requested mode before a mode change returns; preset None
and turning on wait for any state other than the one left.

What the app does **[obs]** (debug logs, December 2026):
- **Leaving pause or vacation**, it writes the end (command 5 alone, to the paused thermostats; or
  `SCHEDULER_AWAY` with both dates invalid and `SCHEDULER_AWAY_ISPLANNED = false`), and **the
  thermostat goes back by itself to the mode it was in before**: manual, pause, end of pause gives
  manual again (seen on 2026-12-09).
- **"Use the schedule" (Auto)**: commands 5, 7 and 0 to every thermostat of the zone (ends a pause and
  an override, then the schedule on), seen on 2026-12-11. Earlier notes took this for the end of a
  pause.
- **Pause from an override**: command 4 alone; the override stays underneath. Ending the pause (5)
  returns to the override (state 8, `NVM_SCHEDULER_MODE` `00 08 06 01`) if its schedule period is not
  over; if the period ended during the pause, the thermostat drops the override itself and follows
  the schedule (state 3 in economy, `00 03 06 01`). Seen on 2026-12-11.
- **Immediate vacation** ("Oui"): the same writes as this fork (period cleared, `ISPLANNED = true`); the
  thermostat then fills in a start itself, with no end. After the vacation is cancelled, the thermostat
  writes the past period back with `ISPLANNED = true`; the app does not show it. Seen again on
  2026-12-18: when `ISPLANNED` is still true as the cleared period arrives, the thermostat takes it for
  an immediate vacation for a few milliseconds (state 4, a start at the day's 00:00), then
  `ISPLANNED = false` ends it; it keeps that start, with `ISPLANNED = false`.
- **End of a planned vacation**: the thermostat returns to its schedule by itself but keeps the
  period with `ISPLANNED = true` **[obs, 2026-12-18]**; the app then says a vacation is under way
  until it is cancelled.
- **Planned vacation**: the period (start, end) then `ISPLANNED = true`. The hours the app writes are
  UTC, but **the thermostat reads them as its local time** [obs, 2026-12-17]: planned 11:00–12:00 in
  Paris, written 10:00–11:00, the seven thermostats went into vacation at 10:00:02–10:00:07 and back
  to their schedule at 11:00:02–11:00:07. Vacations planned in the app run early by the UTC offset
  (1 h in winter in France, 2 h in summer). The start the thermostat fills in itself for an immediate
  vacation is the day, at 00:00.
- **Dated vacations from this fork**: the same writes as the app's planned vacation, dates in Home
  Assistant's local time (0.1.9.2), so the thermostat acts at the time asked; the app then shows them
  late by the UTC offset. Remaining hardware checks: "Hardware checks" in
  `docs/superpowers/specs/2026-12-16-dated-vacations-design.md`.
- **Override** ("Chez vous ? Débuter la période de chauffage maintenant"): command 6 first, then
  `SETPOINT_TEMPORARY` = the comfort setpoint, in one message.
- **Scope**: the app sends overrides, pause and vacation to every thermostat of the house, whatever
  rooms are selected (the selection is ignored for the override); manual mode only to the rooms of
  the zone.
- **Weekly schedule edited in the app**: not pushed to other connections (no `SCHEDULER_WEEK` /
  `SCHEDULER_WEEK_2` change seen, 2026-12-11).

Setpoint of the current state: manual → `SETPOINT_MANUAL`, at home → `SETPOINT_COMFORT`, away →
`SETPOINT_ECONOMY`, vacation → `SETPOINT_AWAY`, pause → `SETPOINT_FROST_PROTECTION`, override →
`SETPOINT_TEMPORARY`. Setting a temperature while following the schedule:
- the app changes the setpoint of the current period (`SETPOINT_COMFORT` or `SETPOINT_ECONOMY`), for
  every day **[obs]**;
- this fork holds it until the next schedule period instead (an override) **[fork]**: command 6, then
  `SETPOINT_TEMPORARY`, in one message, in that order (see below). It refuses a temperature in pause,
  vacation and off, where it would change a durable setting.

**The thermostat's setpoint screen** **[obs]**: waking the screen and pressing again shows the setpoint;
leaving that screen **always saves the value shown** as an override (state 8), even if the knob was not
turned, even from the schedule. On a DEVIreg Touch (2026-12-23), the first press showed the measured
temperature and the second one the blinking setpoint, with the override reported at once. The value shown for an override only follows `SETPOINT_TEMPORARY` if
it was written while the thermostat was already in override. Written the other way round
(`SETPOINT_TEMPORARY`, then command 6), the screen shows the period setpoint, and merely looking at
it replaces the override with the period setpoint. After a setpoint written in override, the
thermostat pushes all its setpoints back, plus `NVM_SETPOINTS_CONF` (19 bytes).

**Base mode and `NVM_SCHEDULER_MODE`** **[obs]**: the weekly schedule on or off (commands 0 / 1) is a
durable base mode; override, vacation, pause and off are layers on top of it. `NVM_SCHEDULER_MODE`
(29260, 4 bytes) is a stored copy: base mode (0 schedule, 1 manual), state, previous state, unknown
(always 1 so far). Seen: `00 07 03 01` going off from the economy period, `00 03 07 01` back on,
`00 06 03 01` paused, `01 06 01 01` paused from manual, `01 01 06 01` back to manual, `00 06 08 01`
paused from an override, `00 08 06 01` back to it. It is written on
thermostat start, off and pause on and off, and pushed then and on every connection; not on a return
to the schedule (command 0) nor on schedule period changes, so a copy whose state is not the
current state is stale (one thermostat read "manual, after a pause" while following its schedule).
No other client decodes it.

Other values: alarm bit field (`SYSTEM_ALARM_INFO`): 1 sensor disconnected, 2 short-circuited,
4 overheat, 8 unrecoverable. Wizard: sensor type 0 Aube 10K, 1 Devi 15K, 2 Eberle 33K, 3 Ensto 47K,
4 Fenix 10K, 5 OJ 12K, 6 Raychem 10K, 7 Teplolux 6.8K, 8 WarmUp 12K; regulation 0 room, 1 floor,
2 room + floor; floor 0 tiles, 1 hardwood, 2 laminate, 3 carpet; room 0 bathroom, 1 kitchen, 2 living
room, 3 bedroom. Pairing types: 2 field test, 4 test, 6 DEVI app, 8 Danfoss app.

The regulated temperature is the floor reading for floor regulation, else the room reading. Energy is
not metered: as the app is reported to do (not in the references) **[fork]**, it is heater on-time
(`SYSTEM_RUNTIME_INFO_RELAY_ON_TIME`, seconds) × the installed heater power.

**Weekly schedule** (decoded and written by this fork since 0.1.10.0; the layout comes from another
client, `narolski/devismart`, and upstream `infestdead/devireg-ha`, and matches the house's schedules
read on 2026-12-18): up to 5 comfort periods per day, the rest of the day is economy. Each period is
2 bytes (start, end); `00 00` is an unused slot. A time byte has bit 7 set, the hour (0-24) in bits
0-4 and the quarter hour in bits 5-6 (`00` = :00, `01` = :15, `10` = :30, `11` = :45); `24:00` is
`0x98`. `SCHEDULER_WEEK` holds the first 2 periods of each day (7 x 4 bytes), `SCHEDULER_WEEK_2` the
other 3 (7 x 6 bytes), Monday first. Each is a byte array whose first byte is its length: `0x1C` (28)
then 28 bytes, and `0x2A` (42) then 42 bytes. Times are the thermostat's local time. The thermostat
does not push a change made in the app, so the fork polls both arrays every 5 minutes.

## 8. Code table

Generated from the openHAB binding's table (`DeviSmart.java`, commit `84dfea4`) and this fork's
`dominion.py`. Repeated families are folded into their first code, marked `…`: `MDG_PAIRING_n_*`
fields are at `base + 5 × n` for slots 0–9; `WIFI_SCAN_*_n` at `base + n`; the notification codes of
the slots are not regular (slot 0 = 30476 / 30477, slots 2–9 = 30478 … 30493 in pairs, slot 1 = 30494 /
30495). "Fork": *decoded* (with the type used), *written* (sent by an entity or a mode change; a code
can be both), *named* (known, not decoded), *ignored on receive*, or empty (unknown to the fork, logged
once at debug). Thermostats push their saved Wi-Fi networks with the key in clear (`WIFI_CONNECT_KEY`)
and their pairings: the debug log shows the header of the WIFI and MDG codes the fork does not decode,
not their payload ("[n bytes hidden]").

| Class | Code | Name | Binding notes (length, type, meaning) | Fork | Observed (2026-12) |
|---|---|---|---|---|---|
| DEVICEGLOBAL | 2 | GLOBAL_POWERCYCLECOUNTER | 1 byte ??? |  |  |
| DEVICEGLOBAL | 8 | GLOBAL_SOFTWAREBUILDREVISION | 2 short Build number. DeviSmart app shows SW version as major.minor.build. | decoded (short) |  |
| DEVICEGLOBAL | 16 | GLOBAL_NUMBEROFENDPOINTS | 1 byte ??? |  |  |
| DEVICEGLOBAL | 17 | GLOBAL_DIVISIONID | 1 byte ??? |  |  |
| DEVICEGLOBAL | 18 | GLOBAL_BRANDID | 1 byte Brand ID ? Were they going to sell the infrastructure to OEMs ? Used for pings by app |  |  |
| DEVICEGLOBAL | 19 | GLOBAL_PRODUCTID | 2 short Some product code? 0x1001 for my DEVIReg Smart |  |  |
| DEVICEGLOBAL | 20 | GLOBAL_COUNTRYISOCODE | 4 String ? Reads "00 " (with space) on device sold in Russia. Unused ? |  |  |
| DEVICEGLOBAL | 21 | GLOBAL_REVISION | 4 int ??? |  |  |
| DEVICEGLOBAL | 22 | GLOBAL_SERIALNUMBER | 4 int Device serial number | decoded (uint32) |  |
| DEVICEGLOBAL | 23 | GLOBAL_TEXTREVISION | 2 short ??? |  |  |
| DEVICEGLOBAL | 24 | GLOBAL_AVAILABLEENDPOINTS | 32 ? Unknown |  |  |
| DEVICEGLOBAL | 34 | GLOBAL_HARDWAREREVISION | 2 Version Hardware version | decoded (version) |  |
| DEVICEGLOBAL | 35 | GLOBAL_SOFTWAREREVISION | 2 Version software version | decoded (version) |  |
| DEVICEGLOBAL | 44 | GLOBAL_PRODUCTIONDATE | 6 DateTime Production date |  |  |
| TESTANDPRODUCTION | 1008 | TESTANDPRODUCTION_ERROR_CODE | 2 short Usage and values are unknown |  |  |
| TESTANDPRODUCTION | 4197 | TESTANDPRODUCTION_RESET_LEVEL | 1 byte ??? |  |  |
| TESTANDPRODUCTION | 29696 | TESTANDPRODUCTION_DEVICE_DESCRIPTION | 33 String ? Zeroes on my device. Unused ? |  |  |
| TESTANDPRODUCTION | 29698 | TESTANDPRODUCTION_SUPPLY_POWER | 1 byte ??? |  |  |
| TESTANDPRODUCTION | 29699 | TESTANDPRODUCTION_RESTARTSIMPLELINK | 1 byte ??? |  |  |
| TESTANDPRODUCTION | 29700 | TESTANDPRODUCTION_IS_RESTARTING_SIMPLELINK | 1 boolean ? "Operation in progress" indicator ? |  |  |
| TESTANDPRODUCTION | 29701 | TESTANDPRODUCTION_LED | 5 ? LED state ? |  |  |
| TESTANDPRODUCTION | 29702 | TESTANDPRODUCTION_PULLUPS | 1 byte State of internal MCU pullups ? For manufacturing ? |  |  |
| TESTANDPRODUCTION | 29703 | TESTANDPRODUCTION_RELAY | 1 byte Perhaps boolean on/off ? |  |  |
| TESTANDPRODUCTION | 29704 | TESTANDPRODUCTION_BUTTONS | 1 byte Buttons state ? Bit field ? |  |  |
| TESTANDPRODUCTION | 29705 | TESTANDPRODUCTION_UNCOMPENSATED_ROOM | 2 short Raw value from temperature sensor ? | named | pushed every ~20 s with room/floor |
| TESTANDPRODUCTION | 29706 | TESTANDPRODUCTION_TRANCEIVE | 1 byte ??? |  |  |
| WIFI | 1009 | WIFI_ERROR_CODE | 2 short Self-descriptive, but values are unknown | decoded (short) |  |
| WIFI | 29760 | WIFI_ROLE | 1 byte ??? |  |  |
| WIFI | 29761 | WIFI_RESET | 1 byte ??? |  |  |
| WIFI | 29762 | WIFI_OPERATIONAL_STATE | 1 byte ??? |  |  |
| WIFI | 29763 | WIFI_CHANNEL | 1 byte Current channel number ? |  |  |
| WIFI | 29767 | WIFI_SSID_AP | 33 String SSID to use for ad-hoc mode |  |  |
| WIFI | 29768 | WIFI_CONNECTED_SSID | 33 String Currently used SSID |  |  |
| WIFI | 29769 | WIFI_CONNECT_SSID | 33 String Currently used SSID. Difference from the above is unclear |  |  |
| WIFI | 29804 | WIFI_CONNECTED_STRENGTH | 2 short Signal strength in db | decoded (short) | pushed regularly (−45 to −54 dBm seen) |
| WIFI | 29770 | WIFI_CONNECT_KEY | 64 String Wi-fi network key to use |  |  |
| WIFI | 29771 | WIFI_CONNECT | 1 byte ??? |  |  |
| WIFI | 29773 | WIFI_NETWORK_PROCESSOR_POWER | 1 byte ??? |  |  |
| WIFI | 29775 | WIFI_MAX_LONG_SLEEP | 2 short ??? |  |  |
| WIFI | 29776 | WIFI_TX_POWER | 1 byte Power limit ? 0 on my device |  |  |
| WIFI | 29780 | WIFI_MDG_READY_FOR_RESTART | 1 boolean ? ??? |  |  |
| WIFI | 29781 | WIFI_NVM_READY_FOR_RESTART | 1 boolean ? NVM = Non Volatile Memory ? |  |  |
| WIFI | 29782… | WIFI_SCAN_SSID_n | 33 String Discovered wi-fi networks, up to 10 |  |  |
| WIFI | 29792… | WIFI_SCAN_STRENGTH_n | 1 byte Signal strength ? Units are unknown |  |  |
| WIFI | 29802 | WIFI_DISCONNECT_COUNT | 2 short Count of network outages ? For what period ? 0 on my device | decoded (count) |  |
| WIFI | 29803 | WIFI_SKIP_AP_MODE | 1 boolean ? ??? |  |  |
| WIFI | 29805 | WIFI_UPDATE_CONNECTED_STRENGTH | 1 byte Perhaps used as a command ? |  |  |
| MDG | 1010 | MDG_ERROR_CODE | 2 short Error code from MDG. Cloud connection perhaps ? | decoded (short) |  |
| MDG | 29825 | MDG_CONNECTED_TO_SERVER | 1 boolean MDG cloud connection presence | ignored on receive | on thermostats that keep dropping out, pushed as 0 every ~7.6 s with `SYSTEM_MDG_CONNECT_PROGRESS` and `MDG_SERVER_DISCONNECT_COUNT` + 1, while the relay tunnel still works; not pushed by healthy ones [obs 2026-12-13] |
| MDG | 29826 | MDG_SHOULD_CONNECT | 1 boolean ? Disables cloud operation ??? |  |  |
| MDG | 29828 | MDG_PAIRING_COUNT | 1 int Number of active pairings | decoded (count) |  |
| MDG | 29952… | MDG_PAIRING_n_ID | 33 byte[] Peer ID for this pairing |  |  |
| MDG | 29953… | MDG_PAIRING_n_DESCRIPTION | 33 String DEVISmart app stores user name here |  |  |
| MDG | 29954… | MDG_PAIRING_n_PAIRING_TIME | 6 ? When the pairing was created |  |  |
| MDG | 29955… | MDG_PAIRING_n_PAIRING_TYPE | 1 byte Application type. See PairingType below |  |  |
| MDG | 30476… | MDG_PAIRING_n_NOTIFICATION_TOKEN | 255 String Token for push notifications, ecosystem-specific |  |  |
| MDG | 30477… | MDG_PAIRING_n_NOTIFICATION_SUBSCRIPTIONS | 4 int Enabled notifications, likely bit field. Not usable outside of mobile ecosystem. |  |  |
| MDG | 30464 | MDG_PRIVATE_KEY | 33 byte[] ? Likely stores device's private key. Not sent upon connecting. |  |  |
| MDG | 30466 | MDG_REVOKE_SPECIFIC_PAIRING | 33 byte[] ? Probably used as revocation command. Reads all zeroes on my device |  |  |
| MDG | 30467 | MDG_REVOKE_ALL_PAIRINGS | 1 byte Probably to be used as a command. Reads zero. |  |  |
| MDG | 30468 | MDG_LICENCE_KEY | ? byte[] ? Likely stores device's license key. Not sent upon connecting. |  |  |
| MDG | 30469 | MDG_RANDOM_BYTES | ? byte[] ? May be RNG seed |  |  |
| MDG | 30470 | MDG_CONNECTION_COUNT | 1 byte Number of active connections | decoded (byte) | 1 with this fork alone, 2 while the app is connected too |
| MDG | 30471 | MDG_PENDING_PAIRING | 33 byte[] ? Looks like peer ID; purpose is unknown. Reads zeroes on my device |  |  |
| MDG | 30472 | MDG_ADD_PAIRING | 33 byte[] Original app always sets this to own peerID upon connection. Purpose is not known. |  |  |
| MDG | 30473 | MDG_SERVER_DISCONNECT_COUNT | 2 short ? The name is self-descriptive, reads 0 on my device | decoded (count) | since the last restart: 0–1 on healthy thermostats, +1 every ~7.6 s (~11,000 a day) on those that keep dropping out [obs 2026-12-13] |
| MDG | 30474 | MDG_PAIRING_NOTIFICATION_TOKEN | 255 |  |  |
| MDG | 30475 | MDG_PAIRING_NOTIFICATION_SUBSCRIPTIONS | 4 |  |  |
| MDG | 30496 | MDG_PAIRING_DESCRIPTION | 33 |  |  |
| MDG | 30497 | MDG_PAIRING_TYPE | 1 byte Original app sends this upon connection with its type. Looks like update command. |  |  |
| MDG | 30498 | MDG_CONFIRM_SYSTEM_WIZARD_INFO | 7 |  |  |
| SOFTWAREUPDATE | 1011 | SOFTWAREUPDATE_ERROR_CODE |  |  |  |
| SOFTWAREUPDATE | 30593 | SOFTWAREUPDATE_DOWNLOAD_PUSHED_UPDATE |  |  |  |
| SOFTWAREUPDATE | 30594 | SOFTWAREUPDATE_CHECK_FOR_UPDATE |  |  |  |
| SOFTWAREUPDATE | 30595 | SOFTWAREUPDATE_INSTALLATION_STATE |  |  |  |
| SOFTWAREUPDATE | 30596 | SOFTWAREUPDATE_INSTALLATION_PROGRESS |  |  |  |
| DOMINION_SYSTEM | 29232 | SYSTEM_RUNTIME_INFO_RELAY_COUNT | 4 int Count of relay switches in lifetime | decoded (uint32) |  |
| DOMINION_SYSTEM | 29233 | SYSTEM_RUNTIME_INFO_RELAY_ON_TIME | 4 int Total relay on time in seconds | decoded (uint32) | not pushed: read on request |
| DOMINION_SYSTEM | 29234 | SYSTEM_RUNTIME_INFO_SYSTEM_RUNTIME | 4 int Total run time of the device. Does not reset on power off. | decoded (count) |  |
| DOMINION_SYSTEM | 29235 | SYSTEM_RUNTIME_INFO_SYSTEM_RESETS | 4 ? Not used by the app, so difficult to understand. | decoded (count) |  |
| DOMINION_SYSTEM | 29236 | SYSTEM_TIME_ISVALID | 1 boolean Self-descriptive. Reads 1 = true on my device. | decoded (bool) |  |
| DOMINION_SYSTEM | 29237 | SYSTEM_TIME | 6 DateTime Current time | decoded (datetime), clock drift check only | pushed every second |
| DOMINION_SYSTEM | 29238 | SYSTEM_TIME_OFFSET | 2 short GMT offset in minutes | decoded (short) |  |
| DOMINION_SYSTEM | 29239 | SYSTEM_WIZARD_INFO | 7 byte[] Technician setup data, serialized as array. See WizardInfo below. | decoded (wizard) |  |
| DOMINION_SYSTEM | 29240 | SYSTEM_HEATING_INFO | 1 boolean Current relay state on / off | decoded (bool) |  |
| DOMINION_SYSTEM | 29241 | SYSTEM_ALARM_INFO | 1 byte Error flags, see AlarmInfo | decoded (byte) |  |
| DOMINION_SYSTEM | 29242 | SYSTEM_WINDOW_OPEN | 1 boolean Window open detection enable / disable | decoded (bool), written |  |
| DOMINION_SYSTEM | 29243 | SYSTEM_INFO_FLOOR_SENSOR_CONNECTED | 1 boolean Floor sensor connection status | decoded (bool) |  |
| DOMINION_SYSTEM | 29244 | SYSTEM_INFO_FORECAST_ENABLED | 1 boolean Forecast mode enable / disable | decoded (bool), written |  |
| DOMINION_SYSTEM | 29245 | SYSTEM_INFO_BREAKOUT | 1 boolean true if breakout tab has been removed | decoded (bool) |  |
| DOMINION_SYSTEM | 29246 | SYSTEM_INFO_WINDOW_OPEN_DETECTION | 1 boolean Window open detected (if enabled) | decoded (bool) |  |
| DOMINION_SYSTEM | 29247 | SYSTEM_UI_BRIGTHNESS | 1 byte Display brightness 10 - 100 | decoded (byte), written |  |
| DOMINION_SYSTEM | 29248 | SYSTEM_UI_SCREEN_OFF | 1 byte Perhaps display off timeout ? |  |  |
| DOMINION_SYSTEM | 29249 | SYSTEM_LOCAL_CONFIRM_REQUEST | 1 ? ? |  |  |
| DOMINION_SYSTEM | 29250 | SYSTEM_ROOM_NAME | 33 String Room name for this thermostat | decoded (string) |  |
| DOMINION_SYSTEM | 29251 | SYSTEM_HOUSE_NAME | 33 String House name for this thermostat | decoded (string) |  |
| DOMINION_SYSTEM | 29252 | SYSTEM_ZONE_NAME | 33 String Zone name for this thermostat |  |  |
| DOMINION_SYSTEM | 29253 | SYSTEM_READY_RESTART |  |  |  |
| DOMINION_SYSTEM | 29254 | SYSTEM_LOCAL_CONFIRM_RESPONSE |  |  |  |
| DOMINION_SYSTEM | 29255 | SYSTEM_TIME_OFFSET_TABLE |  |  |  |
| DOMINION_SYSTEM | 29256 | NVM_CONF_SYSTEM_WIZARD |  |  |  |
| DOMINION_SYSTEM | 29257 | NVM_HEATCONTROLLER_INTEGRATORS |  |  |  |
| DOMINION_SYSTEM | 29258 | NVM_AWAY_PLAN |  |  |  |
| DOMINION_SYSTEM | 29259 | NVM_WEEK_PLAN |  |  |  |
| DOMINION_SYSTEM | 29260 | NVM_SCHEDULER_MODE |  | decoded (scheduler mode) | 4 bytes: base mode (1 manual), state, previous state, 1; stored copy, see section 7 |
| DOMINION_SYSTEM | 29261 | NVM_SCHEDULER_TIME |  |  |  |
| DOMINION_SYSTEM | 29262 | NVM_SETPOINTS_CONF | 25 byte[] Looks like raw NVRAM dump for all scheduler setpoints |  | 19 bytes, pushed with the setpoints after a setpoint change in override |
| DOMINION_SYSTEM | 29263 | NVM_TRACING |  |  |  |
| DOMINION_SYSTEM | 29264 | NVM_RUNTIME_STATS |  | named | pushed every second (17 bytes) |
| DOMINION_SYSTEM | 29265 | NVM_HOME_EARLY |  |  |  |
| DOMINION_SYSTEM | 29266 | NVM_CREDENTIALS |  |  |  |
| DOMINION_SYSTEM | 29267 | NVM_DEFAULT_HEATCONTROLLER_INTEGRATORS |  |  |  |
| DOMINION_SYSTEM | 29268 | SYSTEM_UI_SAFETY_LOCK |  | decoded (bool), written |  |
| DOMINION_SYSTEM | 29269 | NVM_CONSUMPTION_HISTORY |  |  |  |
| DOMINION_SYSTEM | 29270 | NVM_POWER_CONSUMPTION_HISTORY_LAST_SAVED_DAY |  |  |  |
| DOMINION_SYSTEM | 29271 | SYSTEM_MDG_CONNECT_PROGRESS |  | named | pushed with the flag above (value 4 seen earlier, 3 on a thermostat stuck reconnecting) |
| DOMINION_SYSTEM | 29272 | SYSTEM_MDG_CONNECT_PROGRESS_MAX |  |  |  |
| DOMINION_SYSTEM | 29273 | SYSTEM_MDG_CONNECT_ERROR |  | decoded (count) |  |
| DOMINION_SYSTEM | 29274 | SYSTEM_MDG_LOG_UNTIL |  |  |  |
| DOMINION_SYSTEM | 29275 | NVM_SYSTEM_PEAK_GRADIENT |  |  |  |
| DOMINION_HEATING | 29296 | HEATING_TEMPERATURE_TOP | 2 decimal Unknown | named | pushed every ~20 s with room/floor |
| DOMINION_HEATING | 29297 | HEATING_TEMPERATURE_BOTTOM | 2 decimal Unknown | named | pushed every ~20 s with room/floor |
| DOMINION_HEATING | 29298 | HEATING_TEMPERATURE_FLOOR | 2 decimal Current floor temperature reading | decoded (decimal) | pushed every ~20 s, hundredths |
| DOMINION_HEATING | 29299 | HEATING_TEMPERATURE_ROOM | 2 decimal Current room temperature reading | decoded (decimal) | pushed every ~20 s, hundredths |
| DOMINION_HEATING | 29300 | HEATING_LOW_TEMPERATURE_WARNING | 2 decimal Setting for "low temperature" push notification | decoded (decimal), written |  |
| DOMINION_HEATING | 29301 | HEATING_LOW_TEMPERATURE_WARNING_THRESHOLD | 2 decimal Unclear. Set to 1 on my device. |  |  |
| DOMINION_SCHEDULER | 29328 | SCHEDULER_CONTROL_INFO | 1 byte Current control mode. See ControlState values below. | decoded (byte) |  |
| DOMINION_SCHEDULER | 29329 | SCHEDULER_CONTROL_MODE | 1 byte Mode change request; shows last command on read. See ControlMode values below | decoded (byte), written |  |
| DOMINION_SCHEDULER | 29330 | SCHEDULER_SETPOINT_COMFORT | 2 decimal Temperature setting for "At home" period | decoded (decimal), written |  |
| DOMINION_SCHEDULER | 29331 | SCHEDULER_SETPOINT_ECONOMY | 2 decimal Temperature setting for "Away/asleep" period | decoded (decimal), written |  |
| DOMINION_SCHEDULER | 29332 | SCHEDULER_SETPOINT_MANUAL | 2 decimal Manual mode temperature setting | decoded (decimal), written |  |
| DOMINION_SCHEDULER | 29333 | SCHEDULER_SETPOINT_AWAY | 2 decimal Vacation mode temperature setting | decoded (decimal), written |  |
| DOMINION_SCHEDULER | 29334 | SCHEDULER_SETPOINT_FROST_PROTECTION | 2 decimal Frost protection temperature setting | decoded (decimal), written |  |
| DOMINION_SCHEDULER | 29335 | SCHEDULER_SETPOINT_FLOOR_COMFORT | 2 decimal Minimal floor temperature setting | decoded (decimal), written |  |
| DOMINION_SCHEDULER | 29336 | SCHEDULER_SETPOINT_FLOOR_COMFORT_ENABLED | 1 boolean Enable keeping minimal floor temperature | decoded (bool), written |  |
| DOMINION_SCHEDULER | 29337 | SCHEDULER_SETPOINT_MAX_FLOOR | 2 decimal Maximum floor temperature setting | decoded (decimal), written |  |
| DOMINION_SCHEDULER | 29338 | SCHEDULER_SETPOINT_TEMPORARY | 2 decimal Not sure what this is | decoded (decimal), written | the override (state 8) setpoint; the app writes the comfort setpoint into it, after command 6 |
| DOMINION_SCHEDULER | 29339 | SCHEDULER_AWAY_ISPLANNED | 1 boolean Vacation period valid or not | decoded (bool), written | true with a cleared period = vacation now; set back to true by the thermostat after a cancelled vacation; stays true after a planned vacation ends by itself |
| DOMINION_SCHEDULER | 29340 | SCHEDULER_AWAY | 15 Interval Vacation period: start - end | decoded (interval), written | pushed when the app changes it; dates in the thermostat's local time, but the app writes UTC (12:00–20:00 in Paris written 11:00–19:00, and run then); the thermostat fills in the start of an immediate vacation as the day at 00:00, and writes the past period back after it is cancelled; planned from Home Assistant with `devireg.set_vacation` (0.1.9.0; 0.1.9.1 adds the length byte; 0.1.9.2 writes local time) |
| DOMINION_SCHEDULER | 29341 | SCHEDULER_WEEK | 29 Weekly schedule, periods 1-2 (array: length 28, then the bytes) | decoded (array), written, polled | times in the thermostat's local time; not pushed when the app changes it (polled every 5 min, 0.1.10.0) |
| DOMINION_SCHEDULER | 29342 | SCHEDULER_WEEK_2 | 43 Weekly schedule, periods 3-5 (array: length 42, then the bytes) | decoded (array), written, polled | times in the thermostat's local time; not pushed when the app changes it (polled every 5 min, 0.1.10.0) |
| DOMINION_LOGS | 29376 | LOG_RESET |  |  |  |
| DOMINION_LOGS | 29377 | LOG_ENERGY_CONSUMPTION_TOTAL | 4 int Time during which the heater was on in the lifetime; in seconds. The same as SYSTEM_RUNTIME_INFO_RELAY_ON_TIME. | decoded (uint32) |  |
| DOMINION_LOGS | 29378 | LOG_ENERGY_CONSUMPTION_30DAYS | 4 int Time during which the heater was on within last 30 days; in seconds | decoded (uint32) | not pushed: read on request |
| DOMINION_LOGS | 29379 | LOG_ENERGY_CONSUMPTION_7DAYS | 4 int Time during which the heater was on within last 7 days; in seconds | decoded (uint32) | not pushed: read on request |
| DOMINION_LOGS | 29380 | LOG_LATEST_ACTIVITIES |  |  |  |

## 9. Limits and behaviour

- **Two connections per thermostat** at most (for example the app and one client); a third call gets
  `FORWARD_ERROR` 4. Never run two clients with the same identity at once: they disconnect each other.
  **[obs]** (not in the references)
- **10 sharing slots** per thermostat (`MDG_PAIRING_0` … `9`, binding notes); each pairing uses one.
  Importing an existing identity reuses its slot.
- **Idle tunnels are closed after 60 s** (official docs). Thermostats push data every second anyway;
  the fork reads a value after 15 s of silence and reconnects after 30 s.
- **What thermostats push** [obs]: their clock and runtime stats every second; on thermostats that keep
  dropping out, every ~7.6 s, the cloud flag at 0, its connect progress and the server disconnect count
  up by 1 (the firmware keeps failing to reconnect to the server while the relay tunnel still works);
  room, floor, top, bottom and uncompensated temperatures every ~20 s, in hundredths of a degree; Wi-Fi strength regularly; any changed setting or state at once.
  Energy and other counters are **not** pushed: read them (the fork polls every 5 minutes).
- **Thermostats briefly leave the grid** [obs]: some thermostats go offline several times a day
  ("connection closed by peer", then code 1 refusals until they are back). Most are restarts:
  `SYSTEM_RUNTIME_INFO_SYSTEM_RESETS` goes up by 1 in the same hour, 2–3 times a day on the thermostats
  whose server disconnect count climbs, about once a day or less elsewhere (2026-12-13). Measured over
  25 h (2026-12-23): 13 outages on four of the seven thermostats, for 8 restarts; 93 s on average, some
  over 2 min 30.
  Wi-Fi disconnections: 0 or 1 on every thermostat.
- **Why they restart: the server hangs up on them** [obs] (2026-12-24, firewall flows of seven
  thermostats and a packet capture of one). On an affected thermostat, the login to the grid completes
  (handshake, then an exchange of messages), and 4.0–4.6 s later the server closes the TCP connection.
  The thermostat tries again, every ~7.6 s, for hours. Relay tunnels are not affected, so
  clients keep working. After about 10 h of this the thermostat restarts, probably a firmware watchdog;
  one whose session holds does not. The reason is unknown, as the messages are encrypted. What is known:
  - it is not one bad server: two thermostats were turned away by all eight, others changed server and
    still failed, and one recovered on the server that had been refusing it;
  - it is not the local network: nothing was blocked, DNS was right, and two thermostats on the same
    network almost never fail;
  - it comes and goes: a session can hold for most of a day, then fail again, without a restart;
  - nothing a client of the thermostat does is known to cause or prevent it.
- **No local control.** The official library can call a peer on the LAN (`mdg_place_call_local`), but
  its docs only describe unpaired local callers for bootstrap / access-point mode (the DEVIComm demo
  uses protocol `wifi-bootstrap`, "DeviSmart app uses this when connecting locally"). Tried in 2026-12
  [obs]: a thermostat does not open with `TELL` to a fake local grid, it sends a `HELO` encrypted to
  the grid key it already knows and hangs up whatever the answer; its 1000 most common TCP ports are
  closed.
- **Turning on from the thermostat restarts it** [obs]: leaving Off with the thermostat's own button
  sets `TESTANDPRODUCTION_RESET_LEVEL` (4197) to 1, the thermostat disconnects and is back on the grid
  after about 4 min 30 (2026-12-11). Leaving Off with command 3 does not restart it.
- **Clock**: thermostats keep UTC (`SYSTEM_TIME`) plus a UTC offset in minutes (`SYSTEM_TIME_OFFSET`)
  **[ref]**; the schedule presumably runs on that local time (not verified). After a restart the clock
  may read 2000 until it is set **[obs]**.

## 10. Things never to do

- Never write a string or array longer than its documented field: the firmware stores fixed-size
  fields, and an overflow can corrupt the configuration or brick the thermostat (binding notes).
- Never write `MDG_PRIVATE_KEY`, `MDG_LICENCE_KEY`, `MDG_REVOKE_SPECIFIC_PAIRING`,
  `MDG_REVOKE_ALL_PAIRINGS`, `MDG_ADD_PAIRING`, the `WIFI_*` configuration codes or any
  `TESTANDPRODUCTION_*` code. The app writes its own peer ID to `MDG_ADD_PAIRING` and its type to
  `MDG_PAIRING_TYPE` on each connection; there is no need to imitate it.
- Never log or share a client private key. Peer IDs are public keys, but together with serial
  numbers they identify a home.
- The original author's notice: the protocol may only be used for non-commercial clients; hosting a
  service or attacking the infrastructure is forbidden.

## 11. Sources

| Repository | What | Commit |
|---|---|---|
| [Sonic-Amiga/opensdg](https://github.com/Sonic-Amiga/opensdg) | The original reverse engineering: C client library (Pavel Fedin), GPL-3.0; `library/tunnel_protocol.h`, `control_protocol.proto`, `grid.c`, `peer.c`; house configuration request in `testapp/devismart_config.c` | `dd564d6` (v1.0.3, 2021-08-06) |
| [Sonic-Amiga/opensdg-java](https://github.com/Sonic-Amiga/opensdg-java) | Java port (`GridConnection.java`, `PeerConnection.java`: first-byte quirk), used through openHAB by the Devismart MQTT add-on | `8b5f8ed` (2023-08-19) |
| [Sonic-Amiga/org.openhab.binding.devireg](https://github.com/Sonic-Amiga/org.openhab.binding.devireg) | openHAB binding: Dominion packets (`Dominion.java`), code table with notes (`DeviSmart.java`), mode logic (`DeviRegHandler.java`) | `84dfea4` (2023-08-19) |
| [Sonic-Amiga/DEVIComm](https://github.com/Sonic-Amiga/DEVIComm) | Fork of [trifork/secure-device-grid](https://github.com/trifork/secure-device-grid), Trifork's official demo: `mdglib` headers and API docs (`doc/Peer-module-API-C.html`), local call with `wifi-bootstrap` | `0c5bdac` (2021-08-20) |
| [narolski/devismart](https://github.com/narolski/devismart) | Another Python client (no license; facts only): weekly schedule format | 2026-09-12 |
| [infestdead/devireg-ha](https://github.com/infestdead/devireg-ha) | Upstream of this fork: Python port of OpenSDG, fake server for tests | v0.1.6 |

Hardware observations come from the debug logs of seven thermostats (Danfoss-branded ECtemp Smart,
the twin of the DEVIreg Smart; firmware 1.0.127) and the Devismart MQTT add-on logs,
November–December 2026, plus the firewall flows and packet capture of section 9. The first four repositories were checked
at the commits listed; `narolski/devismart` and the upstream were not re-checked for this document.

### Related projects

Other clients of the same thermostats, listed in December 2026 (last commit date). None of them
decodes `NVM_SCHEDULER_MODE`; the code table they share is the binding's.

| Repository | Last commit | What | Of interest |
|---|---|---|---|
| [klew/sd4linux-devireg](https://github.com/klew/sd4linux-devireg) | 2026-10-19 | SUPLA integration (C++) | Written design decisions (`design-decisions/`: overrides, off and pause, vacation, turn-on restoration), `docs/protocol.md` |
| [igor-podpalchenko/ha-devi-mqtt](https://github.com/igor-podpalchenko/ha-devi-mqtt) | 2026-09-17 | MQTT bridge for Home Assistant (Java, from the binding) | Base of the MQTT add-ons |
| [narolski/ha-devi-mqtt](https://github.com/narolski/ha-devi-mqtt) | 2026-09-12 | Patched fork of the MQTT bridge | |
| [wood29/ha-devismart](https://github.com/wood29/ha-devismart) | 2026-10-23 | Stabilised Devismart MQTT add-on | Stability fixes |
| [bob-tm/ha-devireg-mqtt-addon](https://github.com/bob-tm/ha-devireg-mqtt-addon) | 2026-07-12 | The original Devismart MQTT add-on | History |
| [LeoColomb/danfoss-exporter](https://github.com/LeoColomb/danfoss-exporter) | 2026-12-07 | InfluxDB exporter (Java, from the binding) | |
| [OminiData/com.devireg.smart](https://github.com/OminiData/com.devireg.smart) | 2025-10-23 | Homey app, through an MQTT bridge | |
| [JSchmid6/home-assistant-devireg](https://github.com/JSchmid6/home-assistant-devireg) | 2025-07-07 | Early Python integration | |
| [Swiftwork/hassio-devireg2mqtt](https://github.com/Swiftwork/hassio-devireg2mqtt) | 2024-10-28 | MQTT add-on | |

Danfoss product pages: [ECtemp Smart](https://designcenter.danfoss.com/products/climate-solutions-for-heating/electric-heating/danfoss-electric-heating/thermostats/ectemp-smart?tab=products),
[installation guide (French)](https://assets.danfoss.com/documents/latest/373986/AN210086473616fr-FR0205.pdf).
