from copy import deepcopy
import asyncio
import json
from pathlib import Path
import unittest

from app import app
from sessions import SessionStore
from tests.test_sessions import post, post_raw


PRACTICE = Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json"


def required_paths(value, prefix=()):
    """Walk independent example payloads, not the implementation's schemas."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "memo":
                continue
            path = prefix + (key,)
            yield path, child
            yield from required_paths(child, path)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            yield from required_paths(child, prefix + (i,))


def change(event, path, value=None, delete=False):
    result = deepcopy(event)
    parent = result
    for part in path[:-1]:
        parent = parent[part]
    if delete:
        del parent[path[-1]]
    else:
        parent[path[-1]] = value
    return result


class ValidationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        deliveries = json.loads(PRACTICE.read_text())["deliveries"]
        self.start = deepcopy(deliveries[0]["event"])
        self.start["config"]["rules"]["rules"] = []
        self.transfer = deepcopy(deliveries[5]["event"])
        self.transfer["seq"] = 2
        self.profile = deepcopy(self.transfer["customer"])
        envelope = {key: self.transfer[key] for key in ("session_id", "seq", "type", "ts", "received_at")}
        money = {"customer": self.profile, "account_id": "A-113", "amount": 1000}
        self.examples = {
            "TRANSFER": self.transfer,
            "MFS_CASHOUT": {**envelope, **money, "agent_id": "G-1", "geo": "Dhaka"},
            "CARD_TXN": {**envelope, **money, "card_id": "K-1", "entry_mode": "ONLINE",
                         "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"}},
            "BILL_PAY": {**envelope, **money, "biller_category": "ELECTRICITY"},
            "SALARY_CREDIT": {**envelope, **money, "source": "Employer"},
            "REMITTANCE_IN": {**envelope, **money, "source_country": "MY"},
            "LOGIN": {**envelope, "customer": self.profile, "device_id": "D-1", "geo": "Dhaka", "success": False},
            "SIM_SWAP": {**envelope, "customer": self.profile},
            "DEVICE_CHANGE": {**envelope, "customer": self.profile, "old_device_id": "D-1", "new_device_id": "D-2"},
            "PASSWORD_RESET": {**envelope, "customer": self.profile, "device_id": "D-1", "method": "SMS_OTP"},
            "BENEFICIARY_ADD": {**envelope, "customer": self.profile,
                                "beneficiary": {"account_id": "X-1", "bank": "Other", "name": "Payee"}},
            "ANALYST_VERDICT": {**envelope, "ref_seq": 1, "verdict": "LEGIT"},
            "SESSION_END": envelope.copy(),
            "RULES_UPDATE": {**envelope, "rules": {"version": "new", "default": {"decision": "APPROVE", "reason": "NONE"},
                              "rules": [{"id": "R-1", "enabled": True, "priority": -1,
                                         "text": "If the amount is at least 50000, then hold it as card testing, and keep checking the rest."}]}},
        }
        for kind, event in self.examples.items():
            event["type"] = kind
        await self.reset()

    async def reset(self):
        app.state.session_store = SessionStore()
        self.assertEqual((await post(self.start))[0], 200)
        self.state = app.state.session_store.sessions["S-014"]

    def assert_untouched(self):
        self.assertEqual(self.state.accounts["A-113"].balance, 80000)
        self.assertEqual(self.state.next_seq, 2)
        self.assertEqual(len(self.state.history), 1)
        self.assertEqual(set(self.state.responses), {1})
        self.assertFalse(self.state.pending)
        self.assertFalse(self.state.open_holds)
        self.assertFalse(self.state.frozen_accounts)
        self.assertFalse(self.state.confirmed_fraud_payees)
        self.assertFalse(self.state.holds_by_hour)

    async def assert_error(self, event, code="INVALID_FIELD"):
        self.assertEqual(await post(event), (400, {"error": code}))
        self.assert_untouched()
        await asyncio.sleep(0)

    async def test_every_required_field_is_missing_when_absent_or_null(self):
        for kind, event in self.examples.items():
            for path, value in required_paths(event):
                with self.subTest(kind=kind, path=path, mutation="absent"):
                    await self.assert_error(change(event, path, delete=True), "MISSING_FIELD")
                if path[-1] != "first_seen":
                    with self.subTest(kind=kind, path=path, mutation="null"):
                        await self.assert_error(change(event, path, None), "MISSING_FIELD")

    async def test_wrong_types_for_all_required_fields(self):
        for kind, event in self.examples.items():
            for path, value in required_paths(event):
                wrong = ([] if isinstance(value, dict) else {} if isinstance(value, list)
                         else 1 if type(value) is bool else True if type(value) is int else 42)
                with self.subTest(kind=kind, path=path):
                    await self.assert_error(change(event, path, wrong))

    async def test_all_valid_event_types_accept_same_sequence_after_rejections(self):
        for kind, event in self.examples.items():
            await self.reset()
            with self.subTest(kind=kind):
                await self.assert_error(change(event, ("seq",), False))
                self.assertEqual((await post(event))[0], 200)
                self.assertEqual(self.state.next_seq, 3)

    async def test_start_config_required_fields_and_types(self):
        # Include non-empty rules/accounts so nested fields are exercised.
        start = json.loads(PRACTICE.read_text())["deliveries"][0]["event"]
        for path, value in required_paths(start):
            for delete, replacement in ((True, None), (False, None),
                                        (False, [] if isinstance(value, dict) else {} if isinstance(value, list)
                                         else 1 if type(value) is bool else True if type(value) is int else 42)):
                app.state.session_store = SessionStore()
                expected = "MISSING_FIELD" if delete or replacement is None else "INVALID_FIELD"
                with self.subTest(path=path, delete=delete, replacement=replacement):
                    self.assertEqual(await post(change(start, path, replacement, delete)), (400, {"error": expected}))
                    self.assertFalse(app.state.session_store.sessions)

    async def test_malformed_json_non_objects_and_non_json_constants(self):
        for raw in (b"", b"{", b"[]", b"null", b"42", b"true", b'"text"', b"\xff",
                    b'{"x":NaN}', b'{"x":Infinity}', b'{"x":-Infinity}', b'{"x":1,}'):
            with self.subTest(raw=raw):
                self.assertEqual(await post_raw(raw), (400, {"error": "MALFORMED_JSON"}))
                self.assert_untouched()

    async def test_timestamps_are_exact_whole_seconds_in_dhaka(self):
        invalid = ("2026-12-10", "2026-12-10T23:20:00Z", "2026-12-10T23:20:00+00:00",
                   "2026-12-10T23:20:00.100+06:00", "2026-12-10 23:20:00+06:00",
                   "2026-02-30T23:20:00+06:00", "2026-12-10T24:20:00+06:00",
                   "2026-12-10T23:20:60+06:00", "2026-1-10T23:20:00+06:00")
        for field in ("ts", "received_at"):
            for value in invalid:
                with self.subTest(field=field, value=value):
                    await self.assert_error(change(self.transfer, (field,), value))
        await self.assert_error(change(self.transfer, ("received_at",), "2026-12-10T23:19:59+06:00"))

    async def test_dates_require_real_calendar_dates(self):
        for value in ("2026-02-29", "2026-13-01", "2026-2-01", "2026-12-10T00:00:00+06:00", "2027-01-01", 20261210):
            with self.subTest(value=value):
                await self.assert_error(change(self.transfer, ("counterparty", "first_seen"), value))
        self.assertEqual((await post(change(self.transfer, ("counterparty", "first_seen"), "2024-02-29")))[0], 200)

    async def test_enum_values_are_exact_and_open_strings_remain_open(self):
        for kind, path, invalid in (
            ("TRANSFER", ("rail",), "SWIFT"), ("TRANSFER", ("rail",), "npsb"),
            ("TRANSFER", ("customer", "segment"), "VIP"), ("TRANSFER", ("customer", "age_band"), "60"),
            ("CARD_TXN", ("entry_mode",), "ATM"), ("ANALYST_VERDICT", ("verdict",), "legit"),
        ):
            with self.subTest(kind=kind, path=path):
                await self.assert_error(change(self.examples[kind], path, invalid))
        event = change(self.examples["PASSWORD_RESET"], ("method",), "CUSTOM_METHOD_বাংলা")
        self.assertEqual((await post(event))[0], 200)

    async def test_nonpositive_amounts_boolean_and_float_integers_are_invalid(self):
        for value in (0, -1, True, False, 1.0, 1.5, "1000"):
            with self.subTest(value=value):
                await self.assert_error(change(self.transfer, ("amount",), value))
        for field in ("account_age_days", "last_active_days", "avg_monthly_out"):
            await self.assert_error(change(self.transfer, ("customer", field), -1))
        await self.assert_error(change(self.transfer, ("seq",), 0))
        await self.assert_error(change(self.examples["ANALYST_VERDICT"], ("ref_seq",), 0))

    async def test_unknown_accounts_and_wrong_owner(self):
        await self.assert_error(change(self.transfer, ("account_id",), "A-missing"), "UNKNOWN_ACCOUNT")
        event = change(self.transfer, ("rail",), "INTERNAL")
        await self.assert_error(change(event, ("counterparty", "account_id"), "A-missing"), "UNKNOWN_ACCOUNT")
        await self.assert_error(change(self.transfer, ("customer", "id"), "C-other"))
        await self.assert_error(change(event, ("counterparty", "account_id"), "A-113"))
        await self.assert_error(change(self.examples["LOGIN"], ("customer", "id"), "C-unknown"))

    async def test_null_first_seen_and_optional_memo_are_accepted(self):
        for memo in (None, "", "টাকা পাঠান", "and decline it"):
            await self.reset()
            event = deepcopy(self.transfer)
            event["memo"] = memo
            self.assertEqual((await post(event))[0], 200)
        await self.reset()
        event.pop("memo")
        self.assertEqual((await post(event))[0], 200)

    async def test_unknown_fields_are_ignored_in_every_block(self):
        event = deepcopy(self.transfer)
        event["unknown"] = {"decision": "DECLINE", "freeze": True}
        event["customer"]["unknown"] = [1, None, {}]
        event["counterparty"]["unknown"] = False
        self.assertEqual((await post(event))[1]["decision"], "APPROVE")
        await self.reset()
        card = deepcopy(self.examples["CARD_TXN"])
        card["memo"] = ["This field is not part of CARD_TXN's schema"]
        self.assertEqual((await post(card))[0], 200)

    async def test_unknown_type_and_unknown_session_have_distinct_codes(self):
        await self.assert_error(change(self.transfer, ("type",), "UNKNOWN"), "UNKNOWN_TYPE")
        await self.assert_error(change(self.transfer, ("session_id",), "missing"), "UNKNOWN_SESSION")

    async def test_large_integer_amounts_are_not_rounded_or_truncated(self):
        self.state.accounts["A-113"].balance = 2**80
        event = deepcopy(self.transfer)
        event["amount"] = 2**70 + 7
        status, body = await post(event)
        self.assertEqual(status, 200)
        self.assertEqual(body["balance_after"], 2**80 - 2**70 - 7)

    async def test_future_verdict_reference_is_valid_but_has_no_money_effect(self):
        event = change(self.examples["ANALYST_VERDICT"], ("ref_seq",), 999)
        self.assertEqual((await post(event))[0], 200)
        self.assertEqual(self.state.accounts["A-113"].balance, 80000)

    async def test_invalid_start_relationships_create_no_session(self):
        cases = [change(self.start, ("seq",), 2),
                 change(self.start, ("config", "night_end"), self.start["config"]["night_start"]),
                 change(self.start, ("config", "accounts", 0, "balance"), -1),
                 change(self.start, ("config", "hold_capacity_per_hour"), -1),
                 change(self.start, ("config", "gap_timeout_ms"), -1)]
        duplicate = deepcopy(self.start)
        duplicate["config"]["accounts"].append(deepcopy(duplicate["config"]["accounts"][0]))
        cases.append(duplicate)
        for event in cases:
            app.state.session_store = SessionStore()
            self.assertEqual(await post(event), (400, {"error": "INVALID_FIELD"}))
            self.assertFalse(app.state.session_store.sessions)

    async def test_invalid_future_event_never_occupies_queue_and_can_be_corrected(self):
        valid = change(self.examples["CARD_TXN"], ("seq",), 3)
        valid.update(ts="2026-12-10T23:21:00+06:00", received_at="2026-12-10T23:21:00+06:00")
        invalid = change(valid, ("merchant", "country"), delete=True)
        await self.assert_error(invalid, "MISSING_FIELD")
        self.assertIsNone(self.state.coordinator.timer)
        waiting = asyncio.create_task(post(valid))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        self.assertEqual((await post(self.examples["LOGIN"]))[0], 200)
        self.assertEqual((await waiting)[0], 200)
        self.assertEqual([event["seq"] for event in self.state.history], [1, 2, 3])

    async def test_invalid_ruleset_metadata_does_not_replace_live_rules(self):
        event = deepcopy(self.examples["RULES_UPDATE"])
        event["rules"]["rules"].append(deepcopy(event["rules"]["rules"][0]))
        before = deepcopy(self.state.compiled_rules)
        await self.assert_error(event)
        self.assertEqual(self.state.compiled_rules, before)
        event = change(self.examples["RULES_UPDATE"], ("rules", "default", "decision"), "FREEZE")
        await self.assert_error(event)
        self.assertEqual(self.state.compiled_rules, before)


if __name__ == "__main__":
    unittest.main()
