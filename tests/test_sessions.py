import json
from copy import deepcopy
from pathlib import Path
import unittest

from app import app
from sessions import SessionStore, ack


PRACTICE = Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json"


async def post(event):
    """Exercise the ASGI endpoint without a network listener or extra dependency."""
    messages = []

    async def receive():
        return {"type": "http.request", "body": json.dumps(event).encode(), "more_body": False}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/decide", "raw_path": b"/decide",
        "query_string": b"", "root_path": "", "headers": [],
        "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8000),
    }
    await app(scope, receive, send)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return status, json.loads(body)


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app.state.session_store = SessionStore()
        self.start = json.loads(PRACTICE.read_text())["deliveries"][0]["event"]

    async def test_practice_start_initializes_account_and_ack(self):
        self.assertEqual(await post(self.start), (200, ack()))
        state = app.state.session_store.sessions["S-014"]
        self.assertEqual(state.accounts["A-113"].balance, 80000)
        self.assertEqual(state.accounts["A-113"].customer_id, "C-113")
        self.assertEqual(state.next_seq, 2)
        self.assertEqual(state.rules, self.start["config"]["rules"])

    async def test_nights_with_same_account_are_isolated(self):
        other = deepcopy(self.start)
        other["session_id"] = "another-night"
        other["config"]["accounts"][0]["balance"] = 500
        await post(self.start)
        await post(other)
        first = app.state.session_store.sessions["S-014"]
        second = app.state.session_store.sessions["another-night"]
        first.accounts["A-113"].balance = 10
        first.history.append({"seq": 2})
        first.frozen_accounts.add("A-113")
        first.open_holds[2] = {"amount": 20}
        first.confirmed_fraud_payees.add("X-1")
        first.holds_by_hour["2026-12-10T23"] = 1
        first.pending[3] = {"seq": 3}
        first.rules["rules"].clear()
        self.assertEqual(second.accounts["A-113"].balance, 500)
        self.assertEqual(len(second.history), 1)
        self.assertFalse(second.frozen_accounts)
        self.assertFalse(second.open_holds)
        self.assertFalse(second.confirmed_fraud_payees)
        self.assertFalse(second.holds_by_hour)
        self.assertFalse(second.pending)
        self.assertEqual(len(second.rules["rules"]), 1)

    async def test_duplicate_start_does_not_reset_existing_state(self):
        original = await post(self.start)
        state = app.state.session_store.sessions["S-014"]
        state.accounts["A-113"].balance = 100
        state.next_seq = 9
        self.assertEqual(await post(self.start), original)
        self.assertEqual(state.accounts["A-113"].balance, 100)
        self.assertEqual(state.next_seq, 9)
        self.assertEqual(len(state.history), 1)

    async def test_changed_start_is_rejected_without_reset(self):
        await post(self.start)
        self.start["config"]["accounts"][0]["balance"] = 1
        self.assertEqual(await post(self.start), (409, {"error": "PAYLOAD_MISMATCH"}))
        self.assertEqual(app.state.session_store.sessions["S-014"].accounts["A-113"].balance, 80000)

    async def test_invalid_start_does_not_reserve_session(self):
        invalid = deepcopy(self.start)
        del invalid["config"]["accounts"][0]["balance"]
        self.assertEqual(await post(invalid), (400, {"error": "MISSING_FIELD"}))
        self.assertFalse(app.state.session_store.sessions)
        self.assertEqual(await post(self.start), (200, ack()))

    async def test_boolean_balance_is_not_an_integer(self):
        self.start["config"]["accounts"][0]["balance"] = True
        self.assertEqual(await post(self.start), (400, {"error": "INVALID_FIELD"}))
        self.assertFalse(app.state.session_store.sessions)

    async def test_unknown_session_and_session_end(self):
        event = deepcopy(self.start)
        event.update(type="SESSION_END", seq=2)
        del event["config"]
        self.assertEqual(await post(event), (400, {"error": "UNKNOWN_SESSION"}))
        await post(self.start)
        self.assertEqual(await post(event), (200, ack()))
        self.assertEqual(app.state.session_store.sessions["S-014"].next_seq, 3)

    async def test_credit_endpoint_replays_without_double_credit(self):
        await post(self.start)
        event = deepcopy(self.start)
        event.update(type="SALARY_CREDIT", seq=2, account_id="A-113", amount=5000,
                     customer={"id": "C-113"}, source="Employer")
        del event["config"]
        first = await post(event)
        self.assertEqual(first[0], 200)
        self.assertEqual(first[1]["balance_after"], 85000)
        self.assertEqual(await post(event), first)
        self.assertEqual(app.state.session_store.sessions["S-014"].accounts["A-113"].balance, 85000)

    async def test_client_cannot_supply_a_rule_decision(self):
        await post(self.start)
        event = json.loads(PRACTICE.read_text())["deliveries"][5]["event"]
        event.update(seq=2, decision="APPROVE")
        self.assertEqual(await post(event), (501, {"error": "NOT_IMPLEMENTED"}))
        self.assertEqual(app.state.session_store.sessions["S-014"].accounts["A-113"].balance, 80000)

    async def test_login_and_sim_swap_record_history_once(self):
        deliveries = json.loads(PRACTICE.read_text())["deliveries"]
        await post(self.start)
        for delivery in deliveries[1:4]:
            self.assertEqual(await post(delivery["event"]), (200, ack()))
        self.assertEqual(await post(deliveries[1]["event"]), (200, ack()))
        state = app.state.session_store.sessions["S-014"]
        self.assertEqual([event["type"] for event in state.history],
                         ["SESSION_START", "LOGIN", "LOGIN", "SIM_SWAP"])
        self.assertEqual(state.next_seq, 5)

    async def test_invalid_login_does_not_enter_history_or_consume_seq(self):
        await post(self.start)
        valid = json.loads(PRACTICE.read_text())["deliveries"][1]["event"]
        invalid = deepcopy(valid)
        invalid["success"] = "false"
        self.assertEqual(await post(invalid), (400, {"error": "INVALID_FIELD"}))
        self.assertEqual(len(app.state.session_store.sessions["S-014"].history), 1)
        self.assertEqual(await post(valid), (200, ack()))


if __name__ == "__main__":
    unittest.main()
