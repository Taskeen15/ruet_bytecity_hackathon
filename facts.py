"""Published facts calculated from processed history, independently of live rules."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
from typing import Callable

from rule_engine import BUILT_INS, KNOWN_FACTS, evaluate_rules, referenced_facts
from sessions import Session


DHAKA = timezone(timedelta(hours=6))
OUTGOING = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


def path(event: dict, name: str):
    value = event
    for part in name.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def same(left, right):
    return left is not None and type(left) is type(right) and left == right


def timestamp(event):
    return datetime.fromisoformat(event["ts"])


def failed(event):
    return event.get("success") is False


def succeeded(event):
    return event.get("success") is True


def large(event):
    return type(event.get("amount")) is int and event["amount"] >= 10000


def small(event):
    return type(event.get("amount")) is int and event["amount"] <= 100


def new_payee(event):
    return path(event, "counterparty.first_seen") is None


@dataclass(frozen=True)
class Window:
    types: tuple[str, ...]
    key: str
    minutes: int
    aggregate: str = "count"
    value: str = "amount"
    include_current: bool = False
    predicate: Callable | None = None


WINDOWS = {
    "f.agents_90m": Window(("MFS_CASHOUT",), "account_id", 90, "distinct", "agent_id", True),
    "f.bills_20m": Window(("BILL_PAY",), "account_id", 20),
    "f.card_30m": Window(("CARD_TXN",), "card_id", 30),
    "f.card_cnt_5m": Window(("CARD_TXN",), "card_id", 5),
    "f.card_count_10m": Window(("CARD_TXN",), "card_id", 10),
    "f.card_max_120m": Window(("CARD_TXN",), "card_id", 120, "max", include_current=True),
    "f.card_max_30m": Window(("CARD_TXN",), "card_id", 30, "max"),
    "f.card_txn_15m": Window(("CARD_TXN",), "card_id", 15),
    "f.cash_count_60m": Window(("MFS_CASHOUT",), "customer.id", 60),
    "f.cash_max_45m": Window(("MFS_CASHOUT",), "account_id", 45, "max"),
    "f.cashouts_10m": Window(("MFS_CASHOUT",), "account_id", 10),
    "f.cp_senders_30m": Window(("TRANSFER",), "counterparty.account_id", 30, "distinct", "account_id", True),
    "f.cust_amt_60m": Window(("TRANSFER", "LOGIN"), "customer.id", 60, "sum"),
    "f.dev_big_60m": Window(("TRANSFER", "MFS_CASHOUT"), "device_id", 60, predicate=large),
    "f.dev_fail_30m": Window(("LOGIN",), "device_id", 30, predicate=failed),
    "f.dev_people_60m": Window(("LOGIN", "TRANSFER"), "device_id", 60, "distinct", "customer.id"),
    "f.devices_60m": Window(("LOGIN",), "customer.id", 60, "distinct", "device_id"),
    "f.failed_25m": Window(("LOGIN",), "customer.id", 25, predicate=failed),
    "f.out_cnt_60m": Window(OUTGOING, "account_id", 60),
    "f.out_new_sum_90m": Window(("TRANSFER",), "account_id", 90, "sum", predicate=new_payee),
    "f.out_sum_30m_inc": Window(OUTGOING, "account_id", 30, "sum", include_current=True),
    "f.payers_60m": Window(("TRANSFER",), "counterparty.account_id", 60, "distinct", "account_id"),
    "f.senders_15m": Window(("TRANSFER",), "counterparty.account_id", 15, "distinct", "account_id", True),
    "f.senders_to_cp_60m": Window(("TRANSFER",), "counterparty.account_id", 60, "distinct", "account_id", True),
    "f.small_card_10m": Window(("CARD_TXN",), "card_id", 10, predicate=small),
    "f.tr_max_60m": Window(("TRANSFER",), "account_id", 60, "max"),
}
WINDOWS.update({f"f.failed_logins_{n}m": Window(("LOGIN",), "customer.id", n, predicate=failed)
                for n in (20, 30, 45, 60)})
WINDOWS.update({f"f.out_count_{n}m": Window(OUTGOING, "account_id", n)
                for n in (10, 15, 20, 25, 30)})
WINDOWS.update({f"f.out_sum_{n}m": Window(OUTGOING, "account_id", n, "sum")
                for n in (15, 30, 60, 90)})


@dataclass(frozen=True)
class Latest:
    types: tuple[str, ...]
    key: str
    value: str | None = None  # None means whole minutes since this event.
    predicate: Callable | None = None


LATEST = {
    "f.last_memo": Latest(("TRANSFER",), "account_id", "memo"),
    "f.last_out_memo": Latest(("TRANSFER", "MFS_CASHOUT"), "account_id", "memo"),
    "f.last_reset_method": Latest(("PASSWORD_RESET",), "customer.id", "method"),
    "f.mins_since_device_change": Latest(("DEVICE_CHANGE",), "customer.id"),
    "f.mins_since_fail": Latest(("LOGIN",), "customer.id", predicate=failed),
    "f.mins_since_login": Latest(("LOGIN",), "customer.id", predicate=succeeded),
    "f.mins_since_out": Latest(OUTGOING, "account_id"),
    "f.mins_since_reset": Latest(("PASSWORD_RESET",), "customer.id"),
    "f.mins_since_sim_swap": Latest(("SIM_SWAP",), "customer.id"),
    "f.new_device": Latest(("DEVICE_CHANGE",), "customer.id", "new_device_id"),
}


class FactContext:
    """One immutable event view; keep all processed history across rule updates.

    Decisions do not filter history. The ledger stores every accepted event once;
    invalid, duplicate, pending, or skipped events never enter that history.
    """

    def __init__(self, state: Session, event: dict):
        self.state, self.event = state, event
        self.now = timestamp(event)
        self.history = [past for past in state.history if past["seq"] < event["seq"]]

    def matching(self, spec):
        key = path(self.event, spec.key)
        return [past for past in self.history
                if past["type"] in spec.types and same(key, path(past, spec.key))
                and (spec.predicate is None or spec.predicate(past))]

    def window(self, spec):
        if path(self.event, spec.key) is None:
            return None
        lower = self.now - timedelta(minutes=spec.minutes)
        events = [past for past in self.matching(spec) if lower <= timestamp(past) <= self.now]
        if (spec.include_current and self.event["type"] in spec.types
                and (spec.predicate is None or spec.predicate(self.event))):
            events.append(self.event)
        if spec.aggregate == "count":
            return len(events)
        values = [path(past, spec.value) for past in events]
        if spec.aggregate == "distinct":
            return len({(type(value).__name__, json.dumps(value, sort_keys=True, ensure_ascii=False))
                        for value in values if value is not None})
        numbers = [value for value in values if type(value) is int]
        if spec.aggregate == "sum":
            return sum(numbers)
        return max(numbers, default=None)

    def latest(self, spec):
        if path(self.event, spec.key) is None:
            return None
        events = self.matching(spec)
        if not events:
            return None
        latest = max(events, key=lambda past: past["seq"])
        # Missing fields on the latest event must not fall back to an older one.
        return (path(latest, spec.value) if spec.value is not None
                else int((self.now - timestamp(latest)).total_seconds() // 60))

    def builtin(self, name):
        event = self.event
        if name == "account.balance":
            account = self.state.accounts.get(event.get("account_id"))
            return account.balance if account is not None else None
        if name == "txn.hour":
            return self.now.astimezone(DHAKA).hour
        if name == "txn.geo_is_home":
            geo, home = event.get("geo"), path(event, "customer.home_geo")
            return same(geo, home) if geo is not None and home is not None else None
        if name == "txn.amount_pct_of_monthly_avg":
            amount, average = event.get("amount"), path(event, "customer.avg_monthly_out")
            return amount * 100 // max(1, average) if type(amount) is int and type(average) is int else None
        if event["type"] != "TRANSFER":
            return None
        if name == "counterparty.is_new":
            payee = event.get("counterparty", {})
            return payee["first_seen"] is None if "first_seen" in payee else None
        if name == "counterparty.first_seen_days":
            first = path(event, "counterparty.first_seen")
            return (self.now.astimezone(DHAKA).date() - date.fromisoformat(first)).days if first is not None else None
        if name == "counterparty.confirmed_fraud":
            return path(event, "counterparty.account_id") in self.state.confirmed_fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            customer, payee = path(event, "customer.id"), path(event, "counterparty.account_id")
            additions = [past for past in self.history if past["type"] == "BENEFICIARY_ADD"
                         and same(customer, path(past, "customer.id"))
                         and same(payee, path(past, "beneficiary.account_id"))]
            if additions:
                latest = max(additions, key=lambda past: past["seq"])
                return int((self.now - timestamp(latest)).total_seconds() // 60)
        return None

    def get(self, name):
        if self.event["type"] not in OUTGOING:
            return None
        if name in WINDOWS:
            return self.window(WINDOWS[name])
        if name in LATEST:
            return self.latest(LATEST[name])
        return self.builtin(name) if name in BUILT_INS else None


def compute_facts(state: Session, event: dict, names) -> dict:
    context = FactContext(state, event)
    return {name: context.get(name) for name in sorted(set(names)) if name in KNOWN_FACTS}


def evaluate_session_rules(state: Session, event: dict, compiled_rules: dict | None = None):
    """Ledger callback: calculate only facts referenced by enabled compiled rules."""
    # Resolve live rules when processing, rather than when a request arrives.
    # This also keeps future buffered events on the correct ruleset.
    if compiled_rules is None:
        compiled_rules = state.compiled_rules
    if compiled_rules is None:
        raise ValueError("Session rules are not initialized")
    names = set().union(*(referenced_facts(rule["when"]) for rule in compiled_rules["rules"]
                          if rule["enabled"]))
    return evaluate_rules(compiled_rules, event, compute_facts(state, event, names))
