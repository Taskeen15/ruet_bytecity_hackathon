"""Evaluate compiled conditions using supplied facts; English parsing comes later."""

from copy import deepcopy
from dataclasses import dataclass
import operator
import unicodedata
from typing import Callable

from ledger import RuleOutcome


# Only published keywords may resolve through the supplied computed-facts map.
BUILT_INS = frozenset({
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
})
FEATURES = frozenset("""
f.agents_90m f.bills_20m f.card_30m f.card_cnt_5m f.card_count_10m
f.card_max_120m f.card_max_30m f.card_txn_15m f.cash_count_60m
f.cash_max_45m f.cashouts_10m f.cp_senders_30m f.cust_amt_60m
f.dev_big_60m f.dev_fail_30m f.dev_people_60m f.devices_60m f.failed_25m
f.last_memo f.last_out_memo f.last_reset_method f.mins_since_device_change
f.mins_since_fail f.mins_since_login f.mins_since_out f.mins_since_reset
f.mins_since_sim_swap f.new_device f.out_cnt_60m f.out_new_sum_90m
f.out_sum_30m_inc f.payers_60m f.senders_15m f.senders_to_cp_60m
f.small_card_10m f.tr_max_60m
""".split()) | frozenset(
    [f"f.failed_logins_{n}m" for n in (20, 30, 45, 60)]
    + [f"f.out_count_{n}m" for n in (10, 15, 20, 25, 30)]
    + [f"f.out_sum_{n}m" for n in (15, 30, 60, 90)]
)
KNOWN_FACTS = BUILT_INS | FEATURES


def resolve_fact(name: str, event: dict, facts: dict):
    if name.startswith("event."):
        value = event
        for part in name.split(".")[1:]:
            if not isinstance(value, dict):
                return None
            value = value.get(part)
        return value
    return facts.get(name) if name in KNOWN_FACTS else None


def scalar(value):
    return type(value) in (str, int, bool)


def equal(left, right):
    return scalar(left) and type(left) is type(right) and left == right


def compare(fact, op: str, value) -> bool:
    if op == "is_missing":
        return fact is None
    if fact is None:
        return False
    if op in ("eq", "neq"):
        if not scalar(fact) or type(fact) is not type(value):
            return False
        return equal(fact, value) if op == "eq" else not equal(fact, value)
    numeric = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}
    if op in numeric:
        return type(fact) is int and type(value) is int and numeric[op](fact, value)
    if op in ("in", "not_in"):
        if not scalar(fact) or not isinstance(value, list):
            return False
        found = any(equal(fact, item) for item in value)
        return found if op == "in" else not found
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list) or not all(isinstance(s, str) for s in value):
            return False
        normalized = unicodedata.normalize("NFC", fact).lower()
        return any(unicodedata.normalize("NFC", word).lower() in normalized for word in value)
    return False


def condition_matches(condition: dict, resolve: Callable) -> bool:
    if "all" in condition:
        return all(condition_matches(child, resolve) for child in condition["all"])
    if "any" in condition:
        return any(condition_matches(child, resolve) for child in condition["any"])
    if "not" in condition:
        return not condition_matches(condition["not"], resolve)
    return compare(resolve(condition["fact"]), condition["op"], condition.get("value"))


def referenced_facts(condition: dict) -> set[str]:
    if "fact" in condition:
        return {condition["fact"]}
    if "not" in condition:
        return referenced_facts(condition["not"])
    return set().union(*(referenced_facts(child)
                         for child in condition.get("all", condition.get("any", []))))


@dataclass
class Evaluation:
    matches: list[dict]
    facts: dict
    default: dict


def match_rules(ruleset: dict, event: dict, facts: dict | None = None) -> Evaluation:
    """Evaluate an internal compiled ruleset, without mutating any bank state."""
    supplied = facts if facts is not None else {}
    resolve = lambda name: resolve_fact(name, event, supplied)
    enabled = sorted((r for r in ruleset["rules"] if r["enabled"]),
                     key=lambda rule: (rule["priority"], rule["id"]))
    # Reporting includes every enabled rule, even after a stop or short circuit.
    names = set().union(*(referenced_facts(r["when"]) for r in enabled))
    reported = {name: deepcopy(resolve(name)) for name in sorted(names)
                if name in KNOWN_FACTS}
    matches = []
    for rule in enabled:
        if condition_matches(rule["when"], resolve):
            matches.append(deepcopy(rule))
            if rule["stop"]:
                break
    return Evaluation(matches, reported, deepcopy(ruleset["default"]))


def evaluate_rules(ruleset: dict, event: dict, facts: dict | None = None) -> RuleOutcome:
    """Combine reached matches using our documented DECLINE > HOLD > APPROVE policy."""
    evaluation = match_rules(ruleset, event, facts)
    if evaluation.matches:
        severity = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
        decision = max((r["then"]["decision"] for r in evaluation.matches), key=severity.__getitem__)
        reasons = list(dict.fromkeys(r["then"]["reason"] for r in evaluation.matches
                                     if r["then"]["reason"] != "NONE"))
        outcome = RuleOutcome(decision, reasons or ["NONE"])
    else:
        result = evaluation.default
        outcome = RuleOutcome(result["decision"], [result["reason"]])
    outcome.matched_rules = [r["id"] for r in evaluation.matches]
    outcome.facts = evaluation.facts
    outcome.freeze = any(r["then"]["decision"] == "DECLINE" and r["then"].get("freeze", False)
                         for r in evaluation.matches)
    outcome.explanation = (f"{outcome.decision} by rules {', '.join(outcome.matched_rules)}."
                           if evaluation.matches else f"{outcome.decision} by ruleset default.")
    return outcome
