from copy import deepcopy
from datetime import datetime, timedelta
from functools import partial
import json
from pathlib import Path
import unittest

from facts import BUILT_INS, LATEST, WINDOWS, compute_facts, evaluate_session_rules
from ledger import RuleOutcome, process_event
from rule_engine import FEATURES
from sessions import SessionStore


PRACTICE = Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json"


class FactTests(unittest.TestCase):
    def setUp(self):
        self.deliveries = json.loads(PRACTICE.read_text())["deliveries"]
        self.store = SessionStore()
        self.store.start(self.deliveries[0]["event"])
        self.state = self.store.sessions["S-014"]
        self.current = deepcopy(self.deliveries[5]["event"])
        self.current.update(seq=100, ts="2026-12-11T01:00:00+06:00", amount=20000,
                            card_id="K-1", device_id="D-1", geo="Rajshahi")

    def past(self, kind, time, **changes):
        event = deepcopy(self.current)
        event.update(type=kind, seq=len(self.state.history) + 1, ts=f"2026-12-11T{time}+06:00")
        event.update(changes)
        self.state.history.append(event)
        return event

    def value(self, name, current=None):
        return compute_facts(self.state, current or self.current, [name]).get(name)

    def test_every_published_feature_has_a_definition(self):
        self.assertEqual(FEATURES, WINDOWS.keys() | LATEST.keys())

    def test_all_features_against_a_mixed_history(self):
        self.past("LOGIN", "00:50:00", success=False, amount=7)
        self.past("TRANSFER", "00:52:00", amount=10000, memo="transfer")
        self.past("MFS_CASHOUT", "00:53:00", amount=3000, agent_id="G-1", memo="cash")
        self.past("CARD_TXN", "00:54:00", amount=100)
        self.past("BILL_PAY", "00:55:00", amount=200)
        self.past("LOGIN", "00:56:00", device_id="D-2", success=False, amount=None)
        self.past("LOGIN", "00:57:00", success=True, amount=None)
        self.past("SIM_SWAP", "00:58:01")
        self.past("PASSWORD_RESET", "00:58:10", method="SMS_OTP")
        self.past("DEVICE_CHANGE", "00:59:00", new_device_id="D-3")
        self.past("BENEFICIARY_ADD", "00:59:01", beneficiary={"account_id": "X-771"})
        expected = {
            "f.agents_90m": 1, "f.bills_20m": 1, "f.card_30m": 1,
            "f.card_cnt_5m": 0, "f.card_count_10m": 1, "f.card_max_120m": 100,
            "f.card_max_30m": 100, "f.card_txn_15m": 1, "f.cash_count_60m": 1,
            "f.cash_max_45m": 3000, "f.cashouts_10m": 1, "f.cp_senders_30m": 1,
            "f.cust_amt_60m": 10007, "f.dev_big_60m": 1, "f.dev_fail_30m": 1,
            "f.dev_people_60m": 1, "f.devices_60m": 2, "f.failed_25m": 2,
            "f.last_memo": "transfer", "f.last_out_memo": "cash",
            "f.last_reset_method": "SMS_OTP", "f.mins_since_device_change": 1,
            "f.mins_since_fail": 4, "f.mins_since_login": 3, "f.mins_since_out": 5,
            "f.mins_since_reset": 1, "f.mins_since_sim_swap": 1, "f.new_device": "D-3",
            "f.out_cnt_60m": 4, "f.out_new_sum_90m": 10000, "f.out_sum_30m_inc": 33300,
            "f.payers_60m": 1, "f.senders_15m": 1, "f.senders_to_cp_60m": 1,
            "f.small_card_10m": 1, "f.tr_max_60m": 10000,
        }
        expected.update({f"f.failed_logins_{n}m": 2 for n in (20, 30, 45, 60)})
        expected.update({f"f.out_count_{n}m": 4 for n in (10, 15, 20, 25, 30)})
        expected.update({f"f.out_sum_{n}m": 13300 for n in (15, 30, 60, 90)})
        self.assertEqual(set(expected), FEATURES)
        actual = compute_facts(self.state, self.current, expected)
        for name, value in expected.items():
            with self.subTest(feature=name):
                self.assertEqual(actual[name], value)
        builtins = compute_facts(self.state, self.current, BUILT_INS)
        self.assertEqual(builtins, {
            "account.balance": 80000, "txn.hour": 1, "txn.geo_is_home": True,
            "txn.amount_pct_of_monthly_avg": 66, "counterparty.is_new": True,
            "counterparty.first_seen_days": None, "counterparty.confirmed_fraud": False,
            "counterparty.mins_since_beneficiary_add": 0,
        })

    def test_each_parameterized_window_includes_exact_boundary_only(self):
        for family, windows in (("f.failed_logins", (20, 30, 45, 60)),
                                ("f.out_count", (10, 15, 20, 25, 30)),
                                ("f.out_sum", (15, 30, 60, 90))):
            for minutes in windows:
                self.state.history = self.state.history[:1]
                boundary = datetime.fromisoformat(self.current["ts"]) - timedelta(minutes=minutes)
                kind = "LOGIN" if family == "f.failed_logins" else "TRANSFER"
                for offset in (0, -1, 1):
                    event = deepcopy(self.current)
                    event.update(seq=len(self.state.history) + 1, type=kind, amount=50, success=False,
                                 ts=(boundary + timedelta(seconds=offset)).isoformat())
                    self.state.history.append(event)
                with self.subTest(family=family, minutes=minutes):
                    self.assertEqual(self.value(f"{family}_{minutes}m"), 100 if family == "f.out_sum" else 2)

    def test_current_event_inclusion_and_distinct_senders(self):
        self.past("TRANSFER", "00:55:00", account_id="A-other", amount=500)
        self.assertEqual(self.value("f.payers_60m"), 1)
        self.assertEqual(self.value("f.senders_15m"), 2)
        self.assertEqual(self.value("f.cp_senders_30m"), 2)
        self.assertEqual(self.value("f.senders_to_cp_60m"), 2)
        self.assertEqual(self.value("f.out_count_10m"), 0)
        self.assertEqual(self.value("f.out_sum_30m_inc"), 20000)
        card = dict(self.current, type="CARD_TXN")
        self.assertEqual(self.value("f.card_max_120m", card), 20000)
        self.assertIsNone(self.value("f.card_max_30m", card))
        cash = dict(self.current, type="MFS_CASHOUT", agent_id="G-new")
        self.assertEqual(self.value("f.agents_90m", cash), 1)
        self.assertEqual(self.value("f.cashouts_10m", cash), 0)

    def test_distinct_values_and_keys_are_type_sensitive(self):
        for agent in (1, True, "1", "1", None):
            self.past("MFS_CASHOUT", "00:59:00", agent_id=agent)
        self.assertEqual(self.value("f.agents_90m"), 3)
        self.state.history = self.state.history[:1]
        self.past("LOGIN", "00:59:00", device_id=1, success=False)
        self.current["device_id"] = True
        self.assertEqual(self.value("f.dev_fail_30m"), 0)

    def test_key_scope_and_missing_keys(self):
        self.past("LOGIN", "00:59:00", customer={"id": "C-other"}, success=False)
        self.assertEqual(self.value("f.failed_logins_45m"), 0)
        self.assertEqual(self.value("f.dev_fail_30m"), 1)
        self.past("MFS_CASHOUT", "00:59:01", account_id="A-other")
        self.assertEqual(self.value("f.cashouts_10m"), 0)
        self.assertEqual(self.value("f.cash_count_60m"), 1)
        current = deepcopy(self.current)
        del current["device_id"]
        self.assertIsNone(self.value("f.dev_fail_30m", current))
        del current["card_id"]
        self.assertIsNone(self.value("f.card_count_10m", current))

    def test_latest_missing_does_not_fall_back_and_since_floors_seconds(self):
        self.past("TRANSFER", "00:55:00", memo="older")
        latest = self.past("TRANSFER", "00:58:01")
        latest.pop("memo", None)
        self.assertIsNone(self.value("f.last_memo"))
        self.assertIsNone(self.value("f.last_out_memo"))
        self.assertEqual(self.value("f.mins_since_out"), 1)
        latest["memo"] = ""
        self.assertEqual(self.value("f.last_memo"), "")
        self.past("PASSWORD_RESET", "00:59:00", method="older")
        latest = self.past("PASSWORD_RESET", "00:59:01")
        latest.pop("method", None)
        self.assertIsNone(self.value("f.last_reset_method"))

    def test_filters_and_new_payee_sum_follow_fields_exactly(self):
        self.past("CARD_TXN", "00:59:00", amount=100)
        self.past("CARD_TXN", "00:59:01", amount=101)
        self.assertEqual(self.value("f.small_card_10m"), 1)
        self.past("TRANSFER", "00:59:02", amount=9999)
        self.past("TRANSFER", "00:59:03", amount=10000)
        self.assertEqual(self.value("f.dev_big_60m"), 1)
        self.state.history = self.state.history[:1]
        self.past("TRANSFER", "00:59:00", amount=10, counterparty={"account_id": "X-old", "first_seen": "2026-12-01"})
        self.past("TRANSFER", "00:59:01", amount=20, counterparty={"account_id": "X-new", "first_seen": None})
        self.past("TRANSFER", "00:59:02", amount=30, counterparty={"account_id": "X-missing"})
        self.assertEqual(self.value("f.out_new_sum_90m"), 50)

    def test_builtins_calendar_days_zero_average_and_beneficiary_scope(self):
        self.current["counterparty"]["first_seen"] = "2026-12-10"
        self.assertEqual(self.value("counterparty.first_seen_days"), 1)
        self.assertFalse(self.value("counterparty.is_new"))
        self.current["customer"]["avg_monthly_out"] = 0
        self.assertEqual(self.value("txn.amount_pct_of_monthly_avg"), 2000000)
        self.state.confirmed_fraud_payees.add("X-771")
        self.assertTrue(self.value("counterparty.confirmed_fraud"))
        self.past("BENEFICIARY_ADD", "00:55:00", beneficiary={"account_id": "X-771"})
        self.past("BENEFICIARY_ADD", "00:58:00", customer={"id": "C-other"}, beneficiary={"account_id": "X-771"})
        self.past("BENEFICIARY_ADD", "00:59:00", beneficiary={"account_id": "X-other"})
        self.assertEqual(self.value("counterparty.mins_since_beneficiary_add"), 5)
        card = dict(self.current, type="CARD_TXN")
        self.assertIsNone(self.value("counterparty.is_new", card))
        card.pop("geo")
        self.assertIsNone(self.value("txn.geo_is_home", card))

    def test_empty_history_and_undefined_features(self):
        self.assertEqual(self.value("f.out_count_10m"), 0)
        self.assertEqual(self.value("f.out_sum_30m"), 0)
        self.assertIsNone(self.value("f.tr_max_60m"))
        self.assertIsNone(self.value("f.mins_since_sim_swap"))
        self.assertEqual(compute_facts(self.state, self.current, ["f.out_count_999m", "risk_score"]), {})

    def test_event_time_controls_windows_and_dhaka_clock(self):
        self.past("LOGIN", "00:15:00", success=False)
        self.current["received_at"] = "2026-12-12T12:00:00+06:00"
        self.assertEqual(self.value("f.failed_logins_45m"), 1)
        self.assertEqual(self.value("txn.hour"), 1)
        self.current["customer"]["avg_monthly_out"] = 3
        self.current["amount"] = 2**60 + 7
        self.assertEqual(self.value("txn.amount_pct_of_monthly_avg"), (2**60 + 7) * 100 // 3)

    def test_future_or_current_seq_cannot_enter_earlier_history(self):
        self.past("TRANSFER", "00:59:00", seq=100)
        self.past("TRANSFER", "00:59:01", seq=101)
        self.assertEqual(self.value("f.out_count_10m"), 0)
        self.assertEqual(self.value("f.out_sum_30m_inc"), 20000)

    def test_card_scope_and_payee_scope_are_independent_of_customer(self):
        self.past("CARD_TXN", "00:59:00", card_id="other-card")
        self.past("CARD_TXN", "00:59:01", customer={"id": "other-customer"})
        self.assertEqual(self.value("f.card_count_10m"), 1)
        self.past("TRANSFER", "00:59:02", account_id="A-other", counterparty={"account_id": "X-other"})
        self.assertEqual(self.value("f.payers_60m"), 0)
        self.past("TRANSFER", "00:59:03", account_id="A-other", customer={"id": "other-customer"})
        self.assertEqual(self.value("f.payers_60m"), 1)

    def test_computed_reporting_includes_after_stop_and_excludes_disabled(self):
        self.past("LOGIN", "00:59:00", success=False)
        compiled = {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
            {"id": "stop", "priority": 1, "enabled": True, "stop": True,
             "when": {"all": []}, "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"}},
            {"id": "later", "priority": 2, "enabled": True, "stop": False,
             "when": {"fact": "f.failed_logins_45m", "op": "gte", "value": 1},
             "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER"}},
            {"id": "disabled", "priority": 3, "enabled": False, "stop": False,
             "when": {"fact": "account.balance", "op": "gte", "value": 1},
             "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER"}},
        ]}
        result = evaluate_session_rules(self.state, self.current, compiled)
        self.assertEqual(result.matched_rules, ["stop"])
        self.assertEqual(result.facts, {"f.failed_logins_45m": 1})
        self.assertEqual(self.state.accounts["A-113"].balance, 80000)

    def test_rule_balance_fact_is_captured_before_hold_reservation(self):
        compiled = {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
            {"id": "hold", "priority": 1, "enabled": True, "stop": True,
             "when": {"fact": "account.balance", "op": "gte", "value": 80000},
             "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"}},
        ]}
        event = dict(self.current, seq=2)
        _, body = process_event(self.state, event,
                                rule_evaluator=partial(evaluate_session_rules, compiled_rules=compiled))
        self.assertEqual(body["facts"], {"account.balance": 80000})
        self.assertEqual(body["balance_after"], 60000)

    def test_declined_history_counts_but_invalid_and_duplicate_do_not(self):
        event = deepcopy(self.current)
        event.update(seq=2)
        outcome = RuleOutcome("DECLINE")
        self.assertEqual(process_event(self.state, event, outcome)[0], 200)
        self.assertEqual(process_event(self.state, event, outcome)[0], 200)
        invalid = dict(event, seq=3, amount=-1)
        self.assertEqual(process_event(self.state, invalid, outcome)[0], 400)
        current = dict(self.current, seq=3, ts="2026-12-11T01:01:00+06:00")
        self.assertEqual(self.value("f.out_count_10m", current), 1)
        self.assertEqual(self.value("account.balance", current), 80000)

    def test_practice_facts_are_calculated_from_history_before_new_rules(self):
        for delivery in self.deliveries[1:4]:
            self.assertEqual(process_event(self.state, delivery["event"])[0], 200)
        # English compilation is Step 6. Supply the documented compiled R-2 here.
        self.state.history.append(deepcopy(self.deliveries[4]["event"]))
        self.state.next_seq = 6
        condition = lambda fact, op, value: {"fact": fact, "op": op, "value": value}
        sim = condition("f.mins_since_sim_swap", "lte", 60)
        compiled = {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
            {"id": "R-ATO-02", "priority": 10, "enabled": True, "stop": True,
             "when": {"all": [sim, condition("counterparty.is_new", "eq", True),
                               {"any": [condition("event.amount", "gte", 50000),
                                        condition("f.out_count_10m", "gte", 1)]}]},
             "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}},
            {"id": "R-ATO-03", "priority": 20, "enabled": True, "stop": False,
             "when": {"all": [sim, condition("f.failed_logins_45m", "gte", 2)]},
             "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"}},
        ]}
        event = self.deliveries[5]["event"]
        evaluator = partial(evaluate_session_rules, compiled_rules=compiled)
        status, body = process_event(self.state, event, rule_evaluator=evaluator)
        self.assertEqual(status, 200)
        for key in ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"):
            self.assertEqual(body[key], self.deliveries[5]["body"][key])
        self.assertEqual(body["facts"]["f.failed_logins_45m"], 2)


if __name__ == "__main__":
    unittest.main()
