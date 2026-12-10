"""Replay Night 0 and exercise reliability over real HTTP, using only stdlib.

Run with the project's virtualenv Python. Without --base-url, a temporary local
Uvicorn process is started and stopped automatically. Every run uses fresh session
IDs, so old cached responses cannot make a new run appear successful.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 8


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def same(left, right):
    """Compare JSON strictly: Python's True == 1 is not enough."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same(left[k], right[k]) for k in left)
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(same(a, b) for a, b in zip(left, right))
    return left == right


@contextmanager
def local_server():
    with socket.socket() as listener, tempfile.TemporaryFile(mode="w+") as log:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--fd", str(listener.fileno()),
             "--workers", "1", "--no-access-log", "--log-level", "warning"],
            cwd=ROOT, pass_fds=(listener.fileno(),), stdout=log, stderr=log,
        )
        try:
            base_url = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 15
            while True:
                require(process.poll() is None, "Local server exited before becoming ready")
                try:
                    with urlopen(base_url + "/health", timeout=0.5) as response:
                        if response.status == 200:
                            break
                except (URLError, TimeoutError):
                    pass
                require(time.monotonic() < deadline, "Local server did not become ready")
                time.sleep(0.05)
            yield base_url
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if sys.exc_info()[0] is not None:
                log.seek(0)
                print(log.read(), file=sys.stderr)


class Checks:
    def __init__(self, base_url, fixture):
        self.base_url = base_url.rstrip("/")
        self.fixture = fixture
        self.start_template = fixture["deliveries"][0]["event"]
        self.transfer_template = next(d["event"] for d in fixture["deliveries"] if d["event"]["type"] == "TRANSFER")
        self.run_id = uuid4().hex[:12]
        self.timings = []
        self.lock = threading.Lock()

    def request(self, event=None, raw=None, health=False):
        payload = raw if raw is not None else json.dumps(event, ensure_ascii=False).encode()
        request = Request(self.base_url + ("/health" if health else "/decide"),
                          data=None if health else payload,
                          headers={"Content-Type": "application/json"})
        start = time.perf_counter()
        try:
            response = urlopen(request, timeout=TIMEOUT)
        except HTTPError as error:
            response = error
        with response:
            status, body = response.code, json.load(response)
        elapsed = time.perf_counter() - start
        require(elapsed < TIMEOUT, f"Request exceeded {TIMEOUT}s: {event}")
        with self.lock:
            self.timings.append(elapsed)
        return status, body

    def check(self, event, expected, status=200):
        actual_status, body = self.request(event)
        require(actual_status == status, f"seq {event['seq']}: status {actual_status}, expected {status}: {body}")
        for key, value in expected.items():
            require(key in body and same(body[key], value), f"seq {event['seq']} {key}: got {body.get(key)!r}, expected {value!r}")
        if event["type"] in ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN") and status == 200:
            require(isinstance(body.get("explanation"), str) and bool(body["explanation"]), "Missing payment explanation")
        return body

    def start(self, name, balance=10000, capacity=2):
        event = deepcopy(self.start_template)
        event["session_id"] = f"{name}-{self.run_id}"
        event["config"]["accounts"] = [
            {"account_id": "A-113", "customer_id": "C-113", "balance": balance},
            {"account_id": "A-200", "customer_id": "C-200", "balance": 1000},
        ]
        event["config"]["hold_capacity_per_hour"] = capacity
        event["config"]["rules"]["rules"] = []
        self.check(event, {"decision": "ACK"})
        return event["session_id"]

    def event(self, session, seq, kind="TRANSFER", amount=1000, internal=False):
        event = deepcopy(self.transfer_template)
        ts = (datetime.fromisoformat(self.start_template["ts"]) + timedelta(seconds=seq)).isoformat()
        event.update(session_id=session, seq=seq, type=kind, amount=amount, ts=ts, received_at=ts)
        if internal:
            event["rail"] = "INTERNAL"
            event["counterparty"]["account_id"] = "A-200"
        if kind == "SALARY_CREDIT":
            event["source"] = "Employer"
        return event

    def update(self, session, seq, texts):
        event = self.event(session, seq, "RULES_UPDATE")
        event["rules"] = {"version": f"R-{seq}", "default": {"decision": "APPROVE", "reason": "NONE"},
                          "rules": [{"id": rule_id, "priority": i, "enabled": True, "text": text}
                                    for i, (rule_id, text) in enumerate(texts)]}
        self.check(event, {"decision": "ACK"})

    def practice(self):
        deliveries = deepcopy(self.fixture["deliveries"])
        for delivery in deliveries:
            delivery["event"]["session_id"] += "-" + self.run_id
        answers = {}

        def send(delivery):
            expected = {k: v for k, v in delivery["body"].items() if k != "explanation"}
            body = self.check(delivery["event"], expected, delivery["status"])
            return delivery["event"]["seq"], (delivery["status"], body)

        index = 0
        while index < len(deliveries):
            delivery = deliveries[index]
            if delivery["wave"] == "seq":
                seq, answer = send(delivery)
                answers[seq] = answer
                index += 1
                continue
            require(delivery["wave"] == "ooo", "Unsupported fixture wave")
            block = delivery["block"]
            group = {}
            while index < len(deliveries) and deliveries[index].get("block") == block and deliveries[index]["wave"] == "ooo":
                item = deliveries[index]
                group[item["event"]["seq"]] = item
                index += 1
            order = self.fixture["waves"][block]["order"]
            require(set(order) == set(group) and len(order) == len(group), "Fixture wave order does not match deliveries")
            with ThreadPoolExecutor(max_workers=len(order)) as pool:
                futures = []
                for seq in order:
                    futures.append(pool.submit(send, group[seq]))
                    time.sleep(0.02)
                answers.update(future.result() for future in futures)
        for delivery in deliveries:
            require(same(self.request(delivery["event"]), answers[delivery["event"]["seq"]]), "Duplicate did not replay original response")
        print("PASS Night 0: all expected fields, 4-before-3 wave, and duplicate replay", flush=True)

    def rush(self):
        sessions = [self.start(f"rush-{i}") for i in range(2)]
        events = [self.event(session, seq, amount=700, internal=True) for session in sessions for seq in range(2, 32)]
        events += [deepcopy(event) for event in (events[0], events[1], events[30], events[31])]
        random.Random(7).shuffle(events)

        def send(event):
            approved = event["seq"] <= 15
            balance = 10000 - min(event["seq"] - 1, 14) * 700
            self.check(event, {"decision": "APPROVE" if approved else "DECLINE",
                               "reason_codes": ["NONE"] if approved else ["INSUFFICIENT_FUNDS"],
                               "matched_rules": [], "actions": [], "balance_after": balance})

        with ThreadPoolExecutor(max_workers=64) as pool:
            list(pool.map(send, events))
        for session in sessions:
            recipient = self.event(session, 32, amount=10800)
            recipient["account_id"] = "A-200"
            recipient["customer"]["id"] = "C-200"
            self.check(recipient, {"decision": "APPROVE", "balance_after": 0})
            self.check(self.event(session, 33, amount=200), {"decision": "APPROVE", "balance_after": 0})
        print("PASS rush: two concurrent nights, 30 payments each, duplicates, exact sender/recipient balances", flush=True)

    def holds(self):
        session = self.start("holds")
        self.update(session, 2, [("HOLD", "If the amount is at least 1000, then hold it as an account takeover, and keep checking the rest.")])
        self.check(self.event(session, 3, amount=3000, internal=True), {"decision": "HOLD", "balance_after": 7000})
        verdict = self.event(session, 4, "ANALYST_VERDICT")
        verdict.update(ref_seq=3, verdict="FRAUD")
        self.check(verdict, {"decision": "ACK"})
        self.check(self.event(session, 5, amount=2000, internal=True), {"decision": "HOLD", "balance_after": 8000})
        verdict.update(seq=6, ref_seq=5, verdict="LEGIT", ts=self.event(session, 6)["ts"], received_at=self.event(session, 6)["ts"])
        self.check(verdict, {"decision": "ACK"})
        self.check(self.event(session, 7, internal=True), {"decision": "APPROVE", "reason_codes": ["HOLD_CAPACITY_EXCEEDED"], "balance_after": 7000})
        self.update(session, 8, [("FRAUD", "If the payee is confirmed as a fraudster, then decline it as mule activity, freeze the account, and don't check any further rules.")])
        self.check(self.event(session, 9, amount=500, internal=True), {"decision": "DECLINE", "reason_codes": ["MULE_ACTIVITY"],
                   "actions": [{"type": "FREEZE", "account_id": "A-113"}], "facts": {"counterparty.confirmed_fraud": True}, "balance_after": 7000})
        self.check(self.event(session, 10, "SALARY_CREDIT", amount=500), {"decision": "APPROVE", "balance_after": 7500})
        self.check(self.event(session, 11, amount=99999), {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "balance_after": 7500})
        self.update(session, 12, [])
        recipient = self.event(session, 13, amount=4000)
        recipient["account_id"], recipient["customer"]["id"] = "A-200", "C-200"
        self.check(recipient, {"decision": "APPROVE", "balance_after": 0})
        verdict.update(seq=14, ref_seq=3, verdict="LEGIT", ts=self.event(session, 14)["ts"], received_at=self.event(session, 14)["ts"])
        self.check(verdict, {"decision": "ACK"})
        self.check(self.event(session, 15, "SALARY_CREDIT", amount=1), {"decision": "APPROVE", "balance_after": 7501})
        print("PASS holds: fraud release, legit capture, capacity, confirmed payee, freeze, incoming credits", flush=True)

    def gaps(self):
        session = self.start("gaps")
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.check, self.event(session, seq, "SALARY_CREDIT"),
                                   {"decision": "APPROVE", "balance_after": balance})
                       for seq, balance in ((3, 11000), (5, 12000))]
            for future in futures:
                future.result()
        for seq in (2, 4):
            self.check(self.event(session, seq, "SALARY_CREDIT"), {"error": "STALE_SEQ"}, 409)
        changed = self.event(session, 5, "SALARY_CREDIT", amount=999)
        self.check(changed, {"error": "PAYLOAD_MISMATCH"}, 409)
        invalid = self.event(session, 6, "SALARY_CREDIT", amount="1000")
        self.check(invalid, {"error": "INVALID_FIELD"}, 400)
        self.check(self.event(session, 6, "SALARY_CREDIT", amount=1), {"decision": "APPROVE", "balance_after": 12001})
        require(self.request(raw=b'{"bad":NaN}') == (400, {"error": "MALFORMED_JSON"}), "Malformed JSON was accepted")
        print("PASS gaps: real 1500 ms timeout, multiple missing slots, stale copies, mismatches, corrected input", flush=True)

    def history(self):
        session = self.start("history", balance=80000)
        self.check(self.event(session, 2, "SIM_SWAP"), {"decision": "ACK"})
        events = [self.event(session, seq, "LOGIN") for seq in range(3, 303)]
        for event in events:
            event["success"] = False
        with ThreadPoolExecutor(max_workers=30) as pool:
            for begin in range(0, len(events), 30):
                batch = list(reversed(events[begin:begin + 30]))
                list(pool.map(lambda event: self.check(event, {"decision": "ACK"}), batch))
        self.update(session, 303, [("HISTORY", "If the customer has failed to log in 200 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.")])
        self.check(self.event(session, 304, amount=15000), {"decision": "HOLD", "balance_after": 65000,
                   "facts": {"f.failed_logins_45m": 300, "f.mins_since_sim_swap": 5}})
        print("PASS history: 300 logins recorded before a new rule reads them", flush=True)

    def run(self):
        require(self.request(health=True) == (200, {"status": "ok"}), "Health contract failed")
        self.practice()
        self.rush()
        self.holds()
        self.gaps()
        self.history()
        ordered = sorted(self.timings)
        p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
        print(f"PASS {len(ordered)} HTTP checks; p95={p95:.3f}s, max={max(ordered):.3f}s (limit {TIMEOUT}s)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="Check an existing service instead of starting a local server")
    parser.add_argument("--fixture", type=Path, default=ROOT / "Night_Watch_Night_0.json")
    args = parser.parse_args()
    try:
        fixture = json.loads(args.fixture.read_text())
        if args.base_url:
            Checks(args.base_url, fixture).run()
        else:
            with local_server() as base_url:
                Checks(base_url, fixture).run()
    except (AssertionError, OSError, ValueError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
