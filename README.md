# Virtual charge-yard dispatch backend

Quota-safe dispatch for a vehicle yard with virtual charging piles.  Cars
declare an integer `[min_w, max_w]` band; the yard has one integer power cap.
Operators submit whole-yard target sets, dispatch individual piles, and type in
receipts by hand.  **Nothing here talks to real electrical equipment**: piles
are database rows, and equipment state only changes when a human submits a
receipt.

FastAPI + SQLite (WAL, `BEGIN IMMEDIATE`), Python 3.11+.

## Run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m yard serve --db yard.db --port 8000
# docs: http://127.0.0.1:8000/docs
```

Environment variables for `serve`: `YARD_DB`, `YARD_HOST`, `YARD_PORT`,
`YARD_DEFAULT_CAP_W`.  The default cap is 1 MW and is only used when the
database is first created — restarting never resets it.

```bash
.venv/bin/python -m pytest tests -q
```

## Two independent stations and cross-yard transfer

Two yards run as **separate processes with separate SQLite files** and
coordinate only over HTTP.  Each accepts its own customers and keeps serving
local bookings while the network is down.

```bash
# station A
.venv/bin/python -m yard serve --station-id yard-a --db data/yard-a.db \
    --port 8001 --peer yard-b=http://127.0.0.1:8002
# station B (second terminal)
.venv/bin/python -m yard serve --station-id yard-b --db data/yard-b.db \
    --port 8002 --peer yard-a=http://127.0.0.1:8001
```

`--station-id` names the instance (also `YARD_STATION_ID`); `--peer NAME=URL`
(also comma-separated `YARD_PEERS`) registers the other station's HTTP base
URL.  A transfer names the destination by that station name.

### Reservations and maintenance

All windows are integer-minute **half-open** intervals `[start_min, end_min)`;
back-to-back windows (`a.end == b.start`) never overlap.  On one pile a window
must not overlap any of the three active occupants, and the rule applies
identically no matter which is registered first:

1. an active reservation (`booked` or `checked_in`);
2. a `reserved` inbound transfer hold;
3. a maintenance block.

A `moved_away` reservation keeps its audit row but occupies nothing, so the
origin slot is immediately rebookable after a successful move.  Check-in is a
pure booking核销: it redeems a **local** reservation at most once, adds no
dispatch or real-arrival check, and a checked-in reservation keeps occupying
its slot until the window ends and can never be transferred.

### The transfer saga (idempotent, crash-safe, no background jobs)

A fleet applies at the **origin** with a client-chosen `request_id`:

```
POST /api/transfers
  {request_id, reservation_id, destination_station, dest_pile_id, start_min, end_min}
```

The origin drives an idempotent two-phase saga over HTTP:

```
origin processing --reserve--> destination holds the slot (no reservation yet)
                  ---commit---> destination creates the new reservation
origin marks succeeded and retires its own reservation (moved_away)
```

* **Idempotency key.** The same `request_id` with the same payload resumes the
  same saga and never applies anything twice.  The same key with *different*
  content is rejected (`transfer_request_conflict`).  Stale redelivered peer
  messages cannot affect later bookings.
* **Unknown is not rejection.** A timeout, reset, connection error or 5xx
  means the outcome is unknown.  The move stays `processing` and **both** the
  origin slot and any destination hold stay protected; check-in is paused and
  the origin slot cannot be handed to anyone else.  Only a definite 4xx
  (conflict, unknown pile) fails the move and restores the origin reservation
  and slot to full availability.
* **Self-healing retry.** Either side may restart after a local commit but
  before the response arrives.  Retrying the same `request_id` after recovery
  re-runs the idempotent reserve/commit and reaches a definite result — no
  manual database edit and no scheduled task.  At no instant can both the
  origin and the new destination reservation be check-in-able, and the saga
  can never produce two live reservations or redeem one booking twice.
* **Local availability during an outage.** A blocked transfer only freezes its
  own reservation; unrelated local bookings, maintenance and the power
  dispatch business on both yards keep working.

Query the client-visible state with `GET /api/transfers/{request_id}`
(`processing` / `succeeded` / `failed`).

### End-to-end demonstration

`scripts/demo_two_yards.py` launches two real servers with separate SQLite
files and exercises the API over HTTP.  `--blackout` injects a
response-lost-after-commit failure and shows the protected slots and the
automatic recovery on retry, without touching any database:

```bash
.venv/bin/python scripts/demo_two_yards.py
.venv/bin/python scripts/demo_two_yards.py --blackout
```


## Fleet prepaid energy (local Wh ledger)

A fleet can prepay energy in whole **watt-hours (Wh)** onto a customer account
and charge against it through a *prepaid session*.  This is purely local
bookkeeping over the same virtual piles — **no real meter, charger or payment
channel is involved** — and it is opt-in per pile.  Piles that are never
enabled keep the original dispatch flow unchanged; bookings, maintenance,
transfers and the whole-yard power cap are unaffected.

### Enablement and the lifecycle

1. **Enable a pile** (`POST /api/piles/{id}/prepaid`).  Allowed only while the
   pile's confirmed power is zero and it has no outstanding command.  The flag
   is durable and shown on every pile view as `prepaid_enabled`.
2. **Top up** (`POST /api/prepaid/topups`) a fleet customer account with a
   positive integer Wh amount.
3. **Open a session** (`POST /api/piles/{id}/prepaid/sessions`) naming a
   **checked-in** local reservation, a positive integer `authorized_wh` and the
   non-negative cumulative start reading of the pile's virtual meter.  It uses
   the reservation's customer account and the vehicle already connected to the
   pile.  Opening also requires the pile to be electrically idle, and succeeds
   only when the account's available Wh cover the authorization.  Each
   reservation opens at most one session and each pile has at most one
   unsettled (open) session.
4. **Report readings** (`POST /api/prepaid/sessions/{id}/readings`).  Cumulative
   readings are integers and may never go backwards.  A reading at or beyond the
   authorization is still recorded — it captures the real usage — but
   afterwards positive-power commands are refused.
5. **Dispatch power**.  On an enabled pile a **positive-power** command must
   name the pile's current open session (`session_id` in the command body) and
   is refused once `last_reading − start_reading` has reached or passed the
   authorization.  **Zero-power commands always work and never need a session**,
   which is how the pile is brought down.  All existing cap and one-command
   rules still apply on top of this gate.
6. **Settle** (`POST /api/prepaid/sessions/{id}/settle`) with a final reading no
   lower than the last accepted reading (the start reading when none was
   reported).  The pile must confirm zero power and hold no outstanding command
   first — issuing a zero command is not the same as being at zero.  The
   authorization is released and the full measured consumption is booked in the
   same transaction; over-usage is **never truncated**, it becomes a debt.
7. **Correct** (`POST /api/prepaid/sessions/{id}/corrections`) a settled reading
   by adding a new settlement *version*.  A correction cannot go below the
   floor captured at close-out, only the consumption difference returns to the
   fleet, and the original settlement plus every reading are retained.  Already
   given authorizations and later sessions are untouched.

### The account ledger

All account figures are *derived* from ledger rows, so they are identical after
a restart:

| field | meaning |
| --- | --- |
| `topup_wh` | cumulative Wh ever deposited |
| `consumed_wh` | Wh booked by the **latest** settlement version of each session |
| `reserved_wh` | sum of authorizations held by the account's open sessions |
| `available_wh` | `topup_wh − consumed_wh − reserved_wh`; may be negative |
| `debt_wh` | `max(0, consumed_wh − topup_wh)`; a deposit clears this first |

A session's authorization is held out of `available_wh` until it settles, so
the same fleet opening sessions on several piles can never double-spend one
balance.  While `available_wh` is negative (debt) or simply too small, no new
session can open; a top-up first covers the debt.

### Idempotency and concurrency

Top-ups, session opens, readings, settlements and corrections all accept a
client `request_id`.  A successful request re-sent verbatim returns the stored
response with `replayed: true` and applies nothing twice; the same key with
different content (or a correction key reused against a superseded version) is
rejected with `prepaid_request_conflict`.  Keys are shared across operation
types.  Requests without an id are simply not deduplicated.  Every mutation
runs in one `BEGIN IMMEDIATE` transaction, so the balance read-check-write
cycle is serialised across threads and processes, and all state survives a
restart in SQLite.

### Prepaid demonstration

`scripts/demo_prepaid.py` starts one local server and walks the whole
lifecycle — enable, idempotent top-up, authorized session, the dispatch gate,
over-usage settlement and a correction — over HTTP:

```bash
.venv/bin/python scripts/demo_prepaid.py
```


## Pilot fleet work-right handoff (one on-site crew, two stations)

A pilot fleet runs **one field crew at a time**. It may reserve, check in and
prepay at both stations, but only one station may **open a new prepaid
charging session** for it at any instant, even when both stations hold enough
balance.  The *work right* is the token that names that station.  It is a
purely local, epoch-numbered database row — bookings, prepaid accounts,
balances and session history are **never migrated**; after a handoff the new
holder opens sessions against its own reservations and its own balance under
the unchanged prepaid rules.  Fleets not enrolled in the pilot keep the
original, ungated flow exactly as before.

### Enrollment and the opening gate

Enablement is an agreed, out-of-band provisioning step performed on **both**
stations before any work, with no open session in existence.  The station that
will hold the right first seeds itself as holder; the other station enrolls
naming that same holder (which must be this station or a configured peer).
Re-enabling an enrolled fleet is rejected.

```bash
# on station A, the agreed initial holder
curl -X POST "$A/api/work-rights" -H 'Content-Type: application/json' \
  -d '{"customer":"fleet-pilot","initial_holder_station":"yard-a"}'
# on station B, enrolling as non-holder
curl -X POST "$B/api/work-rights" -H 'Content-Type: application/json' \
  -d '{"customer":"fleet-pilot","initial_holder_station":"yard-a"}'
```

A prepaid session open for a pilot fleet now passes an extra gate inside its
serialised transaction: only the recorded holder may open.  While a handoff is
in flight the holder is a **nobody-marker**, so both stations are refused —
which is exactly what makes an open-vs-handoff race settle on a single winner.
An already-open session is unaffected (readings, dispatch and settlement all
continue), and a handoff is refused while any session of the fleet is still
open at the origin.

### The handoff saga (idempotent, crash-safe, no background jobs)

The duty officer at the holding station hands the right over with a
client-chosen `handoff_id`:

```
POST /api/work-handoffs
  {handoff_id, customer, destination_station}
```

```
origin processing --revoke--> origin holder = nobody (durable, same tx as the saga row)
                     --acquire--> destination records a pending handoff (holds nothing yet)
                     --commit---> destination becomes holder at next_epoch
origin marks succeeded and never grants itself the right again
```

* **Safety window first.** The origin revokes its own right *before* the first
  HTTP call, in the same transaction that writes the saga row.  After a crash
  or a lost packet at any point the two stations can therefore never both be
  allowed to open; a lost request never lets the origin restore the right by
  itself.  Retrying the same `handoff_id` is the only way forward.
* **Unknown is not rejection.** A timeout, reset, connection error or 5xx
  parks the handoff in `processing` with the right held by nobody.  Only a
  definite 4xx rejects a step; after a post-revoke rejection the saga is
  `aborted` and the right is restored to the origin at its unchanged epoch.
* **Idempotent replay.** Re-sending an accepted `handoff_id` with the same
  payload resumes the same saga and never moves the right twice; the id can
  never be reused for different content.  Every peer message carries
  `next_epoch`, so a stale redelivery from an older generation is refused
  (`stale_handoff_epoch`) and cannot undo a handoff that already completed.
* **Monotonic epochs.** The right starts at epoch 1 and increments on every
  successful handoff; handing the right back is just another handoff.
* **Local availability during an outage.** With no handoff in flight, the
  station that holds the right keeps opening, settling and re-opening locally
  while the link is down; other fleets and all reservation business on both
  yards are unaffected.

Query progress with `GET /api/work-handoffs/{handoff_id}`
(`processing` / `succeeded` / `failed` / `aborted`) and inspect each side's
authority with `GET /api/work-rights/by-customer/{customer}`.

### Work-right demonstration

`scripts/demo_workright.py` launches two real servers with separate SQLite
files and walks enrollment, the holder-only opening gate, a full handoff, the
no-migration balance/history guarantees and handing the right back.
`--blackout` loses the acquire response after the destination committed and
shows the nobody-holds-it window and recovery on the same id:

```bash
python scripts/demo_workright.py
python scripts/demo_workright.py --blackout
```


## The model

Per vehicle, three independent numbers, all shown in `GET /api/vehicles` and
`GET /api/piles`:

| field | meaning |
| --- | --- |
| `target_w` | the desired power from the whole-yard plan; freely revisable |
| `confirmed_w` | power a **success receipt** explicitly confirmed; starts at 0 |
| `pending_target_w` | the immutable target carried by the one outstanding command |
| `occupation_w` | what counts against the cap: `max(confirmed, pending target)` if a command is outstanding, else `confirmed` |
| `lead_reason` | why the target is not in flight: `awaiting_receipt`, `awaiting_receipt_then_dispatch`, `ready_to_dispatch`, `blocked_by_cap`, `in_sync` |
| `block_reason` | why a dispatch would be refused: `pile_busy`, `would_exceed_cap`, `no_vehicle` |

Yard totals in `GET /api/yard`:

| field | meaning |
| --- | --- |
| `target_sum_w` | sum of all desired targets |
| `confirmed_w` | sum of confirmed power |
| `in_flight_w` | extra quota held by outstanding commands (`Σ max(0, pending target − confirmed)`) |
| `occupation_w` | `confirmed_w + in_flight_w` — the number checked against the cap |
| `available_w` | `max(0, cap − occupation)` — **never** counts an expected in-flight decrease |
| `over_cap_w` | `max(0, occupation − cap)` |

## Rules and where they live

* **Whole-yard submission** (`PUT /api/targets`) names every connected vehicle
  exactly once.  Each target is `0` or inside that vehicle's band, and the sum
  may not exceed the cap in force at submission time.  A rejected submission
  writes nothing.  Single-vehicle revisions (`PUT /api/vehicles/{id}/target`)
  obey the same sum rule against the current cap.
* **A new vehicle** starts with target 0 and confirmed power 0.
* **Dispatch** (`POST /api/piles/{id}/commands`) copies the pile's current
  target into a new command.  Confirmed power does not move.  One pile has at
  most one outstanding command (also enforced by a partial unique index).
  Sending is refused with 409 if the pile is busy or, for an **increasing**
  command, if `occupation − confirmed + target` would exceed the cap.
* **Receipts** (`POST /api/commands/{id}/receipt`) are addressed to a command
  id, so a late or duplicate receipt cannot land on a newer command:
  * `success` → confirmed power becomes the reported value, which may not
    exceed the instructed target (it may be lower).  Command closes.
  * `failure` → old confirmed power is kept; the command closes.
  * `unknown` → nothing changes; the command stays pending and keeps its quota
    until an explicit receipt for *that* command arrives.  No automatic retry.
  Receipts for already-resolved commands are stored with `applied = 0` and
  never touch state.
* **Cap reductions** are always accepted, even below current occupation.
  Targets are not rewritten.  While over cap, non-increasing dispatches are
  allowed so load can be shed step by step; increasing dispatches are refused.
  Releasing capacity requires the decrease's success receipt — an in-flight
  expected drop is never treated as free room for another pile.
* **Restart**: everything is in SQLite, so an outstanding command, its quota
  hold, and all confirmed values survive.  A receipt for the pre-restart
  command still applies; duplicates of it are stale.

## Concurrency

Every mutation runs in a `BEGIN IMMEDIATE` transaction on a fresh connection,
so the quota read-check-write cycle is serialised across threads and processes.
WAL keeps readers on a consistent snapshot.  Tests in
`tests/test_concurrency.py` race separate apps over one database file to show
that cap drops, dispatches and receipts never re-use quota.

## Endpoints

| method | path | purpose |
| --- | --- | --- |
| GET | `/health` | liveness |
| GET | `/api/yard` | cap, totals, over-cap, version |
| PUT | `/api/yard/cap` | set the cap (lowering always accepted) |
| POST | `/api/piles` | create a virtual pile |
| GET | `/api/piles` · `/api/piles/{id}` | pile state incl. pending/occupation/reasons |
| POST | `/api/piles/{id}/vehicles` | connect a vehicle (`min_w`, `max_w`) |
| GET | `/api/vehicles` · `/api/vehicles/{id}` | per-vehicle targets, confirmed, in flight |
| PUT | `/api/vehicles/{id}/range` | change the declared band |
| PUT | `/api/targets` | whole-yard target submission |
| PUT | `/api/vehicles/{id}/target` | revise one target |
| POST | `/api/piles/{id}/commands` | dispatch this pile's current target |
| POST | `/api/vehicles/{id}/commands` | same, addressed by vehicle |
| GET | `/api/commands` · `/api/commands/{id}` | command history |
| POST | `/api/commands/{id}/receipt` | manual receipt |
| GET | `/api/receipts` | receipt audit trail |
| POST | `/api/reservations` | book a pile for a half-open window |
| GET | `/api/reservations` · `/api/reservations/{id}` | list/inspect bookings |
| POST | `/api/reservations/{id}/check-in` | redeem a local booking once |
| POST | `/api/maintenance` | seal a pile for a half-open window |
| GET | `/api/maintenance` | list maintenance blocks |
| POST | `/api/transfers` | request/resume an idempotent cross-yard move |
| GET | `/api/transfers` · `/api/transfers/{request_id}` | move status |
| POST | `/api/inbound/reserve` · `/commit` · `/release` | peer-side idempotent saga API |
| GET | `/api/inbound` | inspect inbound transfer holds |
| POST | `/api/piles/{id}/prepaid` | enable fleet prepaid management on an idle pile |
| POST | `/api/prepaid/topups` | deposit Wh onto a fleet account (idempotent) |
| GET | `/api/prepaid/accounts` · `/api/prepaid/accounts/by-customer/{customer}` | account balances |
| POST | `/api/piles/{id}/prepaid/sessions` | open an authorized prepaid session (idempotent) |
| GET | `/api/prepaid/sessions` · `/api/prepaid/sessions/{id}` | list/inspect sessions |
| POST | `/api/prepaid/sessions/{id}/readings` | record a monotonic virtual meter reading |
| GET | `/api/prepaid/sessions/{id}/readings` | reading audit trail |
| POST | `/api/prepaid/sessions/{id}/settle` | settle against the final meter reading |
| POST | `/api/prepaid/sessions/{id}/corrections` | add a settlement correction version |
| GET | `/api/prepaid/sessions/{id}/settlements` | settlement versions (original + corrections) |
| POST | `/api/work-rights` | enroll a pilot fleet with an agreed initial holder |
| GET | `/api/work-rights` · `/api/work-rights/by-customer/{customer}` | inspect work-right holders/epochs |
| POST | `/api/work-handoffs` | request/resume an idempotent work-right handoff |
| GET | `/api/work-handoffs` · `/api/work-handoffs/{handoff_id}` | handoff progress and results |
| POST | `/api/inbound/work-handoffs/acquire` · `/commit` · `/abort` | peer-side idempotent handoff API |
| GET | `/api/inbound/work-handoffs` | inspect inbound handoff records |
| GET | `/api/events` | operation log |

Errors are uniform: `{"error": "<code>", "message": "<text>", ...context}`
with 404 for unknown ids, 409 for state conflicts, 422 for invalid input.
