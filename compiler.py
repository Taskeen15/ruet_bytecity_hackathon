"""Deterministic English-to-rule compiler for the published desk conventions.

Quoted values are protected before interpreting syntax. Unrecognized syntax raises
CompilationError rather than installing a partial rule or guessing a decision.
"""

from copy import deepcopy
import json
import re


class CompilationError(ValueError):
    pass


ENUMS = {
    "18-25": "18-25", "26-35": "26-35", "36-45": "36-45", "46-59": "46-59", "60+": "60+",
    "elderly": "ELDERLY", "student": "STUDENT", "students": "STUDENT",
    "elderly customers": "ELDERLY", "student customers": "STUDENT",
    "salaried customers": "SALARIED", "business customers": "BUSINESS", "general customers": "GENERAL",
    "salaried": "SALARIED", "business": "BUSINESS", "general": "GENERAL",
    "expat family": "EXPAT_FAMILY", "expat families": "EXPAT_FAMILY",
    "online": "ONLINE", "pos": "POS", "point of sale": "POS", "point-of-sale": "POS",
    "npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS", "internal": "INTERNAL",
    "fraud": "FRAUD", "legit": "LEGIT",
    "login": "LOGIN", "transfer": "TRANSFER", "mfs cash-out": "MFS_CASHOUT",
    "card payment": "CARD_TXN", "bill payment": "BILL_PAY",
    "sim swap": "SIM_SWAP", "device change": "DEVICE_CHANGE",
    "password reset": "PASSWORD_RESET", "beneficiary add": "BENEFICIARY_ADD",
    "salary credit": "SALARY_CREDIT", "incoming remittance": "REMITTANCE_IN",
}
REASONS = {
    "account takeover": "ACCOUNT_TAKEOVER", "mule activity": "MULE_ACTIVITY",
    "social engineering scam": "SOCIAL_ENGINEERING_SCAM", "card testing": "CARD_TESTING",
    "dormant reactivation": "DORMANT_REACTIVATION",
}


def leaf(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


def fact_name(subject: str) -> str:
    """Map a semantic description, including its scope/window, to a keyword."""
    s = re.sub(r"\s+", " ", subject).strip(" ,.:;")
    window = re.search(r"(?:in|during) (?:the )?(?:(?:last|past|previous) )?(\d+) minutes?", s)
    if window is None:
        window = re.search(r"(?:last|past|previous) (\d+) minutes?", s)
    n = int(window[1]) if window else None
    inclusive = bool(re.search(r"includ(?:e|es|ing) (?:the )?(?:current|this)|current (?:event|payment|one) (?:also )?counts|this (?:event|payment|one) (?:also )?counts", s))
    is_sum = bool(re.search(r"\bsum\b|total (?:amount|taka)|combined amount", s))
    is_max = bool(re.search(r"\bmaximum\b|\blargest\b|\bbiggest\b|\bhighest\b", s))
    distinct = bool(re.search(r"\bdifferent\b|\bdistinct\b|\bunique\b", s))
    if ("payee" not in s and "recipient" not in s
            and re.search(r"(?:it's|this is|the event is) a (?:login|transfer|card payment|bill payment|mfs cash-out)", s)):
        return "event.type"
    if re.search(r"event.*type|kind of event", s):
        return "event.type"
    outgoing = "outgoing payment" in s
    cash = bool(re.search(r"cash[- ]outs?", s))
    card = "card" in s
    login = bool(re.search(r"logins?|log in|logged in", s))
    failed = bool(re.search(r"fail|unsuccessful", s))
    if n is not None:
        if outgoing:
            if is_max or distinct:
                return f"undefined.outgoing_aggregate_{n}m"
            if is_sum:
                return f"f.out_sum_{n}m" + ("_inc" if inclusive else "")
            return f"f.out_count_{n}m" if n != 60 else "f.out_cnt_60m"
        if login and failed:
            if "same device" in s:
                return f"f.dev_fail_{n}m"
            return f"f.failed_logins_{n}m" if n != 25 else "f.failed_25m"
        if login and distinct and ("device" in s) and ("customer" in s):
            return f"f.dev_people_{n}m" if "same device" in s else f"f.devices_{n}m"
        if login and is_sum and "transfer" in s:
            return f"f.cust_amt_{n}m"
        if card:
            if is_sum or distinct:
                return f"undefined.card_aggregate_{n}m"
            if is_max:
                return f"f.card_max_{n}m"
            if re.search(r"small|at most 100\b|100 (?:taka )?or less", s):
                return f"f.small_card_{n}m"
            return {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m"}.get(n, f"f.card_{n}m")
        if "same device" in s and "10000" in s and "transfer" in s and cash:
            return f"f.dev_big_{n}m"
        if distinct and "agent" in s and cash:
            return f"f.agents_{n}m"
        if cash:
            if is_sum or distinct:
                return f"undefined.cash_aggregate_{n}m"
            if is_max:
                return f"f.cash_max_{n}m"
            return f"f.cash_count_{n}m" if "same customer" in s else f"f.cashouts_{n}m"
        if "bill payment" in s:
            if is_sum or is_max or distinct:
                return f"undefined.bill_aggregate_{n}m"
            return f"f.bills_{n}m"
        if distinct and ("sender" in s or "sending account" in s or "source account" in s or "account" in s) and ("payee" in s or "recipient" in s):
            if n == 60:
                return "f.senders_to_cp_60m" if inclusive else "f.payers_60m"
            return f"f.senders_{n}m" if n == 15 else f"f.cp_senders_{n}m"
        if "transfer" in s and is_sum and ("new payee" in s or "first paid" in s or "first seen" in s or "missing or null" in s):
            return f"f.out_new_sum_{n}m"
        if "transfer" in s and is_max:
            return f"f.tr_max_{n}m"
    if "beneficiar" in s and ("minutes" in s or "ago" in s or "added" in s or "since" in s):
        return "counterparty.mins_since_beneficiary_add"
    if "sim" in s and ("swap" in s or "replaced" in s):
        return "f.mins_since_sim_swap"
    if "device" in s and ("change" in s or "moved" in s):
        return "f.new_device" if ("new device" in s and "minutes" not in s and "ago" not in s) else "f.mins_since_device_change"
    if "reset" in s:
        return "f.last_reset_method" if "method" in s or "how" in s else "f.mins_since_reset"
    if login:
        return "f.mins_since_fail" if failed else "f.mins_since_login"
    if "memo" in s and ("last" in s or "latest" in s or "most recent" in s):
        return "f.last_out_memo" if cash else "f.last_memo"
    if outgoing and ("ago" in s or "minutes since" in s):
        return "f.mins_since_out"
    if "fraud" in s and ("payee" in s or "recipient" in s):
        return "counterparty.confirmed_fraud"
    if ("payee" in s or "recipient" in s) and ("days" in s or "calendar" in s):
        return "counterparty.first_seen_days"
    if ("payee" in s or "recipient" in s) and ("new" in s or "never paid" in s):
        return "counterparty.is_new"
    if "percent" in s or "percentage" in s:
        return "txn.amount_pct_of_monthly_avg"
    if "balance" in s or "could still spend" in s:
        return "account.balance"
    if "hour" in s and ("clock" in s or "dhaka" in s or "event" in s or "payment" in s):
        return "txn.hour"
    if "home" in s and ("geo" in s or "location" in s or "place" in s):
        return "txn.geo_is_home"
    fields = [
        (r"merchant.*country", "merchant.country"), (r"merchant.*categor", "merchant.category"),
        (r"merchant.*(?:id|identifier)", "merchant.id"), (r"biller.*categor|bill.*categor", "biller_category"),
        (r"payee.*bank|recipient.*bank", "counterparty.bank"),
        (r"payee.*name|recipient.*name", "counterparty.name"),
        (r"payee.*account|recipient.*account", "counterparty.account_id"),
        (r"first.*paid.*date|first.seen.*date", "counterparty.first_seen"),
        (r"monthly.*(?:average|outgoing)|average monthly", "customer.avg_monthly_out"),
        (r"account.*age|days.*opened", "customer.account_age_days"),
        (r"last active|days.*last activity|inactiv", "customer.last_active_days"),
        (r"age band|aged", "customer.age_band"), (r"segment|elderly|salaried|students?|business customers", "customer.segment"),
        (r"customer.*home", "customer.home_geo"), (r"customer.*(?:id|identifier)", "customer.id"),
        (r"entry mode|point of sale|online card", "entry_mode"), (r"rail|sent by|sent via", "rail"),
        (r"memo|note written", "memo"), (r"source country|remittance.*country", "source_country"),
        (r"salary.*source|who paid.*salary", "source"), (r"reset.*method", "method"),
        (r"new device.*(?:id|identifier)", "new_device_id"), (r"old device.*(?:id|identifier)", "old_device_id"),
        (r"device.*(?:id|identifier)", "device_id"), (r"card.*(?:id|identifier)", "card_id"),
        (r"agent.*(?:id|identifier)", "agent_id"), (r"account.*(?:id|identifier)", "account_id"),
        (r"success|whether.*login.*worked", "success"), (r"verdict", "verdict"),
        (r"event.*type|kind of event|this is a|it's a", "type"), (r"geo|location|city|district", "geo"),
        (r"amount|taka", "amount"),
    ]
    for pattern, name in fields:
        if re.search(pattern, s):
            return "event." + name
    # Undefined concepts are allowed by the language and evaluate as missing.
    return "undefined." + re.sub(r"\W+", "_", s).strip("_")


class ConditionParser:
    def __init__(self, text, strings):
        self.strings = strings
        self.predicates = []
        self.text = text

    def value(self, text):
        text = text.strip()
        text = re.sub(r"^(?:the )?(?:number|string|boolean)\s+", "", text)
        if text in self.strings:
            return self.strings[text]
        if re.fullmatch(r"-?\d+", text):
            return int(text)
        if text in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[text]
        if text in ENUMS:
            return ENUMS[text]
        raise CompilationError(f"Unrecognized value: {text}")

    def predicate(self, op, value):
        self.predicates.append((op, value))
        return f" __p{len(self.predicates) - 1}__ "

    def prepare(self):
        text = self.text
        # These parenthetical lists explain the outgoing-payment category, not a
        # Boolean group. Other parentheses remain explicit grouping punctuation.
        text = re.sub(r"\(\s*(?:a )?transfers?,\s*(?:an? )?mfs cash-outs?,\s*(?:a )?card payments?,?\s+(?:or|and)\s+(?:a )?bill payments?\s*\)", "", text)
        event_kinds = r"(?:logins?|transfers?|mfs cash-outs?|card payments?|bill payments?)"
        text = re.sub(r"\b(" + event_kinds + r")\s+(?:or|and)\s+(" + event_kinds + r")\b", r"\1 / \2", text)
        text = re.sub(r",\s*(?=including (?:this|the current))", " ", text)
        text = re.sub(r"and on top of both of those", "and", text)
        text = re.sub(r"\baged 60 or more\b", "age band is __age60__", text)
        self.strings["__age60__"] = "60+"
        text = re.sub(r"(?:all of an empty list of conditions are met|all of these empty conditions are met),? which is always true", "__true__", text)
        text = re.sub(r"(?:any (?:one )?of an empty list of conditions (?:is|are) met),? which is never true", "__false__", text)
        text = re.sub(r"is (one of|none of) an empty list of values,? which is (?:never|always) true",
                      lambda m: self.predicate("in" if m[1] == "one of" else "not_in", []), text)
        text = re.sub(r"(?:contains any of these,? ignoring case\s*:?\s*|contains any of )(?:an )?empty list of (?:values|strings),?(?: ignoring case,?)? which is never true",
                      lambda m: self.predicate("contains_any", []), text)
        literal = r"(?:(?:the )?(?:number|string|boolean)\s+)?(?:__q\d+__|__age60__|18-25|26-35|36-45|46-59|60\+|-?\d+|true\b|false\b|null\b|" + "|".join(re.escape(v) for v in sorted(ENUMS, key=len, reverse=True)) + r")(?![\w+-])"
        list_pattern = (r"(?:is (one of|none of)(?: these)?|contains any of these,? ignoring case)\s*:?\s*"
                        r"(" + literal + r"(?:\s*(?:,\s*(?:and\s+)?|\band\s+)" + literal + r")*)")

        def replace_list(m):
            values = re.findall(literal, m[2])
            op = "contains_any" if m[1] is None else ("in" if m[1] == "one of" else "not_in")
            return self.predicate(op, [self.value(v) for v in values])

        text = re.sub(list_pattern, replace_list, text)
        text = re.sub(r"is missing or null", lambda m: self.predicate("is_missing", None), text)
        # Mask comparisons before splitting connectors: 'or more' is not OR.
        prefix = r"\b(at least|no more than|at most|more than|less than|is not equal to|is something other than|is equal to|equals|is)\s+(" + literal + r")"
        ops = {"at least": "gte", "no more than": "lte", "at most": "lte", "more than": "gt", "less than": "lt",
               "is not equal to": "neq", "is something other than": "neq", "is equal to": "eq", "equals": "eq", "is": "eq"}
        suffix = r"(" + literal + r")(?:\s+(taka|minutes?|times?|days?))?(?:\s+ago)?\s+or\s+(more|less)\b"
        text = re.sub(suffix, lambda m: (m[2] or "") + self.predicate("gte" if m[3] == "more" else "lte", self.value(m[1])), text)
        text = re.sub(prefix, lambda m: self.predicate(ops[m[1]], self.value(m[2])), text)
        # Explicitly grouped forms have binary arity; spoken lists may have arity.
        text = re.sub(r"it is not the case that", " NOT ", text)
        text = re.sub(r"(?:three|3) things(?: come together)?\s*:", " ALL3 ", text)
        text = re.sub(r"(?:two|2) things(?: come together)?\s*:", " ALL2 ", text)
        text = re.sub(r"(?:four|4) things(?: come together)?\s*:", " ALL4 ", text)
        text = re.sub(r"all of these(?: are (?:true|met)| hold)?\s*:", " ALL ", text)
        text = re.sub(r"any one of these(?: is (?:true|met)| holds)?\s*:", " ANY ", text)
        text = re.sub(r"\bboth\b", " BOTH ", text)
        text = re.sub(r"\beither\b", " EITHER ", text)
        tokens = re.split(r"\s*(\bNOT\b|\bALL[234]?\b|\bANY\b|\bBOTH\b|\bEITHER\b|\band\b|\bor\b|[,;()])\s*", text)
        self.tokens = [part.strip(" .:") for part in tokens if part.strip(" .:")]
        self.index = 0

    def peek(self):
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def take(self):
        token = self.peek()
        if token is None:
            raise CompilationError("Incomplete condition")
        self.index += 1
        return token

    def separator(self, expected):
        token = self.take()
        if token in (",", ";"):
            if self.peek() == expected:
                self.take()
        elif token != expected:
            raise CompilationError(f"Expected {expected}, found {token}")

    def operand(self):
        token = self.take()
        if token == "NOT":
            return {"not": self.operand()}
        if token == "(":
            result = self.expression()
            if self.take() != ")":
                raise CompilationError("Unclosed condition group")
            return result
        if token in ("BOTH", "EITHER", "ALL2", "ALL3", "ALL4"):
            op = "or" if token == "EITHER" else "and"
            children = [self.operand()]
            count = int(token[-1]) if token[-1].isdigit() else 2
            for _ in range(count - 1):
                self.separator(op)
                children.append(self.operand())
            return {"any" if op == "or" else "all": children}
        if token in ("ALL", "ANY"):
            return self.expression("and" if token == "ALL" else "or")
        if token == "__true__":
            return {"all": []}
        if token == "__false__":
            return {"any": []}
        if token in ("and", "or", ",", ";", ")"):
            raise CompilationError("Missing condition operand")
        return self.atom(token)

    def expression(self, forced=None):
        children = [self.operand()]
        connector = forced
        while self.peek() in ("and", "or", ",", ";"):
            token = self.take()
            if token in (",", ";"):
                token = self.take() if self.peek() in ("and", "or") else (forced or "and")
            if connector is not None and token != connector:
                raise CompilationError("Mixed AND/OR requires explicit grouping")
            connector = token
            children.append(self.operand())
        return children[0] if len(children) == 1 else {"any" if connector == "or" else "all": children}

    def atom(self, text):
        predicates = re.findall(r"__p(\d+)__", text)
        if len(predicates) > 1:
            # Published features can contain a filter comparison inside their
            # description, separate from the comparison against the feature value.
            candidates = []
            for selected in predicates:
                subject = text.replace(f"__p{selected}__", "")
                filters = [self.predicates[int(p)] for p in predicates if p != selected]
                for p in predicates:
                    if p == selected:
                        continue
                    op, value = self.predicates[int(p)]
                    wording = {("lte", 100): "at most 100", ("gte", 10000): "at least 10000",
                               ("is_missing", None): "missing or null", ("eq", False): "false"}.get((op, value)) if not isinstance(value, list) else None
                    subject = subject.replace(f"__p{p}__", wording or "__unsupported_filter__")
                fact = fact_name(subject)
                expected = ([("lte", 100)] if fact.startswith("f.small_card_") else
                            [("gte", 10000)] if fact.startswith("f.dev_big_") else
                            [("is_missing", None)] if fact.startswith("f.out_new_sum_") else [])
                if expected and filters == expected and "__unsupported_filter__" not in subject:
                    candidates.append(leaf(fact, *self.predicates[int(selected)]))
            # The filter and outer threshold may be textually identical. If both
            # interpretations yield the exact same leaf, there is no ambiguity.
            unique = {json.dumps(candidate, sort_keys=True): candidate for candidate in candidates}
            if len(unique) != 1:
                raise CompilationError("Ambiguous comparisons in a feature description")
            return next(iter(unique.values()))
        subject = re.sub(r"__p\d+__", "", text).strip()
        fact = fact_name(subject)
        if predicates:
            op, value = self.predicates[int(predicates[0])]
            return leaf(fact, op, value)
        if fact in ("counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home"):
            negative = bool(re.search(r"\bnot\b|different|differs|away from", subject))
            return leaf(fact, "eq", not negative)
        for wording, enum in sorted(ENUMS.items(), key=lambda item: len(item[0]), reverse=True):
            if re.search(r"\b" + re.escape(wording) + r"\b", subject):
                if fact in ("event.customer.segment", "event.rail", "event.entry_mode", "event.type"):
                    return leaf(fact, "eq", enum)
        raise CompilationError(f"No comparison recognized: {text}")

    def parse(self):
        self.prepare()
        result = self.expression()
        if self.peek() is not None:
            raise CompilationError(f"Unexpected condition text: {self.peek()}")
        return result


def compile_rule(rule):
    strings = {}

    def protect(match):
        key = f"__q{len(strings)}__"
        strings[key] = json.loads(match[0])
        return key

    text = re.sub(r'"(?:\\.|[^"\\])*"', protect, rule["text"])
    text = re.sub(r"\s+", " ", text.replace("’", "'").replace("–", "-")).lower().strip()
    outcome = re.search(r"\b(approve|hold|decline) it(?: for the analysts)?\s+(?:as (?:an? )?(account takeover|mule activity|social engineering scam|card testing|dormant reactivation)|with (no fraud reason))", text)
    if outcome is None:
        raise CompilationError("Missing decision or reason")
    decision = outcome[1].upper()
    reason = REASONS[outcome[2]] if outcome[2] else "NONE"
    prefix = text[:outcome.start()]
    text = text[:outcome.start()] + " " + text[outcome.end():]
    stop_patterns = r"(?:don't|do not) check any further rules|keep checking the rest"
    flags = list(re.finditer(stop_patterns, text))
    if len(flags) != 1:
        raise CompilationError("Expected exactly one stop/continue instruction")
    stop = not flags[0][0].startswith("keep")
    text = text[:flags[0].start()] + " " + text[flags[0].end():]
    freeze = bool(re.search(r"\bfreeze the account\b", text))
    text = re.sub(r"\bfreeze the account\b", "", text)
    if freeze and decision != "DECLINE":
        raise CompilationError("Only DECLINE rules may freeze")
    text = re.sub(r"[.,;]?\s*once that matches\s*,?", "", text)
    if prefix.lstrip().startswith("if "):
        remainder = text[len(prefix):]
        if re.sub(r"\band\b|\bthen\b|[\s,.;]", "", remainder):
            raise CompilationError("Unexpected text after the outcome")
        condition_text = re.sub(r"^\s*if\s+", "", prefix)
        condition_text = re.sub(r",?\s*then\s*$", "", condition_text).strip(" ,.;")
        condition = ConditionParser(condition_text, strings).parse()
        return {"id": rule["id"], "priority": rule["priority"], "enabled": rule["enabled"],
                "when": condition, "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}
    text = text.strip(" ,.;")
    text = re.sub(r"^(?:and\s+)?(?:if|when)\s+", "", text)
    text = re.sub(r"^(?:and\s+)+", "", text)
    text = re.sub(r"(?:\s|[,.;]|\bthen\b|\band\b)+$", "", text).strip(" ,.;")
    # Outcome-first rules can leave an 'and ... when' connector after removal.
    text = re.sub(r"^[ ,]*(?:and\s+)?when\s+", "", text)
    condition = ConditionParser(text, strings).parse()
    return {"id": rule["id"], "priority": rule["priority"], "enabled": rule["enabled"],
            "when": condition, "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


def compile_ruleset(ruleset):
    try:
        return {"version": ruleset["version"], "default": deepcopy(ruleset["default"]),
                "rules": [compile_rule(rule) for rule in ruleset["rules"] if rule["enabled"]]}
    except (ValueError, KeyError, TypeError, IndexError) as error:
        raise CompilationError(str(error)) from error
