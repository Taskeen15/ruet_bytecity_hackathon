import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import unittest

from app import app
from sessions import SessionStore, ack
from tests.test_sessions import post


PRACTICE = Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json"


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app.state.session_store = SessionStore()
        self.deliveries = json.loads(PRACTICE.read_text())["deliveries"]
        self.start = deepcopy(self.deliveries[0]["event"])
        self.start["config"]["rules"]["rules"] = []
        self.start["config"]["accounts"][0]["balance"] = 10000
        await post(self.start)
        self.state = app.state.session_store.sessions["S-014"]

    async def asyncTearDown(self):
        for state in app.state.session_store.sessions.values():
            if state.coordinator is not None:
                state.coordinator.cancel_timer()

    def event(self, seq, kind="TRANSFER", amount=1000, **changes):
        event = deepcopy(self.deliveries[5]["event"])
        ts = (datetime.fromisoformat(self.start["ts"]) + timedelta(seconds=seq)).isoformat()
        event.update(seq=seq, type=kind, amount=amount, ts=ts, received_at=ts)
        if kind == "SALARY_CREDIT":
            event["source"] = "Employer"
        if kind == "REMITTANCE_IN":
            event["source_country"] = "BD"
        event.update(changes)
        return event

    async def test_full_practice_night_with_actual_out_of_order_wave(self):
        app.state.session_store = SessionStore()
        for index in (0, 1):
            delivery = self.deliveries[index]
            self.assertEqual(await post(delivery["event"]), (delivery["status"], delivery["body"]))
        fourth = asyncio.create_task(post(self.deliveries[3]["event"]))
        await asyncio.sleep(0)
        self.assertFalse(fourth.done())
        third_result = await post(self.deliveries[2]["event"])
        self.assertEqual(third_result, (200, ack()))
        self.assertEqual(await fourth, (200, ack()))
        for delivery in self.deliveries[4:]:
            status, body = await post(delivery["event"])
            self.assertEqual(status, delivery["status"])
            for key, value in delivery["body"].items():
                if key != "explanation":
                    self.assertEqual(body[key], value)
        state = app.state.session_store.sessions["S-014"]
        self.assertEqual([event["seq"] for event in state.history], list(range(1, 8)))

    async def test_thirty_reversed_withdrawals_never_overdraw(self):
        events = [self.event(seq) for seq in reversed(range(2, 32))]
        results = await asyncio.wait_for(asyncio.gather(*(post(event) for event in events)), 2)
        answers = {event["seq"]: result for event, result in zip(events, results)}
        for seq in range(2, 32):
            status, body = answers[seq]
            self.assertEqual(status, 200)
            self.assertEqual(body["decision"], "APPROVE" if seq <= 11 else "DECLINE")
            self.assertEqual(body["balance_after"], max(0, 10000 - (seq - 1) * 1000))
        self.assertEqual(self.state.accounts["A-113"].balance, 0)
        self.assertEqual(self.state.next_seq, 32)

    async def test_pending_duplicates_share_exact_response_without_double_credit(self):
        event = self.event(3, "SALARY_CREDIT")
        first = asyncio.create_task(post(event))
        second = asyncio.create_task(post(deepcopy(event)))
        await asyncio.sleep(0)
        self.assertEqual(list(self.state.pending), [3])
        await post(self.event(2, "SALARY_CREDIT"))
        self.assertEqual(await first, await second)
        self.assertEqual(self.state.accounts["A-113"].balance, 12000)
        self.assertEqual(len(self.state.history), 3)

    async def test_pending_and_processed_payload_mismatches_distinguish_json_types(self):
        event = self.event(3, "SALARY_CREDIT", metadata=1)
        waiting = asyncio.create_task(post(event))
        await asyncio.sleep(0)
        changed = dict(event, metadata=True)
        self.assertEqual(await post(changed), (409, {"error": "PAYLOAD_MISMATCH"}))
        await post(self.event(2, "SALARY_CREDIT"))
        await waiting
        self.assertEqual(await post(changed), (409, {"error": "PAYLOAD_MISMATCH"}))
        reordered = dict(reversed(list(event.items())))
        self.assertEqual(await post(reordered), self.state.responses[3])

    async def test_real_gap_timeout_skips_missing_run_and_late_event_is_stale(self):
        loop = asyncio.get_running_loop()
        begin = loop.time()
        status, body = await asyncio.wait_for(post(self.event(1000, "SALARY_CREDIT")), 3)
        self.assertGreaterEqual(loop.time() - begin, 1.4)
        self.assertEqual((status, body["balance_after"]), (200, 11000))
        self.assertEqual(await post(self.event(2, "SALARY_CREDIT")), (409, {"error": "STALE_SEQ"}))
        self.assertEqual([event["seq"] for event in self.state.history], [1, 1000])
        self.assertEqual(self.state.next_seq, 1001)

    async def test_duplicate_and_new_arrivals_do_not_extend_gap_deadline(self):
        self.state.config["gap_timeout_ms"] = 50
        first = asyncio.create_task(post(self.event(3, "SALARY_CREDIT")))
        await asyncio.sleep(0)
        deadline = self.state.coordinator.timer.when()
        duplicate = asyncio.create_task(post(self.event(3, "SALARY_CREDIT")))
        later = asyncio.create_task(post(self.event(5, "SALARY_CREDIT")))
        await asyncio.sleep(0)
        self.assertEqual(self.state.coordinator.timer.when(), deadline)
        results = await asyncio.wait_for(asyncio.gather(first, duplicate, later), 1)
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.state.accounts["A-113"].balance, 12000)
        self.assertEqual([event["seq"] for event in self.state.history], [1, 3, 5])

    async def test_invalid_predecessor_does_not_occupy_slot(self):
        waiting = asyncio.create_task(post(self.event(3, "SALARY_CREDIT")))
        await asyncio.sleep(0)
        self.assertEqual(await post(self.event(2, amount=-1)), (400, {"error": "INVALID_FIELD"}))
        self.assertEqual(self.state.next_seq, 2)
        self.assertNotIn(2, self.state.pending)
        await post(self.event(2, "SALARY_CREDIT"))
        await waiting
        self.assertEqual(self.state.accounts["A-113"].balance, 12000)

    async def test_queued_payment_uses_rules_from_earlier_queued_update(self):
        payment = asyncio.create_task(post(self.event(4)))
        update = self.event(3, "RULES_UPDATE", rules={
            "version": "new", "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": "DECLINE", "priority": 1, "enabled": True,
                       "text": "If the amount is at least 1, then decline it as card testing, and don't check any further rules."}],
        })
        updating = asyncio.create_task(post(update))
        await asyncio.sleep(0)
        await post(self.event(2, "SALARY_CREDIT"))
        self.assertEqual(await updating, (200, ack()))
        status, body = await payment
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "DECLINE")
        self.assertEqual(body["matched_rules"], ["DECLINE"])
        self.assertEqual(body["balance_after"], 11000)

    async def test_earlier_credit_funds_queued_payment(self):
        self.state.accounts["A-113"].balance = 0
        waiting = asyncio.create_task(post(self.event(3)))
        await asyncio.sleep(0)
        await post(self.event(2, "SALARY_CREDIT"))
        status, body = await waiting
        self.assertEqual((status, body["decision"], body["balance_after"]), (200, "APPROVE", 0))

    async def test_one_sessions_gap_does_not_block_another_night(self):
        waiting = asyncio.create_task(post(self.event(3)))
        await asyncio.sleep(0)
        other = deepcopy(self.start)
        other["session_id"] = "second-night"
        await post(other)
        status, body = await asyncio.wait_for(post(self.event(2, session_id="second-night")), 1)
        self.assertEqual((status, body["balance_after"]), (200, 9000))
        self.assertFalse(waiting.done())
        await post(self.event(2, "SALARY_CREDIT"))
        await waiting
        self.assertEqual(self.state.accounts["A-113"].balance, 10000)

    async def test_cancelled_delivery_does_not_cancel_shared_processing(self):
        event = self.event(3, "SALARY_CREDIT")
        cancelled = asyncio.create_task(post(event))
        duplicate = asyncio.create_task(post(event))
        await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        await post(self.event(2, "SALARY_CREDIT"))
        self.assertEqual((await duplicate)[1]["balance_after"], 12000)
        self.assertEqual(await post(event), self.state.responses[3])

    async def test_timer_progresses_even_when_only_waiter_disconnects(self):
        self.state.config["gap_timeout_ms"] = 20
        task = asyncio.create_task(post(self.event(3, "SALARY_CREDIT")))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        self.assertEqual(self.state.accounts["A-113"].balance, 11000)
        self.assertIn(3, self.state.responses)
        self.assertFalse(self.state.pending)

    async def test_pending_failed_update_consumes_turn_and_duplicates_replay_422(self):
        update = self.event(3, "RULES_UPDATE", rules={
            "version": "bad", "default": {"decision": "DECLINE", "reason": "NONE"},
            "rules": [{"id": "bad", "priority": 1, "enabled": True, "text": "Unrecognized syntax."}],
        })
        updating = asyncio.create_task(post(update))
        payment = asyncio.create_task(post(self.event(4)))
        await asyncio.sleep(0)
        await post(self.event(2, "SALARY_CREDIT"))
        self.assertEqual(await updating, (422, {"error": "COMPILATION_FAILED"}))
        self.assertEqual((await payment)[1]["decision"], "APPROVE")
        self.assertEqual(await post(update), (422, {"error": "COMPILATION_FAILED"}))

    async def test_unknown_type_is_rejected_without_starting_gap(self):
        self.assertEqual(await post(self.event(99, "NOT_A_TYPE")), (400, {"error": "UNKNOWN_TYPE"}))
        self.assertFalse(self.state.pending)
        self.assertIsNone(self.state.coordinator)

    async def test_concurrent_internal_transfers_credit_only_approved_payment(self):
        from sessions import Account

        self.state.accounts["A-200"] = Account("C-200", 1000)
        first, second = self.event(2, amount=7000), self.event(3, amount=7000)
        for event in (first, second):
            event["rail"] = "INTERNAL"
            event["counterparty"]["account_id"] = "A-200"
        later, earlier = await asyncio.gather(post(second), post(first))
        self.assertEqual(earlier[1]["decision"], "APPROVE")
        self.assertEqual(later[1]["reason_codes"], ["INSUFFICIENT_FUNDS"])
        self.assertEqual(self.state.accounts["A-113"].balance, 3000)
        self.assertEqual(self.state.accounts["A-200"].balance, 8000)
        await post(first)
        self.assertEqual(self.state.accounts["A-200"].balance, 8000)

    async def test_concurrent_holds_share_hourly_capacity_in_seq_order(self):
        update = self.event(2, "RULES_UPDATE", rules={
            "version": "hold", "default": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"}, "rules": [],
        })
        self.state.config["hold_capacity_per_hour"] = 1
        await post(update)
        later, earlier = await asyncio.gather(post(self.event(4, amount=4000)), post(self.event(3, amount=5000)))
        self.assertEqual(earlier[1]["decision"], "HOLD")
        self.assertEqual(later[1]["decision"], "APPROVE")
        self.assertEqual(later[1]["reason_codes"], ["HOLD_CAPACITY_EXCEEDED"])
        self.assertEqual(self.state.accounts["A-113"].balance, 1000)
        self.assertEqual(list(self.state.open_holds), [3])


if __name__ == "__main__":
    unittest.main()
