"""Differential checks: independently render known conditions as English."""

import json
import random
import unittest

from compiler import compile_rule
from rule_engine import condition_matches, resolve_fact


DESCRIPTIONS = {
    "event.amount": "the amount",
    "event.rail": "the rail",
    "event.memo": "the memo",
    "event.customer.segment": "the customer segment",
    "event.merchant.country": "the merchant country",
    "counterparty.is_new": "whether the recipient is new",
    "f.failed_logins_45m": "the number of failed logins of the same customer in the 45 minutes before this event",
    "f.small_card_10m": "the number of earlier card payments of the same card whose amount is at most 100 in the 10 minutes before this event",
    "f.dev_big_60m": "the number of earlier transfers or MFS cash-outs of the same device whose amount is at least 10000 in the 60 minutes before this event",
    "f.out_sum_30m_inc": "the sum of amounts of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the 30 minutes before this event including this event",
    "txn.amount_pct_of_monthly_avg": "the amount as a percentage of the average monthly outgoing",
    "undefined.risk_score": "the external risk score",
}


def render(condition):
    if "not" in condition:
        return "(it is not the case that " + render(condition["not"]) + ")"
    for group in ("all", "any"):
        if group in condition:
            children = condition[group]
            if not children:
                return ("all of an empty list of conditions are met, which is always true" if group == "all"
                        else "any one of an empty list of conditions are met, which is never true")
            prefix, separator = ("both ", " and ") if group == "all" else ("either ", " or ")
            return "(" + prefix + separator.join(render(child) for child in children) + ")"
    subject, op, value = DESCRIPTIONS[condition["fact"]], condition["op"], condition.get("value")
    if op == "is_missing":
        return subject + " is missing or null"
    if op in ("in", "not_in", "contains_any"):
        prefix = {"in": " is one of these: ", "not_in": " is none of these: ",
                  "contains_any": " contains any of these, ignoring case: "}[op]
        if not value:
            return subject + prefix + "an empty list of values, which is " + ("always true" if op == "not_in" else "never true")
        return subject + prefix + ", ".join(json.dumps(item, ensure_ascii=False) for item in value)
    prefix = {"eq": " is equal to ", "neq": " is not equal to ", "gt": " is more than ",
              "gte": " is at least ", "lt": " is less than ", "lte": " is no more than "}[op]
    return subject + prefix + json.dumps(value, ensure_ascii=False)


class CompilerRoundtripTests(unittest.TestCase):
    def test_generated_rules_preserve_truth_tables(self):
        rng = random.Random(1049)
        operators = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "is_missing", "contains_any")
        scalars = (None, False, True, -5, 0, 1, 100, 10000, 50000, "BD", "Cash", "a and b", "টাকা", "")

        def generate(depth=0):
            if depth < 3 and rng.random() < 0.5:
                group = rng.choice(("all", "any", "not"))
                return {group: generate(depth + 1)} if group == "not" else {group: [generate(depth + 1), generate(depth + 1)]}
            op = rng.choice(operators)
            value = (rng.sample(list(scalars), rng.randrange(1, 4)) if op in ("in", "not_in")
                     else rng.sample(["Cash", "a and b", "টাকা", ""], rng.randrange(1, 4)) if op == "contains_any"
                     else rng.choice((-5, 0, 1, 100, 10000, 50000)) if op in ("gt", "gte", "lt", "lte")
                     else rng.choice(scalars))
            return {"fact": rng.choice(list(DESCRIPTIONS)), "op": op, "value": value}

        for index in range(100):
            original = generate()
            text = f"If {render(original)}, then hold it as card testing, and keep checking the rest."
            with self.subTest(index=index, text=text):
                compiled = compile_rule({"id": "R", "priority": 1, "enabled": True, "text": text})["when"]
                for _ in range(20):
                    event = {"amount": rng.choice(scalars), "rail": rng.choice(scalars),
                             "memo": rng.choice(scalars), "customer": {"segment": rng.choice(scalars)},
                             "merchant": {"country": rng.choice(scalars)}}
                    facts = {name: rng.choice(scalars) for name in DESCRIPTIONS if not name.startswith("event.")}
                    resolve = lambda name: resolve_fact(name, event, facts)
                    self.assertEqual(condition_matches(compiled, resolve), condition_matches(original, resolve), text)

    def test_feature_filter_and_threshold_may_use_same_number(self):
        for fact, op, value in (("f.small_card_10m", "lte", 100), ("f.dev_big_60m", "gte", 10000)):
            original = {"fact": fact, "op": op, "value": value}
            text = f"If {render(original)}, then hold it as card testing, and keep checking the rest."
            with self.subTest(fact=fact):
                compiled = compile_rule({"id": "R", "priority": 1, "enabled": True, "text": text})
                self.assertEqual(compiled["when"], original)


if __name__ == "__main__":
    unittest.main()
