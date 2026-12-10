"""In-memory state owned by each simulated banking night."""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any
import json

from compiler import CompilationError, compile_ruleset


def ack() -> dict[str, Any]:
    return {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }


def same_payload(left: dict, right: dict) -> bool:
    """Object key order is irrelevant, but JSON types are significant."""
    return json.dumps(left, sort_keys=True, ensure_ascii=False) == json.dumps(right, sort_keys=True, ensure_ascii=False)


@dataclass
class Account:
    customer_id: str
    balance: int


@dataclass
class Hold:
    account_id: str
    amount: int
    recipient_id: str | None = None


@dataclass
class Session:
    config: dict[str, Any]
    accounts: dict[str, Account]
    # Keep the English source alongside the executable compiled rules.
    rules: dict[str, Any]
    compiled_rules: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    payloads: dict[int, dict[str, Any]] = field(default_factory=dict)
    responses: dict[int, tuple[int, dict[str, Any]]] = field(default_factory=dict)
    pending: dict[int, Any] = field(default_factory=dict)
    coordinator: Any = None
    next_seq: int = 2
    open_holds: dict[int, Hold] = field(default_factory=dict)
    frozen_accounts: set[str] = field(default_factory=set)
    confirmed_fraud_payees: set[str] = field(default_factory=set)
    holds_by_hour: dict[str, int] = field(default_factory=dict)


class SessionStore:
    def __init__(self):
        self.sessions: dict[str, Session] = {}

    def start(self, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Create state once, or replay the original start without resetting it.

        This synchronous operation has no await points, so initialization cannot
        interleave within the single server process. Later events use its coordinator.
        """
        session_id = event["session_id"]
        if session_id in self.sessions:
            state = self.sessions[session_id]
            if not same_payload(event, state.payloads[1]):
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return deepcopy(state.responses[1])

        config = deepcopy(event["config"])
        try:
            compiled = compile_ruleset(config["rules"])
            status, response = 200, ack()
        except CompilationError:
            compiled = {"version": config["rules"]["version"],
                        "default": deepcopy(config["rules"]["default"]), "rules": []}
            status, response = 422, {"error": "COMPILATION_FAILED"}
        state = Session(
            config=config,
            accounts={
                account["account_id"]: Account(account["customer_id"], account["balance"])
                for account in config["accounts"]
            },
            rules=deepcopy(config["rules"]),
            compiled_rules=compiled,
            history=[deepcopy(event)],
            payloads={1: deepcopy(event)},
            responses={1: (status, deepcopy(response))},
        )
        self.sessions[session_id] = state
        return status, response


def validate_start(event: dict[str, Any]) -> str | None:
    """Check the initialization fields before creating any state.

    Full event/schema validation will be implemented in the validation step.
    Rulesets are guaranteed well-formed by the challenge.
    """
    if event["seq"] != 1:
        return "INVALID_FIELD"
    config = event.get("config")
    if config is None:
        return "MISSING_FIELD"
    if not isinstance(config, dict):
        return "INVALID_FIELD"
    required = ("night_start", "night_end", "hold_capacity_per_hour",
                "gap_timeout_ms", "accounts", "rules")
    if any(config.get(key) is None for key in required):
        return "MISSING_FIELD"
    if not all(isinstance(config[key], str) for key in ("night_start", "night_end")):
        return "INVALID_FIELD"
    if any(type(config[key]) is not int or config[key] < 0
           for key in ("hold_capacity_per_hour", "gap_timeout_ms")):
        return "INVALID_FIELD"
    if not isinstance(config["rules"], dict) or not isinstance(config["accounts"], list):
        return "INVALID_FIELD"
    seen = set()
    for account in config["accounts"]:
        if not isinstance(account, dict):
            return "INVALID_FIELD"
        if any(account.get(key) is None for key in ("account_id", "customer_id", "balance")):
            return "MISSING_FIELD"
        if (not isinstance(account["account_id"], str)
                or not isinstance(account["customer_id"], str)
                or type(account["balance"]) is not int
                or account["balance"] < 0):
            return "INVALID_FIELD"
        if account["account_id"] in seen:
            return "INVALID_FIELD"
        seen.add(account["account_id"])
    return None
