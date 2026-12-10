"""Public request schemas and the challenge's exact 400 error codes.

Unknown properties are intentionally ignored. Validation never mutates a session;
the coordinator checks cached/pending identities before validating a new event.
"""

from dataclasses import dataclass
from datetime import date, datetime
import json
import re


TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+06:00\Z")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
DECISIONS = frozenset({"APPROVE", "HOLD", "DECLINE"})
REASONS = frozenset({"NONE", "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING", "DORMANT_REACTIVATION"})


@dataclass(frozen=True)
class Field:
    kind: type
    optional: bool = False
    nullable: bool = False
    choices: frozenset | None = None
    minimum: int | None = None
    schema: dict | None = None
    item: "Field | None" = None
    format: str | None = None


STRING = Field(str)
INTEGER = Field(int)
NONNEGATIVE = Field(int, minimum=0)
POSITIVE = Field(int, minimum=1)
TIME = Field(str, format="timestamp")
MEMO = Field(str, optional=True, nullable=True)


def enum(*values):
    return Field(str, choices=frozenset(values))


CUSTOMER = {
    "id": STRING,
    "segment": enum("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"),
    "age_band": enum("18-25", "26-35", "36-45", "46-59", "60+"),
    "account_age_days": NONNEGATIVE, "last_active_days": NONNEGATIVE,
    "avg_monthly_out": NONNEGATIVE, "home_geo": STRING,
}
PAYEE = {"account_id": STRING, "bank": STRING, "name": STRING}
COUNTERPARTY = {**PAYEE, "first_seen": Field(str, nullable=True, format="date")}
MERCHANT = {"id": STRING, "category": STRING, "country": STRING}
ACCOUNT = {"account_id": STRING, "customer_id": STRING, "balance": NONNEGATIVE}
RULE = {"id": STRING, "priority": INTEGER, "enabled": Field(bool), "text": STRING}
RULESET = {
    "version": STRING,
    "default": Field(dict, schema={"decision": Field(str, choices=DECISIONS), "reason": Field(str, choices=REASONS)}),
    "rules": Field(list, item=Field(dict, schema=RULE)),
}
CONFIG = {
    "night_start": TIME, "night_end": TIME, "hold_capacity_per_hour": NONNEGATIVE,
    "gap_timeout_ms": NONNEGATIVE, "accounts": Field(list, item=Field(dict, schema=ACCOUNT)),
    "rules": Field(dict, schema=RULESET),
}
MONEY = {"customer": Field(dict, schema=CUSTOMER), "account_id": STRING, "amount": POSITIVE}
PROFILE = {"customer": Field(dict, schema=CUSTOMER)}
SCHEMAS = {
    "SESSION_START": {"config": Field(dict, schema=CONFIG)},
    "SESSION_END": {},
    "RULES_UPDATE": {"rules": Field(dict, schema=RULESET)},
    "ANALYST_VERDICT": {"ref_seq": POSITIVE, "verdict": enum("FRAUD", "LEGIT")},
    "BENEFICIARY_ADD": {**PROFILE, "beneficiary": Field(dict, schema=PAYEE)},
    "DEVICE_CHANGE": {**PROFILE, "old_device_id": STRING, "new_device_id": STRING},
    "LOGIN": {**PROFILE, "device_id": STRING, "geo": STRING, "success": Field(bool)},
    "PASSWORD_RESET": {**PROFILE, "device_id": STRING, "method": STRING},
    "SIM_SWAP": PROFILE,
    "BILL_PAY": {**MONEY, "biller_category": STRING},
    "CARD_TXN": {**MONEY, "card_id": STRING, "merchant": Field(dict, schema=MERCHANT), "entry_mode": enum("ONLINE", "POS")},
    "MFS_CASHOUT": {**MONEY, "agent_id": STRING, "geo": STRING, "memo": MEMO},
    "REMITTANCE_IN": {**MONEY, "source_country": STRING},
    "SALARY_CREDIT": {**MONEY, "source": STRING},
    "TRANSFER": {**MONEY, "rail": enum("NPSB", "BEFTN", "RTGS", "INTERNAL"), "device_id": STRING,
                 "geo": STRING, "counterparty": Field(dict, schema=COUNTERPARTY), "memo": MEMO},
}
ENVELOPE = {"session_id": STRING, "seq": POSITIVE, "type": STRING, "ts": TIME, "received_at": TIME}


def parse_json(body: bytes):
    def reject_constant(value):
        raise ValueError(f"Non-JSON constant: {value}")

    event = json.loads(body, parse_constant=reject_constant)
    if not isinstance(event, dict):
        raise ValueError("The body must be an object")
    return event


def check_value(value, field: Field):
    if value is None:
        return None if field.nullable else "MISSING_FIELD"
    if type(value) is not field.kind:
        return "INVALID_FIELD"
    if field.choices is not None and value not in field.choices:
        return "INVALID_FIELD"
    if field.minimum is not None and value < field.minimum:
        return "INVALID_FIELD"
    if field.format:
        try:
            if field.format == "timestamp":
                if not TIMESTAMP.fullmatch(value):
                    return "INVALID_FIELD"
                datetime.fromisoformat(value)
            else:
                if not DATE.fullmatch(value):
                    return "INVALID_FIELD"
                date.fromisoformat(value)
        except ValueError:
            return "INVALID_FIELD"
    if field.schema is not None:
        return check_object(value, field.schema)
    if field.item is not None:
        for item in value:
            error = check_value(item, field.item)
            if error:
                return error
    return None


def check_object(value: dict, schema: dict):
    for key, field in schema.items():
        if key not in value:
            if field.optional:
                continue
            return "MISSING_FIELD"
        error = check_value(value[key], field)
        if error:
            return error
    return None


def validate_envelope(event: dict):
    error = check_object(event, ENVELOPE)
    if error:
        return error
    if event["type"] not in SCHEMAS:
        return "UNKNOWN_TYPE"
    if datetime.fromisoformat(event["received_at"]) < datetime.fromisoformat(event["ts"]):
        return "INVALID_FIELD"
    return None


def validate_rules(rules):
    ids = [rule["id"] for rule in rules["rules"]]
    return "INVALID_FIELD" if len(ids) != len(set(ids)) else None


def validate_start(event: dict):
    error = check_object(event, SCHEMAS["SESSION_START"])
    if error:
        return error
    config = event["config"]
    if event["seq"] != 1 or config["night_end"] <= config["night_start"]:
        return "INVALID_FIELD"
    accounts = config["accounts"]
    for key in ("account_id", "customer_id"):
        if len({account[key] for account in accounts}) != len(accounts):
            return "INVALID_FIELD"
    return validate_rules(config["rules"])


def validate_event(state, event: dict):
    """Full public event validation; no balance, cache, or history changes."""
    error = check_object(event, SCHEMAS[event["type"]])
    if error:
        return error
    if event["type"] == "RULES_UPDATE":
        return validate_rules(event["rules"])
    if "account_id" in SCHEMAS[event["type"]]:
        account = state.accounts.get(event["account_id"])
        if account is None:
            return "UNKNOWN_ACCOUNT"
        if account.customer_id != event["customer"]["id"]:
            return "INVALID_FIELD"
    elif "customer" in SCHEMAS[event["type"]]:
        if event["customer"]["id"] not in {account.customer_id for account in state.accounts.values()}:
            return "INVALID_FIELD"
    if event["type"] == "TRANSFER":
        payee = event["counterparty"]
        if event["rail"] == "INTERNAL" and payee["account_id"] not in state.accounts:
            return "UNKNOWN_ACCOUNT"
        if event["rail"] == "INTERNAL" and payee["account_id"] == event["account_id"]:
            return "INVALID_FIELD"
        if payee["first_seen"] is not None and payee["first_seen"] > event["ts"][:10]:
            return "INVALID_FIELD"
    return None
