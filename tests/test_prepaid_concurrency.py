"""Concurrency: prepaid balance checks cannot be double-spent under races.

Uses separate app instances over the same SQLite file, mirroring
``test_concurrency.py``: each racing request gets its own connection and the
``BEGIN IMMEDIATE`` write lock is the only thing serialising them.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from fastapi.testclient import TestClient

from yard.api import create_app


class Race:
    def __init__(self, db_path: str, cap: int = 1000) -> None:
        self.db_path = db_path
        self.cap = cap

    def run(self, calls: list[Callable[[TestClient], dict]]) -> list[dict]:
        # Warm the schema before threads start.
        with TestClient(create_app(self.db_path, default_cap_w=self.cap)):
            pass

        def one(call: Callable[[TestClient], dict]) -> dict:
            with TestClient(create_app(self.db_path, default_cap_w=self.cap)) as client:
                return call(client)

        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            return list(pool.map(one, calls))


def _prepare_pile(client: TestClient, label: str, customer: str) -> tuple[int, int]:
    pile = client.post("/api/piles", json={"label": label}).json()["id"]
    client.post(
        f"/api/piles/{pile}/vehicles",
        json={"label": label, "min_w": 0, "max_w": 500},
    )
    reservation = client.post(
        "/api/reservations",
        json={"pile_id": pile, "customer": customer,
              "start_min": 0, "end_min": 60},
    ).json()
    client.post(f"/api/reservations/{reservation['id']}/check-in")
    client.post(f"/api/piles/{pile}/prepaid", json={})
    return pile, reservation["id"]


def test_parallel_session_openings_cannot_double_spend_one_balance(
    db_path: str,
) -> None:
    """1000 Wh deposited; four piles each ask to authorize 400 Wh.  Only two
    sessions can ever be admitted, regardless of interleaving."""
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        layout = [_prepare_pile(client, f"p{i}", "fleet-1") for i in range(4)]
        topup = client.post(
            "/api/prepaid/topups",
            json={"customer": "fleet-1", "amount_wh": 1000},
        )
        assert topup.status_code == 200

    def call(pile: int, reservation_id: int):
        def _c(c: TestClient) -> dict:
            r = c.post(
                f"/api/piles/{pile}/prepaid/sessions",
                json={
                    "reservation_id": reservation_id,
                    "authorized_wh": 400,
                    "start_reading_wh": 0,
                },
            )
            return {"status": r.status_code, "body": r.json()}

        return _c

    race = Race(db_path)
    results = race.run([call(p, rid) for p, rid in layout])
    statuses = sorted(r["status"] for r in results)
    assert statuses.count(201) == 2, results
    assert statuses.count(409) == 2
    assert all(
        r["body"].get("error") == "insufficient_available_wh"
        for r in results
        if r["status"] == 409
    )

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        account = client.get(
            "/api/prepaid/accounts/by-customer/fleet-1"
        ).json()
        assert account["reserved_wh"] == 800
        assert account["available_wh"] == 200
        open_sessions = client.get(
            "/api/prepaid/sessions", params={"status": "open"}
        ).json()["sessions"]
        assert len(open_sessions) == 2
        assert {s["pile_id"] for s in open_sessions} <= {p for p, _ in layout}
        # No two open sessions ever land on the same pile.
        piles = [s["pile_id"] for s in open_sessions]
        assert len(piles) == len(set(piles))


def test_parallel_idempotent_openings_apply_once(db_path: str) -> None:
    """The same request_id racing from two workers opens exactly one session."""
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        pile, reservation_id = _prepare_pile(client, "p1", "fleet-1")
        client.post(
            "/api/prepaid/topups", json={"customer": "fleet-1", "amount_wh": 500}
        )

    def call(c: TestClient) -> dict:
        r = c.post(
            f"/api/piles/{pile}/prepaid/sessions",
            json={
                "reservation_id": reservation_id,
                "authorized_wh": 300,
                "start_reading_wh": 0,
                "request_id": "race-open-1",
            },
        )
        return {"status": r.status_code, "body": r.json()}

    race = Race(db_path)
    results = race.run([call, call, call, call])
    # Serialised by the write lock + unique request id: one apply, rest replay.
    applied = [r for r in results if r["status"] == 201 and not r["body"]["replayed"]]
    replayed = [r for r in results if r["status"] == 201 and r["body"]["replayed"]]
    assert len(applied) == 1, results
    assert len(replayed) == 3
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        sessions = client.get("/api/prepaid/sessions").json()["sessions"]
        assert len(sessions) == 1
        assert client.get(
            "/api/prepaid/accounts/by-customer/fleet-1"
        ).json()["reserved_wh"] == 300


def test_parallel_topups_with_the_same_request_id_credit_once(db_path: str) -> None:
    def call(c: TestClient) -> dict:
        r = c.post(
            "/api/prepaid/topups",
            json={"customer": "fleet-1", "amount_wh": 250, "request_id": "race-top-1"},
        )
        return {"status": r.status_code, "body": r.json()}

    race = Race(db_path)
    results = race.run([call, call, call])
    applied = [r for r in results if r["status"] == 200 and not r["body"]["replayed"]]
    assert len(applied) == 1, results
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        assert client.get(
            "/api/prepaid/accounts/by-customer/fleet-1"
        ).json()["topup_wh"] == 250


def test_parallel_settlement_and_correction_serialise_on_one_session(
    db_path: str,
) -> None:
    """A settlement racing its own correction can never produce two latest
    versions or a negative-looking ledger; exactly one writer wins each step."""
    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        pile, reservation_id = _prepare_pile(client, "p1", "fleet-1")
        client.post(
            "/api/prepaid/topups", json={"customer": "fleet-1", "amount_wh": 1000}
        )
        sid = client.post(
            f"/api/piles/{pile}/prepaid/sessions",
            json={"reservation_id": reservation_id, "authorized_wh": 300,
                  "start_reading_wh": 0},
        ).json()["session"]["id"]
        client.post(
            f"/api/prepaid/sessions/{sid}/readings", json={"reading_wh": 200}
        )

    def settle(c: TestClient) -> dict:
        r = c.post(
            f"/api/prepaid/sessions/{sid}/settle",
            json={"end_reading_wh": 300, "request_id": "race-settle"},
        )
        return {"status": r.status_code, "body": r.json()}

    # Correction against version 1 races the settlement; it must fail cleanly
    # (session still open) rather than corrupt anything.
    def correct(c: TestClient) -> dict:
        r = c.post(
            f"/api/prepaid/sessions/{sid}/corrections",
            json={"version": 1, "end_reading_wh": 320, "request_id": "race-correct"},
        )
        return {"status": r.status_code, "body": r.json()}

    race = Race(db_path)
    settle_res, correct_res = race.run([settle, correct])
    assert settle_res["status"] == 200
    # Serialised execution gives one of two legal outcomes: the correction ran
    # first and was refused because the session was still open, or it ran after
    # the settle committed and became version 2.  It can never corrupt the
    # version chain or touch an absent settlement.
    assert correct_res["status"] in (200, 409)
    if correct_res["status"] == 409:
        assert correct_res["body"]["error"] == "session_not_settled"
        expected_versions = [1]
    else:
        assert correct_res["body"]["settlement"]["version"] == 2
        expected_versions = [1, 2]

    with TestClient(create_app(db_path, default_cap_w=1000)) as client:
        versions = client.get(
            f"/api/prepaid/sessions/{sid}/settlements"
        ).json()["settlements"]
        assert [v["version"] for v in versions] == expected_versions
        assert client.get(f"/api/prepaid/sessions/{sid}").json()["status"] == "settled"
        # The ledger always balances: top-up minus the latest-version
        # consumption minus the (now zero) reservation equals available Wh.
        account = client.get(
            "/api/prepaid/accounts/by-customer/fleet-1"
        ).json()
        latest_consumed = versions[-1]["consumed_wh"]
        assert account["consumed_wh"] == latest_consumed
        assert account["reserved_wh"] == 0
        assert account["available_wh"] == 1000 - latest_consumed
