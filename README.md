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
.venv/bin/pip install fastapi uvicorn httpx pytest
.venv/bin/python -m yard serve --db yard.db --port 8000
# docs: http://127.0.0.1:8000/docs
```

Environment variables for `serve`: `YARD_DB`, `YARD_HOST`, `YARD_PORT`,
`YARD_DEFAULT_CAP_W`.  The default cap is 1 MW and is only used when the
database is first created — restarting never resets it.

```bash
.venv/bin/python -m pytest tests -q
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
| GET | `/api/events` | operation log |

Errors are uniform: `{"error": "<code>", "message": "<text>", ...context}`
with 404 for unknown ids, 409 for state conflicts, 422 for invalid input.
