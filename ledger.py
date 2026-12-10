"""Money effects for validated events, processed one at a time in sequence order.

Rule outcomes are supplied internally by the rule evaluator, never by clients.
Direct callers that supply no outcome/evaluator leave ordinary debits unprocessed.
"""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from sessions import Hold, Session, ack, same_payload
from compiler import CompilationError, compile_ruleset


CREDITS = {"SALARY_CREDIT", "REMITTANCE_IN"}
DEBITS = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
OBSERVATIONS = {
    "LOGIN": {"customer": dict, "device_id": str, "geo": str, "success": bool},
    "SIM_SWAP": {"customer": dict},
    "DEVICE_CHANGE": {"customer": dict, "old_device_id": str, "new_device_id": str},
    "PASSWORD_RESET": {"customer": dict, "device_id": str, "method": str},
    "BENEFICIARY_ADD": {"customer": dict, "beneficiary": dict},
    "SESSION_END": {},
}
DHAKA = timezone(timedelta(hours=6))


@dataclass
class RuleOutcome:
    decision: str
    reason_codes: list[str] = field(default_factory=lambda: ["NONE"])
    matched_rules: list[str] = field(default_factory=list)
    facts: dict = field(default_factory=dict)
    # True if any matched DECLINE rule requests a freeze.
    freeze: bool = False
    explanation: str = "Decision supplied by the rule engine."


def validate_ledger_event(state: Session, event: dict) -> str | None:
    """Check bookkeeping preconditions; validation.py owns public schemas."""
    if event["type"] == "ANALYST_VERDICT":
        if event.get("ref_seq") is None or event.get("verdict") is None:
            return "MISSING_FIELD"
        if (type(event["ref_seq"]) is not int or event["ref_seq"] < 1
                or event["verdict"] not in ("FRAUD", "LEGIT")):
            return "INVALID_FIELD"
        return None

    if any(event.get(key) is None for key in ("account_id", "amount")):
        return "MISSING_FIELD"
    if (not isinstance(event["account_id"], str)
            or type(event["amount"]) is not int or event["amount"] <= 0):
        return "INVALID_FIELD"
    if event["account_id"] not in state.accounts:
        return "UNKNOWN_ACCOUNT"
    try:
        datetime.strptime(event["ts"], "%Y-%m-%dT%H:%M:%S%z")
    except (ValueError, TypeError):
        return "INVALID_FIELD"
    if event["type"] == "TRANSFER":
        if event.get("rail") is None or event.get("counterparty") is None:
            return "MISSING_FIELD"
        if event["rail"] not in ("NPSB", "BEFTN", "RTGS", "INTERNAL"):
            return "INVALID_FIELD"
        payee = event["counterparty"]
        if not isinstance(payee, dict):
            return "INVALID_FIELD"
        if payee.get("account_id") is None:
            return "MISSING_FIELD"
        if not isinstance(payee["account_id"], str):
            return "INVALID_FIELD"
        if event["rail"] == "INTERNAL" and payee["account_id"] not in state.accounts:
            return "UNKNOWN_ACCOUNT"
    return None


def validate_observation(event: dict) -> str | None:
    for key, expected_type in OBSERVATIONS[event["type"]].items():
        if event.get(key) is None:
            return "MISSING_FIELD"
        if type(event[key]) is not expected_type:
            return "INVALID_FIELD"
    for block, fields in (("customer", ("id",)), ("beneficiary", ("account_id", "bank", "name"))):
        if block in OBSERVATIONS[event["type"]]:
            for key in fields:
                if event[block].get(key) is None:
                    return "MISSING_FIELD"
                if not isinstance(event[block][key], str):
                    return "INVALID_FIELD"
    try:
        datetime.strptime(event["ts"], "%Y-%m-%dT%H:%M:%S%z")
    except (ValueError, TypeError):
        return "INVALID_FIELD"
    return None


def money_response(state, event, decision, reasons, explanation):
    return {
        "decision": decision, "reason_codes": reasons,
        "matched_rules": [], "actions": [],
        "balance_after": state.accounts[event["account_id"]].balance,
        "explanation": explanation,
    }


def apply_money(state: Session, event: dict, outcome: RuleOutcome | None,
                rule_evaluator: Callable | None = None) -> dict | None:
    account_id, amount = event["account_id"], event["amount"]
    account = state.accounts[account_id]
    if event["type"] in CREDITS:
        account.balance += amount
        return money_response(state, event, "APPROVE", ["NONE"], "Incoming money credited.")
    if account_id in state.frozen_accounts:
        return money_response(state, event, "DECLINE", ["ACCOUNT_FROZEN"], "Source account is frozen.")
    if account.balance < amount:
        return money_response(state, event, "DECLINE", ["INSUFFICIENT_FUNDS"], "Insufficient available balance.")
    if outcome is None and rule_evaluator is not None:
        outcome = rule_evaluator(state, event)
    if outcome is None:
        return None
    if outcome.decision not in ("APPROVE", "HOLD", "DECLINE"):
        raise ValueError("Invalid internal rule decision")

    decision = outcome.decision
    reasons = list(outcome.reason_codes)
    explanation = outcome.explanation
    hour = datetime.fromisoformat(event["ts"]).astimezone(DHAKA).strftime("%Y-%m-%dT%H")
    if decision == "HOLD":
        used = state.holds_by_hour.get(hour, 0)
        if used >= state.config["hold_capacity_per_hour"]:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            explanation += " Analyst capacity exhausted; payment approved."
        else:
            state.holds_by_hour[hour] = used + 1

    recipient = (event["counterparty"]["account_id"]
                 if event["type"] == "TRANSFER" and event["rail"] == "INTERNAL" else None)
    actions = []
    if decision == "DECLINE" and outcome.freeze:
        state.frozen_accounts.add(account_id)
        actions = [{"type": "FREEZE", "account_id": account_id}]
    if decision in ("APPROVE", "HOLD"):
        account.balance -= amount
        if decision == "HOLD":
            state.open_holds[event["seq"]] = Hold(account_id, amount, recipient)
        elif recipient is not None:
            state.accounts[recipient].balance += amount

    body = money_response(state, event, decision, reasons, explanation)
    body.update(matched_rules=list(outcome.matched_rules), actions=actions, facts=deepcopy(outcome.facts))
    return body


def apply_verdict(state: Session, event: dict) -> dict:
    ref = event["ref_seq"]
    original = state.payloads.get(ref)
    # Unprocessed references have no effect, including future references.
    if original is not None and ref < event["seq"]:
        hold = state.open_holds.pop(ref, None)
        if hold is not None:
            if event["verdict"] == "FRAUD":
                state.accounts[hold.account_id].balance += hold.amount
            elif hold.recipient_id is not None:
                state.accounts[hold.recipient_id].balance += hold.amount
        if event["verdict"] == "FRAUD" and original["type"] == "TRANSFER":
            state.confirmed_fraud_payees.add(original["counterparty"]["account_id"])
    return ack()


def validate_processing_fields(state: Session, event: dict) -> str | None:
    """Defensive checks for direct ledger callers, independent of HTTP schemas."""
    supported = CREDITS | DEBITS | {"ANALYST_VERDICT", "RULES_UPDATE"} | OBSERVATIONS.keys()
    if event["type"] not in supported:
        return "UNKNOWN_TYPE"
    if event["type"] == "RULES_UPDATE":
        return ("MISSING_FIELD" if event.get("rules") is None
                else "INVALID_FIELD" if not isinstance(event["rules"], dict) else None)
    return (validate_observation(event) if event["type"] in OBSERVATIONS
            else validate_ledger_event(state, event))


def process_event(state: Session, event: dict, outcome: RuleOutcome | None = None,
                  rule_evaluator: Callable | None = None) -> tuple[int, dict]:
    """Process an in-order ledger event atomically in the single async worker.

    There are no await points between checking a balance and updating it. The
    HTTP coordinator calls this function only when the event's turn arrives.
    """
    seq = event["seq"]
    if seq in state.payloads:
        if not same_payload(state.payloads[seq], event):
            return 409, {"error": "PAYLOAD_MISMATCH"}
        return deepcopy(state.responses[seq])
    if seq < state.next_seq:
        return 409, {"error": "STALE_SEQ"}
    error = validate_processing_fields(state, event)
    if error:
        return 400, {"error": error}
    if seq != state.next_seq:
        return 501, {"error": "NOT_IMPLEMENTED"}

    status = 200
    if event["type"] == "RULES_UPDATE":
        try:
            compiled = compile_ruleset(event["rules"])
        except CompilationError:
            status, body = 422, {"error": "COMPILATION_FAILED"}
        else:
            state.rules = deepcopy(event["rules"])
            state.compiled_rules = compiled
            body = ack()
    elif event["type"] in OBSERVATIONS:
        body = ack()
    elif event["type"] == "ANALYST_VERDICT":
        body = apply_verdict(state, event)
    else:
        body = apply_money(state, event, outcome, rule_evaluator)
    if body is None:
        return 501, {"error": "NOT_IMPLEMENTED"}
    state.history.append(deepcopy(event))
    state.payloads[seq] = deepcopy(event)
    state.responses[seq] = (status, deepcopy(body))
    state.next_seq += 1
    return status, body
