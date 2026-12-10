from copy import deepcopy
from itertools import product
import json
from pathlib import Path
import unittest

from compiler import CompilationError, compile_rule, compile_ruleset
from rule_engine import BUILT_INS, FEATURES, evaluate_rules


PRACTICE = Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json"


def english(condition, decision="hold it as an account takeover", stop="keep checking the rest"):
    return {"id": "R-test", "priority": 10, "enabled": True,
            "text": f"If {condition}, then {decision}, and {stop}."}


class CompilerTests(unittest.TestCase):
    def compile(self, condition):
        return compile_rule(english(condition))["when"]

    def test_both_practice_wordings_compile_to_same_condition(self):
        deliveries = json.loads(PRACTICE.read_text())["deliveries"]
        initial = compile_ruleset(deliveries[0]["event"]["config"]["rules"])
        update = compile_ruleset(deliveries[4]["event"]["rules"])
        self.assertEqual(initial["rules"][0]["when"], update["rules"][0]["when"])
        condition = initial["rules"][0]["when"]
        self.assertEqual(condition["all"][0], {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60})
        self.assertEqual(condition["all"][2]["any"][1], {"fact": "f.out_count_10m", "op": "gte", "value": 1})
        self.assertTrue(initial["rules"][0]["then"]["freeze"])
        self.assertTrue(initial["rules"][0]["stop"])

    def test_comparison_boundaries_and_typed_values(self):
        for expression, op, value in (
            ("at least 50000", "gte", 50000), ("50000 Taka or more", "gte", 50000),
            ("no more than 60", "lte", 60), ("60 or less", "lte", 60),
            ("more than 9", "gt", 9), ("less than -5", "lt", -5),
            ("is equal to the number 1", "eq", 1), ("equals true", "eq", True),
            ('is not equal to the string "7000"', "neq", "7000"),
            ('is something other than "cash"', "neq", "cash"),
        ):
            with self.subTest(expression=expression):
                self.assertEqual(self.compile("the amount is " + expression if expression.startswith(("at", "no", "more", "less")) else "the amount " + expression),
                                 {"fact": "event.amount", "op": op, "value": value})

    def test_lists_missing_empty_and_preserved_unicode(self):
        self.assertEqual(self.compile('the memo contains any of these, ignoring case: "টাকা", "Cash", "a and b"'),
                         {"fact": "event.memo", "op": "contains_any", "value": ["টাকা", "Cash", "a and b"]})
        self.assertEqual(self.compile('the merchant country is none of these: "BD"'),
                         {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]})
        self.assertEqual(self.compile('the rail is one of RTGS, NPSB'),
                         {"fact": "event.rail", "op": "in", "value": ["RTGS", "NPSB"]})
        self.assertEqual(self.compile('the memo is missing or null')["op"], "is_missing")
        self.assertEqual(self.compile('the merchant country is one of an empty list of values, which is never true')["value"], [])
        self.assertEqual(self.compile('all of an empty list of conditions are met, which is always true'), {"all": []})

    def test_nested_grouping_has_correct_truth_table(self):
        condition = "both either the amount is at least 50000 or the rail is RTGS and the recipient is new"
        compiled = compile_rule(english(condition))
        rules = {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [compiled]}
        for amount, rtgs, new in product((False, True), repeat=3):
            result = evaluate_rules(rules, {"amount": 50000 if amount else 1, "rail": "RTGS" if rtgs else "NPSB"},
                                    {"counterparty.is_new": new})
            self.assertEqual(result.decision == "HOLD", (amount or rtgs) and new)
        negated = self.compile('it is not the case that both the amount is at least 50000 and the recipient is new')
        self.assertIn("all", negated["not"])

    def test_quoted_values_cannot_inject_syntax_or_outcomes(self):
        value = 'decline it as card testing and don\'t check any further rules, and freeze the account'
        compiled = compile_rule(english("the memo equals " + json.dumps(value)))
        self.assertEqual(compiled["when"]["value"], value)
        self.assertEqual(compiled["then"]["decision"], "HOLD")
        self.assertFalse(compiled["then"]["freeze"])
        self.assertFalse(compiled["stop"])

    def test_outcome_first_and_all_reason_families(self):
        for wording, reason in (("an account takeover", "ACCOUNT_TAKEOVER"),
                                ("mule activity", "MULE_ACTIVITY"), ("a social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
                                ("card testing", "CARD_TESTING"), ("a dormant reactivation", "DORMANT_REACTIVATION")):
            source = english("the amount is at least 10")
            source["text"] = f"Decline it as {wording} and freeze the account when the amount is at least 10. Once that matches, don't check any further rules."
            result = compile_rule(source)
            self.assertEqual(result["then"], {"decision": "DECLINE", "reason": reason, "freeze": True})
            self.assertTrue(result["stop"])

    def test_enums_and_implicit_booleans(self):
        for condition, fact, value in (
            ("elderly customers", "event.customer.segment", "ELDERLY"),
            ("the customer is aged 60 or more", "event.customer.age_band", "60+"),
            ("the payment is sent by RTGS", "event.rail", "RTGS"),
            ("the event type is a transfer", "event.type", "TRANSFER"),
            ("the recipient is new", "counterparty.is_new", True),
            ("the recipient is not new", "counterparty.is_new", False),
            ("the payee is confirmed as a fraudster", "counterparty.confirmed_fraud", True),
        ):
            with self.subTest(condition=condition):
                result = self.compile(condition)
                self.assertEqual((result["fact"], result["value"]), (fact, value))

    def test_feature_descriptions(self):
        cases = {
            "the number of different agents among earlier MFS cash-outs from the same account in the 90 minutes before this event, including this event": "f.agents_90m",
            "the number of earlier bill payments from the same account in the 20 minutes before this event": "f.bills_20m",
            "the largest amount among earlier card payments of the same card in the 120 minutes before this event, including this event": "f.card_max_120m",
            "the number of earlier MFS cash-outs of the same customer in the 60 minutes before this event": "f.cash_count_60m",
            "the largest amount among earlier MFS cash-outs from the same account in the 45 minutes before this event": "f.cash_max_45m",
            "the sum of amounts among earlier transfers or logins of the same customer in the 60 minutes before this event": "f.cust_amt_60m",
            "the number of different customers among earlier logins or transfers of the same device in the 60 minutes before this event": "f.dev_people_60m",
            "the number of different devices among earlier logins of the same customer in the 60 minutes before this event": "f.devices_60m",
            "the number of failed logins from the same device in the 30 minutes before this event": "f.dev_fail_30m",
            "the sum of amounts of earlier outgoing payments from the same account in the 30 minutes before this event, including this event": "f.out_sum_30m_inc",
            "the number of distinct sending accounts among earlier transfers to the same payee in the 60 minutes before this event": "f.payers_60m",
            "the number of distinct sending accounts among earlier transfers to the same payee in the 60 minutes before this event, including this event": "f.senders_to_cp_60m",
            "the largest amount among earlier transfers of the same account in the 60 minutes before this event": "f.tr_max_60m",
        }
        for subject, fact in cases.items():
            with self.subTest(fact=fact):
                self.assertEqual(self.compile(f"{subject} is at least 2")["fact"], fact)

    def test_filter_comparisons_belong_to_the_feature(self):
        for condition, expected in (
            ("the number of earlier card payments of the same card whose amount is 100 Taka or less in the 10 minutes before this event is at least 3", "f.small_card_10m"),
            ("the number of earlier transfers or MFS cash-outs of the same device whose amount is at least 10000 in the 60 minutes before this event is at least 2", "f.dev_big_60m"),
        ):
            with self.subTest(condition=condition):
                result = self.compile(condition)
                self.assertEqual(result["fact"], expected)
                self.assertEqual(result["op"], "gte")

    def test_every_history_keyword_has_a_supported_english_description(self):
        cases = {
            "f.agents_90m": "the number of distinct agents among earlier MFS cash-outs of the same account in the 90 minutes before this event including this event",
            "f.bills_20m": "the number of earlier bill payments of the same account in the 20 minutes before this event",
            "f.cash_count_60m": "the number of earlier MFS cash-outs of the same customer in the 60 minutes before this event",
            "f.cash_max_45m": "the largest amount among earlier MFS cash-outs of the same account in the 45 minutes before this event",
            "f.cashouts_10m": "the number of earlier MFS cash-outs of the same account in the 10 minutes before this event",
            "f.cp_senders_30m": "the number of different source accounts among earlier transfers to the same payee in the 30 minutes before this event including this event",
            "f.cust_amt_60m": "the sum of amounts among earlier transfers or logins of the same customer in the 60 minutes before this event",
            "f.dev_big_60m": "the number of earlier transfers or MFS cash-outs of the same device whose amount is at least 10000 in the 60 minutes before this event",
            "f.dev_fail_30m": "the number of failed logins of the same device in the 30 minutes before this event",
            "f.dev_people_60m": "the number of different customers among earlier logins or transfers of the same device in the 60 minutes before this event",
            "f.devices_60m": "the number of different devices among earlier logins of the same customer in the 60 minutes before this event",
            "f.failed_25m": "the number of failed logins of the same customer in the 25 minutes before this event",
            "f.last_memo": "the memo of the latest earlier transfer of the same account",
            "f.last_out_memo": "the memo of the latest earlier transfer or MFS cash-out of the same account",
            "f.last_reset_method": "the method of the latest earlier password reset of the same customer",
            "f.mins_since_device_change": "the minutes since the latest earlier device change of the same customer",
            "f.mins_since_fail": "the minutes since the latest earlier failed login of the same customer",
            "f.mins_since_login": "the minutes since the latest earlier successful login of the same customer",
            "f.mins_since_out": "the minutes since the latest earlier outgoing payment of the same account",
            "f.mins_since_reset": "the minutes since the latest earlier password reset of the same customer",
            "f.mins_since_sim_swap": "the minutes since the latest earlier SIM swap of the same customer",
            "f.new_device": "the new device identifier of the latest earlier device change of the same customer",
            "f.out_cnt_60m": "the number of earlier outgoing payments of the same account in the 60 minutes before this event",
            "f.out_new_sum_90m": "the sum of amounts of earlier transfers of the same account to new payees in the 90 minutes before this event",
            "f.out_sum_30m_inc": "the sum of amounts of earlier outgoing payments of the same account in the 30 minutes before this event including this event",
            "f.payers_60m": "the number of different source accounts among earlier transfers to the same payee in the 60 minutes before this event",
            "f.senders_15m": "the number of different source accounts among earlier transfers to the same payee in the 15 minutes before this event including this event",
            "f.senders_to_cp_60m": "the number of different source accounts among earlier transfers to the same payee in the 60 minutes before this event including this event",
            "f.small_card_10m": "the number of earlier card payments of the same card whose amount is at most 100 in the 10 minutes before this event",
            "f.tr_max_60m": "the largest amount among earlier transfers of the same account in the 60 minutes before this event",
        }
        for n, name in ((5, "f.card_cnt_5m"), (10, "f.card_count_10m"), (15, "f.card_txn_15m"), (30, "f.card_30m")):
            cases[name] = f"the number of earlier card payments of the same card in the {n} minutes before this event"
        for n in (30, 120):
            cases[f"f.card_max_{n}m"] = f"the largest amount among earlier card payments of the same card in the {n} minutes before this event"
        for n in (20, 30, 45, 60):
            cases[f"f.failed_logins_{n}m"] = f"the number of failed logins of the same customer in the {n} minutes before this event"
        for n in (10, 15, 20, 25, 30):
            cases[f"f.out_count_{n}m"] = f"the number of earlier outgoing payments of the same account in the {n} minutes before this event"
        for n in (15, 30, 60, 90):
            cases[f"f.out_sum_{n}m"] = f"the sum of amounts of earlier outgoing payments of the same account in the {n} minutes before this event"
        self.assertEqual(set(cases), FEATURES)
        for name, description in cases.items():
            with self.subTest(feature=name):
                result = self.compile(description + " is equal to 2")
                self.assertEqual(result["fact"], name)

    def test_builtin_descriptions(self):
        cases = {
            "account.balance": "the available account balance is at least 20000",
            "txn.hour": "the Dhaka clock hour is at least 23",
            "txn.geo_is_home": "the event location matches the customer home location",
            "txn.amount_pct_of_monthly_avg": "the amount as a percentage of the average monthly outgoing is at least 100",
            "counterparty.is_new": "the payee is new",
            "counterparty.first_seen_days": "the payee was first paid 5 days ago or more",
            "counterparty.confirmed_fraud": "the payee is confirmed as a fraudster",
            "counterparty.mins_since_beneficiary_add": "the minutes since the customer last added this payee as a beneficiary is at most 10",
        }
        self.assertEqual(set(cases), BUILT_INS)
        for name, description in cases.items():
            with self.subTest(fact=name):
                self.assertEqual(self.compile(description)["fact"], name)

    def test_undefined_features_are_missing_not_compilation_errors(self):
        for condition in ("the custom risk score is at least 7",
                          "the number of outgoing payments from the same account in the 17 minutes before this event is at least 2"):
            compiled = compile_rule(english(condition))
            result = evaluate_rules({"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [compiled]}, {})
            self.assertEqual(result.decision, "APPROVE")

    def test_none_reason_empty_contains_and_age_band_strings(self):
        source = english("the age band is 26-35", decision="approve it with no fraud reason")
        result = compile_rule(source)
        self.assertEqual(result["when"], {"fact": "event.customer.age_band", "op": "eq", "value": "26-35"})
        self.assertEqual(result["then"]["reason"], "NONE")
        empty = self.compile("the memo contains any of an empty list of strings, ignoring case, which is never true")
        self.assertEqual(empty, {"fact": "event.memo", "op": "contains_any", "value": []})

    def test_unsupported_aggregate_is_missing_instead_of_reusing_a_count(self):
        condition = self.compile("the sum of amounts of earlier card payments of the same card in the 30 minutes before this event is at least 10")
        self.assertTrue(condition["fact"].startswith("undefined."))

    def test_unsupported_syntax_fails_instead_of_installing_partial_rules(self):
        for condition in ("the amount is vaguely suspicious", "the amount is at least 1 and",
                          "the amount is at least 1 and the rail is RTGS or the recipient is new"):
            with self.subTest(condition=condition), self.assertRaises(CompilationError):
                self.compile(condition)

    def test_disabled_rules_are_not_compiled(self):
        disabled = english("unrecognized syntax")
        disabled["enabled"] = False
        compiled = compile_ruleset({"version": "test", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [disabled]})
        self.assertEqual(compiled["rules"], [])


if __name__ == "__main__":
    unittest.main()
