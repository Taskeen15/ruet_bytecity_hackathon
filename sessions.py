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
