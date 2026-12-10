from copy import deepcopy
import json
from pathlib import Path
import unittest

from ledger import RuleOutcome, process_event
from sessions import SessionStore


class LedgerTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json"
        deliveries = json.loads(path.read_text())["deliveries"]
        start = deepcopy(deliveries[0]["event"])
        start["config"]["accounts"].append(
            {"account_id": "A-200", "customer_id": "C-200", "balance": 1000})
        self.store = SessionStore()
        self.store.start(start)
        self.state = self.store.sessions[start["session_id"]]
        self.template = deliveries[5]["event"]

    def event(self, kind="TRANSFER", amount=5000, **changes):
        event = deepcopy(self.template)
        event.update(seq=self.state.next_seq, type=kind, amount=amount)
        event.update(changes)
        return event

    def transfer(self, amount=5000, internal=False, decision="APPROVE", **outcome):
        event = self.event(amount=amount)
        if internal:
            event["rail"] = "INTERNAL"
            event["counterparty"]["account_id"] = "A-200"
        status, body = process_event(self.state, event, RuleOutcome(decision, **outcome))
        self.assertEqual(status, 200)
        return event, body

    def verdict(self, ref, verdict):
        return process_event(self.state, self.event("ANALYST_VERDICT", ref_seq=ref, verdict=verdict))

    def test_credits_bypass_freeze(self):
        self.state.frozen_accounts.add("A-113")
        for kind in ("SALARY_CREDIT", "REMITTANCE_IN"):
            status, body = process_event(self.state, self.event(kind))
            self.assertEqual(status, 200)
            self.assertEqual(body["decision"], "APPROVE")
            self.assertEqual(body["matched_rules"], [])
        self.assertEqual(self.state.accounts["A-113"].balance, 90000)

    def test_internal_approval_moves_money_once_and_replays_original_balance(self):
        event, first = self.transfer(internal=True)
        self.assertEqual(first["balance_after"], 75000)
        self.assertEqual(self.state.accounts["A-200"].balance, 6000)
        self.transfer(amount=1000)
        self.assertEqual(process_event(self.state, event), (200, first))
        self.assertEqual(self.state.accounts["A-113"].balance, 74000)
        self.assertEqual(self.state.accounts["A-200"].balance, 6000)

    def test_decline_does_not_move_money_but_enters_history(self):
        _, body = self.transfer(internal=True, decision="DECLINE")
        self.assertEqual(body["balance_after"], 80000)
        self.assertEqual(self.state.accounts["A-200"].balance, 1000)
        self.assertEqual(len(self.state.history), 2)

    def test_hold_legit_captures_without_second_debit(self):
        event, body = self.transfer(internal=True, decision="HOLD")
        self.assertEqual(body["balance_after"], 75000)
        self.assertEqual(self.state.accounts["A-200"].balance, 1000)
        self.assertEqual(self.verdict(event["seq"], "LEGIT")[0], 200)
        self.assertEqual(self.state.accounts["A-113"].balance, 75000)
        self.assertEqual(self.state.accounts["A-200"].balance, 6000)
        self.verdict(event["seq"], "LEGIT")
        self.assertEqual(self.state.accounts["A-200"].balance, 6000)
        self.assertFalse(self.state.open_holds)

    def test_fraud_releases_hold_once_and_marks_recipient(self):
        event, _ = self.transfer(internal=True, decision="HOLD")
        verdict = self.event("ANALYST_VERDICT", ref_seq=event["seq"], verdict="FRAUD")
        first = process_event(self.state, verdict)
        self.assertEqual(process_event(self.state, verdict), first)
        self.verdict(event["seq"], "FRAUD")
        self.assertEqual(self.state.accounts["A-113"].balance, 80000)
        self.assertEqual(self.state.accounts["A-200"].balance, 1000)
        self.assertEqual(self.state.confirmed_fraud_payees, {"A-200"})

    def test_fraud_marks_payee_even_when_transfer_was_approved_or_declined(self):
        for decision in ("APPROVE", "DECLINE"):
            event, _ = self.transfer(decision=decision)
            before = self.state.accounts["A-113"].balance
            self.verdict(event["seq"], "FRAUD")
            self.assertEqual(self.state.accounts["A-113"].balance, before)
            self.assertIn("X-771", self.state.confirmed_fraud_payees)

    def test_verdict_for_missing_future_or_non_money_event_has_no_effect(self):
        self.verdict(999, "FRAUD")
        self.verdict(1, "FRAUD")
        self.assertEqual(self.state.accounts["A-113"].balance, 80000)
        self.assertFalse(self.state.confirmed_fraud_payees)

    def test_capacity_is_not_restored_and_resets_at_next_clock_hour(self):
        self.state.config["hold_capacity_per_hour"] = 1
        event, _ = self.transfer(decision="HOLD")
        self.verdict(event["seq"], "FRAUD")
        _, body = self.transfer(decision="HOLD", matched_rules=["R-HOLD"], facts={"f.example": 1})
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(body["reason_codes"], ["HOLD_CAPACITY_EXCEEDED"])
        self.assertEqual(body["matched_rules"], ["R-HOLD"])
        self.assertEqual(body["facts"], {"f.example": 1})
        self.assertEqual(self.state.holds_by_hour["2026-12-10T23"], 1)
        next_hour = self.event(ts="2026-12-11T00:00:00+06:00")
        _, body = process_event(self.state, next_hour, RuleOutcome("HOLD"))
        self.assertEqual(body["decision"], "HOLD")
        self.assertEqual(self.state.holds_by_hour["2026-12-11T00"], 1)

    def test_capacity_overflow_credits_internal_recipient(self):
        self.state.config["hold_capacity_per_hour"] = 0
        _, body = self.transfer(internal=True, decision="HOLD", freeze=True)
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(self.state.accounts["A-200"].balance, 6000)
        self.assertFalse(self.state.open_holds)
        self.assertFalse(self.state.frozen_accounts)

    def test_freeze_blocks_later_debits_before_funds_check(self):
        _, first = self.transfer(decision="DECLINE", freeze=True)
        self.assertEqual(first["actions"], [{"type": "FREEZE", "account_id": "A-113"}])
        _, body = process_event(self.state, self.event(amount=100000))
        self.assertEqual(body["reason_codes"], ["ACCOUNT_FROZEN"])
        self.assertEqual(body["matched_rules"], [])
        self.assertEqual(body["actions"], [])

    def test_insufficient_funds_and_exact_balance(self):
        for kind in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"):
            _, body = process_event(self.state, self.event(kind, amount=80001))
            self.assertEqual(body["reason_codes"], ["INSUFFICIENT_FUNDS"])
        _, body = self.transfer(amount=80000)
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(body["balance_after"], 0)

    def test_all_debit_kinds_reserve_and_release(self):
        for kind in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"):
            event = self.event(kind)
            _, body = process_event(self.state, event, RuleOutcome("HOLD"))
            self.assertEqual(body["balance_after"], 75000)
            self.verdict(event["seq"], "FRAUD")
            self.assertEqual(self.state.accounts["A-113"].balance, 80000)

    def test_bad_amount_and_unknown_internal_recipient_leave_no_effect(self):
        for amount in (0, -1, True, "5000"):
            self.assertEqual(process_event(self.state, self.event(amount=amount))[0], 400)
        event = self.event(rail="INTERNAL")
        event["counterparty"]["account_id"] = "A-missing"
        self.assertEqual(process_event(self.state, event), (400, {"error": "UNKNOWN_ACCOUNT"}))
        self.assertEqual(self.state.next_seq, 2)
        self.assertEqual(len(self.state.history), 1)
        self.assertEqual(self.state.accounts["A-113"].balance, 80000)

    def test_changed_duplicate_and_unready_processing_leave_state_unchanged(self):
        event, _ = self.transfer()
        changed = deepcopy(event)
        changed["amount"] = 100
        self.assertEqual(process_event(self.state, changed), (409, {"error": "PAYLOAD_MISMATCH"}))
        self.assertEqual(process_event(self.state, self.event())[0], 501)
        future = self.event("SALARY_CREDIT", seq=99)
        self.assertEqual(process_event(self.state, future)[0], 501)
        self.assertEqual(self.state.accounts["A-113"].balance, 75000)
        self.assertEqual(self.state.next_seq, 3)


if __name__ == "__main__":
    unittest.main()
