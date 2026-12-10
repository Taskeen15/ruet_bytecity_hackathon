"""Per-session delivery ordering for the single-process asyncio server.

All queue/ledger operations are synchronous between await points. A request waits
only on its shared result future, so missing predecessors can enter freely. A
monotonic timer drives gaps even if every waiting HTTP request is cancelled.
"""

import asyncio
from copy import deepcopy
from dataclasses import dataclass

from facts import evaluate_session_rules
from ledger import process_event
from sessions import Session, same_payload
from validation import validate_event


@dataclass
class Pending:
    event: dict
    arrived_at: float
    result: asyncio.Future


class Coordinator:
    def __init__(self, state: Session):
        self.state = state
        self.timer: asyncio.TimerHandle | None = None

    async def submit(self, event: dict) -> tuple[int, dict]:
        state, seq = self.state, event["seq"]
        if seq in state.payloads:
            if not same_payload(state.payloads[seq], event):
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return deepcopy(state.responses[seq])
        if seq < state.next_seq:
            return 409, {"error": "STALE_SEQ"}
        if seq in state.pending:
            pending = state.pending[seq]
            if not same_payload(pending.event, event):
                return 409, {"error": "PAYLOAD_MISMATCH"}
        else:
            error = validate_event(state, event)
            if error:
                return 400, {"error": error}
            loop = asyncio.get_running_loop()
            pending = Pending(deepcopy(event), loop.time(), loop.create_future())
            state.pending[seq] = pending
            self.drain()
        # Disconnecting one delivery must not cancel processing or its duplicates.
        return deepcopy(await asyncio.shield(pending.result))

    def cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def drain(self):
        self.cancel_timer()
        state = self.state
        while state.pending:
            if state.next_seq in state.pending:
                pending = state.pending.pop(state.next_seq)
                try:
                    result = process_event(state, pending.event, rule_evaluator=evaluate_session_rules)
                except Exception as error:
                    pending.result.set_exception(error)
                else:
                    pending.result.set_result(result)
                continue
            # The first buffered request observing a gap starts its deadline.
            # Duplicates and newer arrivals never extend it. Old buffered events
            # do not pay another full timeout for each missing sequence number.
            loop = asyncio.get_running_loop()
            deadline = min(p.arrived_at for p in state.pending.values()) + state.config["gap_timeout_ms"] / 1000
            if deadline <= loop.time():
                state.next_seq = min(state.pending)
                continue
            self.timer = loop.call_at(deadline, self.gap_expired)
            break

    def gap_expired(self):
        self.timer = None
        self.drain()
