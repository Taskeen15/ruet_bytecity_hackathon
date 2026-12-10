from copy import deepcopy
import json
from itertools import permutations
from pathlib import Path
import unittest

from ledger import process_event
from rule_engine import (
    compare, condition_matches, evaluate_rules,
    match_rules, resolve_fact,
)
from sessions import SessionStore


def leaf(fact="event.amount", op="gte", value=50000):
    return {"fact": fact, "op": op, "value": value}


def rule(rule_id="R-1", condition=None, decision="DECLINE", priority=10,
         enabled=True, stop=True, freeze=False, reason="ACCOUNT_TAKEOVER"):
    return {
        "id": rule_id, "priority": priority, "enabled": enabled,
        "when": condition if condition is not None else leaf(),
        "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop,
    }


def ruleset(*rules):
    return {"version": "test", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": list(rules)}


class OperatorTests(unittest.TestCase):
    def test_numeric_boundaries_and_large_integers(self):
        for op, value, expected in (
            ("gt", 10, False), ("gte", 10, True), ("lt", 10, False), ("lte", 10, True),
            ("gt", 9, True), ("gte", 11, False), ("lt", 11, True), ("lte", 9, False),
        ):
            with self.subTest(op=op, value=value):
                self.assertEqual(compare(10, op, value), expected)
        self.assertTrue(compare(2**60, "gte", 2**60))

    def test_missing_is_false_even_for_negative_operators(self):
        for op in ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any"):
            with self.subTest(op=op):
                self.assertFalse(compare(None, op, [] if op in ("in", "not_in", "contains_any") else 1))
        self.assertTrue(compare(None, "is_missing", "ignored"))
        self.assertFalse(compare("", "is_missing", None))

    def test_types_are_strict_including_negative_comparisons(self):
        for op in ("eq", "neq", "gt", "gte", "lt", "lte"):
            self.assertFalse(compare(True, op, 1))
            self.assertFalse(compare("7000", op, 7000))
        self.assertFalse(compare(True, "in", [1]))
        self.assertTrue(compare(True, "not_in", [1]))
        self.assertTrue(compare(True, "eq", True))
        self.assertTrue(compare(1, "neq", 2))
        self.assertFalse(compare({}, "neq", {}))
        self.assertFalse(compare([], "not_in", []))

    def test_exact_strings_and_membership(self):
        self.assertTrue(compare("BD", "eq", "BD"))
        self.assertFalse(compare("BD", "eq", "bd"))
        self.assertFalse(compare("BD", "eq", " BD"))
        self.assertTrue(compare("BD", "in", [1, "BD"]))
        self.assertFalse(compare("BD", "in", []))
        self.assertTrue(compare("BD", "not_in", []))

    def test_contains_normalizes_unicode_and_lowercases(self):
        self.assertTrue(compare("SEND CASH", "contains_any", ["cash"]))
        self.assertTrue(compare("cafe\u0301", "contains_any", ["CAFÉ"]))
        self.assertTrue(compare("টাকা পাঠান", "contains_any", ["টাকা"]))
        self.assertTrue(compare("", "contains_any", [""]))
        self.assertFalse(compare("cash", "contains_any", []))
        self.assertFalse(compare(123, "contains_any", ["123"]))
        # The specification says lower-case, not Unicode casefold.
        self.assertFalse(compare("straße", "contains_any", ["STRASSE"]))

    def test_nested_groups_and_empty_groups(self):
        resolve = lambda name: {"event.amount": 50000, "counterparty.is_new": True}.get(name)
        condition = {"all": [leaf(), {"any": [leaf(value=99999), leaf("counterparty.is_new", "eq", True)]}]}
        self.assertTrue(condition_matches(condition, resolve))
        self.assertTrue(condition_matches({"all": []}, resolve))
        self.assertFalse(condition_matches({"any": []}, resolve))
        self.assertTrue(condition_matches({"not": leaf("unknown", "neq", 1)}, resolve))

    def test_paths_missing_null_empty_and_no_array_indexing(self):
        event = {"customer": {"id": "C-1"}, "memo": "", "device_id": None, "items": ["secret"]}
        self.assertEqual(resolve_fact("event.customer.id", event, {}), "C-1")
        self.assertEqual(resolve_fact("event.memo", event, {}), "")
        for name in ("event.device_id", "event.merchant.country", "event.items.0"):
            self.assertIsNone(resolve_fact(name, event, {}))
        self.assertIsNone(resolve_fact("f.out_count_999m", {}, {"f.out_count_999m": 100}))
        self.assertIsNone(resolve_fact("risk_score", {}, {"risk_score": 100}))


class RuleTests(unittest.TestCase):
    def test_default_is_used_only_when_no_rule_matches(self):
        result = evaluate_rules(ruleset(rule()), {"amount": 49999})
        self.assertEqual((result.decision, result.reason_codes, result.matched_rules), ("APPROVE", ["NONE"], []))
        self.assertEqual(evaluate_rules(ruleset(), {}).decision, "APPROVE")
        result = evaluate_rules(ruleset(rule(decision="APPROVE", reason="CARD_TESTING")), {"amount": 50000})
        self.assertEqual(result.reason_codes, ["CARD_TESTING"])

    def test_priority_then_codepoint_order_and_disabled_rules(self):
        compiled = ruleset(rule("B", priority=20), rule("a"), rule("A"),
                           rule("DISABLED", priority=0, enabled=False))
        result = evaluate_rules(compiled, {"amount": 50000})
        self.assertEqual(result.matched_rules, ["A"])

    def test_nonmatching_stop_does_not_stop_and_matching_continue_continues(self):
        compiled = ruleset(rule("miss", condition=leaf(value=99999), priority=0),
                           rule("first", stop=False), rule("second", priority=20),
                           rule("unreached", priority=30))
        result = match_rules(compiled, {"amount": 50000})
        self.assertEqual([r["id"] for r in result.matches], ["first", "second"])

    def test_facts_include_unreached_and_short_circuited_enabled_rules(self):
        compiled = ruleset(
            rule("first", condition={"any": [leaf(), leaf("f.failed_logins_45m", "gte", 2)]}),
            rule("unreached", condition=leaf("counterparty.is_new", "eq", True), priority=20),
            rule("disabled", condition=leaf("account.balance", "gte", 1), enabled=False),
            rule("unknown", condition=leaf("f.out_count_999m", "gte", 1), priority=30),
        )
        result = evaluate_rules(compiled, {"amount": 50000}, {"counterparty.is_new": True, "account.balance": 80000})
        self.assertEqual(result.facts, {"f.failed_logins_45m": None, "counterparty.is_new": True})
        self.assertEqual(result.matched_rules, ["first"])

    def test_strongest_decision_wins_in_every_evaluation_order(self):
        for order in permutations(("APPROVE", "HOLD", "DECLINE")):
            compiled = ruleset(*(rule(decision, decision=decision, priority=i, stop=False)
                                 for i, decision in enumerate(order)))
            with self.subTest(order=order):
                result = evaluate_rules(compiled, {"amount": 50000})
                self.assertEqual(result.decision, "DECLINE")
                self.assertEqual(result.matched_rules, list(order))
        compiled = ruleset(rule("hold", decision="HOLD", stop=False),
                           rule("approve", decision="APPROVE", priority=20))
        self.assertEqual(evaluate_rules(compiled, {"amount": 50000}).decision, "HOLD")

    def test_combination_deduplicates_reasons_and_keeps_metadata(self):
        compiled = ruleset(rule("hold", decision="HOLD", stop=False),
                           rule("decline", priority=20, freeze=True))
        result = evaluate_rules(compiled, {"amount": 50000})
        self.assertEqual(result.matched_rules, ["hold", "decline"])
        self.assertEqual(result.reason_codes, ["ACCOUNT_TAKEOVER"])
        self.assertTrue(result.freeze)

    def test_all_matched_reasons_retained_in_order_without_none(self):
        compiled = ruleset(
            rule("approve", decision="APPROVE", reason="NONE", priority=0, stop=False),
            rule("hold", decision="HOLD", reason="CARD_TESTING", stop=False),
            rule("decline", priority=20, reason="ACCOUNT_TAKEOVER", stop=False),
            rule("repeat", priority=30, reason="CARD_TESTING"),
        )
        result = evaluate_rules(compiled, {"amount": 50000})
        self.assertEqual(result.reason_codes, ["CARD_TESTING", "ACCOUNT_TAKEOVER"])
        compiled["rules"] = [rule("one", reason="NONE", stop=False), rule("two", reason="NONE")]
        self.assertEqual(evaluate_rules(compiled, {"amount": 50000}).reason_codes, ["NONE"])

    def test_stop_limits_matches_but_does_not_override_earlier_decline(self):
        compiled = ruleset(rule("decline", stop=False, freeze=True),
                           rule("approve-stop", decision="APPROVE", priority=20),
                           rule("unreached", priority=30, reason="CARD_TESTING"))
        result = evaluate_rules(compiled, {"amount": 50000})
        self.assertEqual(result.decision, "DECLINE")
        self.assertEqual(result.matched_rules, ["decline", "approve-stop"])
        self.assertEqual(result.reason_codes, ["ACCOUNT_TAKEOVER"])
        self.assertTrue(result.freeze)
        compiled = ruleset(rule("approve-stop", decision="APPROVE"),
                           rule("unreached-decline", priority=20, freeze=True))
        result = evaluate_rules(compiled, {"amount": 50000})
        self.assertEqual(result.decision, "APPROVE")
        self.assertFalse(result.freeze)

    def test_default_does_not_compete_with_matched_rules(self):
        compiled = ruleset(rule(decision="APPROVE", reason="NONE"))
        compiled["default"] = {"decision": "DECLINE", "reason": "CARD_TESTING"}
        self.assertEqual(evaluate_rules(compiled, {"amount": 50000}).decision, "APPROVE")
        self.assertEqual(evaluate_rules(compiled, {"amount": 49999}).decision, "DECLINE")

    def test_freeze_flag_comes_only_from_matched_decline_rules(self):
        result = evaluate_rules(ruleset(rule(freeze=True)), {"amount": 50000})
        self.assertTrue(result.freeze)
        result = evaluate_rules(ruleset(rule(freeze=True, enabled=False)), {"amount": 50000})
        self.assertFalse(result.freeze)

    def test_inputs_and_cached_facts_are_not_mutated(self):
        compiled = ruleset(rule(condition=leaf("counterparty.is_new", "eq", True)))
        facts = {"counterparty.is_new": True}
        original = deepcopy(compiled)
        result = evaluate_rules(compiled, {}, facts)
        result.matched_rules.clear()
        result.facts.clear()
        self.assertEqual(compiled, original)
        self.assertEqual(facts, {"counterparty.is_new": True})

    def test_practice_structured_rules_match_expected_hold(self):
        condition = {"all": [
            leaf("f.mins_since_sim_swap", "lte", 60),
            leaf("counterparty.is_new", "eq", True),
            {"any": [leaf(), leaf("f.out_count_10m", "gte", 1)]},
        ]}
        hold = {"all": [leaf("f.failed_logins_45m", "gte", 2), leaf("f.mins_since_sim_swap", "lte", 60)]}
        compiled = ruleset(rule("R-ATO-02", condition=condition, freeze=True),
                           rule("R-ATO-03", condition=hold, decision="HOLD", priority=20, stop=False))
        path = Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json"
        deliveries = json.loads(path.read_text())["deliveries"]
        store = SessionStore()
        store.start(deliveries[0]["event"])
        state = store.sessions["S-014"]
        event = deepcopy(deliveries[5]["event"])
        event["seq"] = 2  # Ordering/history ingestion is implemented in later steps.
        facts = deliveries[5]["body"]["facts"]
        evaluator = lambda state, event: evaluate_rules(compiled, event, facts)
        status, body = process_event(state, event, rule_evaluator=evaluator)
        self.assertEqual(status, 200)
        expected = deliveries[5]["body"]
        for key in ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts"):
            self.assertEqual(body[key], expected[key])

    def test_pipeline_does_not_call_rules_for_credit_freeze_or_insufficient_funds(self):
        path = Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json"
        deliveries = json.loads(path.read_text())["deliveries"]
        store = SessionStore()
        store.start(deliveries[0]["event"])
        state = store.sessions["S-014"]

        def forbidden(*args):
            self.fail("Rules must not run before ledger prechecks")

        event = deepcopy(deliveries[5]["event"])
        event.update(seq=2, type="SALARY_CREDIT")
        self.assertEqual(process_event(state, event, rule_evaluator=forbidden)[0], 200)
        event.update(seq=3, type="TRANSFER", amount=999999)
        self.assertEqual(process_event(state, event, rule_evaluator=forbidden)[1]["reason_codes"], ["INSUFFICIENT_FUNDS"])
        state.frozen_accounts.add("A-113")
        event["seq"] = 4
        self.assertEqual(process_event(state, event, rule_evaluator=forbidden)[1]["reason_codes"], ["ACCOUNT_FROZEN"])


if __name__ == "__main__":
    unittest.main()
