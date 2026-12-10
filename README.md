# Night Watch

Independent implementation of the Night Watch challenge, using Python and FastAPI.
No LLM API key is needed.

## Run locally

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn app:app --host 0.0.0.0 --port 8000
```

Check the health endpoint:

```bash
curl http://localhost:8000/health
```

Expected: HTTP 200 with `{"status":"ok"}`.

## Current progress

Steps 1–9: HTTP skeleton, isolated session state, ledger bookkeeping, a
structured rule evaluator, built-in/history facts, a local English compiler,
concurrent/out-of-order delivery coordination, full public request schemas,
and local reliability verification over real HTTP.

- `GET /health` returns the required health response.
- `POST /decide` accepts JSON objects. Malformed JSON and non-object JSON return
  HTTP 400 with `{"error":"MALFORMED_JSON"}`.
- `SESSION_START` initializes the night's accounts and opening balances, stores
  and compiles its English rules, and returns the standard `ACK` on success. An identical start is replayed
  without resetting state; a changed start at the same sequence returns HTTP 409
  `PAYLOAD_MISMATCH`.
- Each session has its own history, response cache, pending events, holds, freezes,
  confirmed fraudulent recipients, and hourly hold counters.
- Other events for unknown sessions return HTTP 400 `UNKNOWN_SESSION`.
- In-order salary credits and remittances update the balance and return `APPROVE`,
  including when the account is frozen.
- In-order money-out events follow the full credit/freeze/funds/rules/capacity
  pipeline. The public API calculates history facts, evaluates compiled rules,
  and applies the resulting decision to the ledger.
- The ledger can apply internal rule outcomes for approval, decline, hold, hourly
  capacity overflow, and freeze. The public API never accepts a client-supplied decision.
- Analyst verdicts release fraudulent holds or capture legitimate holds. Internal
  recipients are credited on approval or capture, never while a hold is open.
  Fraud verdicts mark transfer recipients as confirmed fraud, even if the transfer
  was originally approved or declined.
- Processed ledger events are cached and replayed without changing money again.
  Changed payloads at a processed sequence return `PAYLOAD_MISMATCH`.
- In-order logins, SIM swaps, device changes, password resets, beneficiary adds,
  and session ends return ACK and enter history once. Full required-field/type
  checks run before recording or buffering new events.
- Successful in-order rule updates compile and replace the full live ruleset,
  preserving history and earlier answers. Compilation failure returns HTTP 422
  `COMPILATION_FAILED` and consumes the sequence. Failed updates keep the prior
  rules; failed starts create the night with its configured default and no rules.
  Duplicates replay the original success or failure without recompiling.
- Out-of-order events wait in the session's pending queue and return their actual
  decisions when processed. Missing events are skipped after the configured gap
  deadline; late arrivals at skipped sequences return HTTP 409 `STALE_SEQ`.
- Pending duplicates share processing and receive identical responses. A changed
  pending payload returns `PAYLOAD_MISMATCH`. Invalid events never occupy slots.

State currently lives in memory in one server process. Run one worker; restarting
the server (including `--reload`) clears the nights. Deployment remains.
The handwritten compiler's wording coverage also remains
a limitation; passing the practice night does not establish hidden-test coverage.

Run the session, ledger, facts, compiler, and delivery integration checks:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

### Ledger example

| Event | Sender available | Internal recipient |
| --- | ---: | ---: |
| Opening balance | 80000 | 1000 |
| Hold an internal transfer of 5000 | 75000 | 1000 |
| Analyst says LEGIT | 75000 | 6000 |
| Repeat that verdict | 75000 | 6000 |

If the analyst instead says FRAUD, the sender returns to 80000 and the recipient
stays at 1000. Resolving the hold does not restore that hour's analyst capacity.

### Structured rule evaluator

`rule_engine.py` evaluates internal compiled rules with `all`, `any`, `not`, and
all ten published comparison operators. It applies priority/ID ordering, skips
disabled rules, honors stop flags, and reports every known computed fact read by
enabled rules (including rules after a stop). Event fields are resolved directly;
`facts.py` supplies built-in facts and history features.

The evaluator receives structured rules from the compiler; it is not an extra public endpoint.
The ledger accepts an internal evaluator callback, invoked only after the credit,
freeze, and funds checks. `evaluate_session_rules` calculates the facts referenced
by enabled compiled rules and evaluates them. Tests connect this callback to the
compiled Night 0 rules and verify the expected HOLD, facts, and balance from actual
recorded logins and SIM swaps. The API integration test sends all seven Night 0
events and checks their supplied expected responses, including the actual 4-before-3
delivery wave; only the unscored explanation wording is allowed to differ.

### Delivery ordering and concurrency

`coordinator.py` owns each session's queue and gap timer. The HTTP handler awaits
the shared result of its event, leaving the event loop free to receive predecessors
and requests from other nights. Queue changes, rule updates, and ledger changes
run synchronously between await points in one server process, so checking and
changing balances cannot interleave. Do not run multiple workers with this
in-memory implementation.

- Events process in `seq` order, independently per session. Rules and facts are
  resolved at processing time, so buffered payments see preceding rule updates,
  credits, logins, and other state changes.
- A higher sequence waiting on a gap starts a monotonic deadline based on its
  arrival at this service, using `config.gap_timeout_ms` (1500 ms in the grader).
  Neither `ts` nor `received_at` controls this delivery timer.
- New arrivals and duplicates never extend the deadline. At expiry, skip the
  missing prefix up to the smallest buffered sequence and resume processing.
  Already-waiting events retain their original deadlines across further gaps;
  a long missing run does not cause one full timeout per missing number. Skipped
  slots have no money or history effect and cannot be filled later.
- Processed duplicates replay their original status and body, including 422
  compilation failures. Pending duplicates share a future. Payload comparison
  ignores object key order but distinguishes JSON types, such as `true` versus `1`.
- Cancelling one waiting HTTP request does not cancel its shared future. Timers
  still process queued events if every waiter disconnects; a later retry retrieves
  the cached answer.

The tests cover Night 0's out-of-order wave, 30 reversed concurrent withdrawals,
internal transfers, hourly hold capacity, missing runs with a real 1500 ms timer,
stale arrivals, pending mismatches, invalid predecessor correction, rule updates
ahead of queued payments, independent sessions, and cancelled requests.

### Request validation

`validation.py` defines the envelope and all 15 event schemas, including full
customer profiles, counterparties, merchants, beneficiaries, configuration
accounts, and ruleset metadata. It validates the public API before a new event
can enter the pending queue. Low-level ledger checks remain defensive safeguards
for internal callers and isolated ledger tests.

| HTTP status | Error | Meaning |
| --- | --- | --- |
| 400 | MALFORMED_JSON | Invalid JSON, non-object root, or non-JSON NaN/Infinity constants |
| 400 | MISSING_FIELD | A required field is absent or null |
| 400 | INVALID_FIELD | Wrong type, enum, range, timestamp/date, or account ownership |
| 400 | UNKNOWN_TYPE | An unrecognized event type |
| 400 | UNKNOWN_SESSION | No start exists for the session |
| 400 | UNKNOWN_ACCOUNT | Source account or INTERNAL recipient is absent from the night |
| 409 | PAYLOAD_MISMATCH | A processed/pending sequence has a different payload |
| 409 | STALE_SEQ | The sequence was skipped and cannot be filled later |
| 422 | COMPILATION_FAILED | Valid rule input could not be compiled; consumes its turn |

No type coercion is performed: `true`, `1`, `1.0`, and `"1"` are distinct inputs;
only JSON integers meet integer fields. Amounts must be positive; balances and
profile counters must be nonnegative. Large integers stay exact. Enums are case
sensitive, while open strings such as names and password-reset methods are not
restricted to examples from the PDF.

Timestamps require whole seconds in `YYYY-MM-DDTHH:MM:SS+06:00` format with real
calendar/time values. `received_at` cannot precede `ts`. First-seen dates require
`YYYY-MM-DD`, can be null, and cannot be after the event's date. Its key is required.
Memo is optional and nullable on TRANSFER/MFS_CASHOUT; an empty string is present.
Unknown properties are ignored by validation, including fields belonging only to
other event types. Configuration has unique accounts/customers and an increasing
night interval. Money events must use their customer's account; INTERNAL
transfers must name another configured account.

Rejected 400 events change no ledger, history, cache, hold capacity, or sequence
state, and never occupy pending slots. A corrected event may reuse that sequence.
Validation tests remove/null every required example field, change its type, check
all valid event types, and exercise invalid dates/enums/accounts, optional nulls,
unknown properties, and malformed request bodies. Existing ordering and compiler
tests verify the separate 409/422 behavior.

### English rule compiler

`compiler.py` uses deterministic patterns and a recursive condition parser. No
model, API key, network request, or additional dependency is involved.

1. Protect double-quoted values so case, spacing, Bangla, escaped characters, and
   words like "and" inside data remain intact.
2. Extract the explicit decision, fraud reason, freeze instruction, and stop flag.
3. Recognize comparisons, typed values, lists, missing values, and semantic fact
   descriptions. Recognized undefined concepts/windows compile as missing facts.
4. Parse nested `both`, `either`, `all`, `any`, negation, parentheses, and spoken
   lists into structured conditions. Distinguish event-type lists and feature
   filter comparisons from Boolean connectors.
5. Install the completed ruleset atomically. Disabled rules are skipped completely.

For example:

```text
If the amount is at least 50000 and the recipient is new,
then decline it as an account takeover, freeze the account,
and don't check any further rules.
```

compiles to `all(event.amount >= 50000, counterparty.is_new == true)`, with a
DECLINE outcome, ACCOUNT_TAKEOVER reason, freeze enabled, and stop enabled.

Coverage includes both Night 0 wordings, descriptions for every published feature
and built-in fact, all operators, nested truth tables, lists, typed values, quoted
text, rule replacement, duplicate replay, and failed compilation recovery.
This is a handwritten parser, not a guarantee of understanding every possible
English paraphrase. Unsupported or ambiguous syntax returns `COMPILATION_FAILED`
instead of installing a partial rule. Novel hidden-test wording may require more
patterns; 422 is supported recovery behavior, not an expected correct answer.

### Facts and history features

`facts.py` implements the published window aggregates and latest-event features,
plus the eight built-in facts. Each feature explicitly defines its event types,
shared key, window, filter, aggregation, and current-event inclusion.

- Windows include both boundaries and use event `ts`, never `received_at` or the
  server clock. Clock hours/calendar dates use Dhaka time; elapsed minutes round down.
- Features read all processed history, including approved, held, and declined
  events, regardless of when a rule first starts reading a feature. History is not
  cleared on rule updates. Invalid events, duplicates, and pending events do not count.
- Account, customer, device, card, and recipient keys follow each definition exactly.
  Distinct values and key comparisons distinguish booleans, numbers, and strings.
- Only explicitly inclusive features count the current event. Account balance is
  captured before the payment or reservation changes it.
- Empty counts/sums are zero; empty maxima, missing keys, and absent latest events
  are null. A missing memo on the latest event never falls back to an older memo.
- Undefined keywords/windows stay missing. The response includes known computed
  facts read by all enabled rules, including rules after a stop; event fields and
  facts used only by disabled rules are omitted.

Example: at 23:20, failed logins at 22:40 and 23:03 produce
`f.failed_logins_45m = 2`; a SIM swap at 23:05 produces
`f.mins_since_sim_swap = 15`. These are calculated from history, even when the rule
that reads them was introduced at 23:10.

### Our policy for multiple matching rules

The PDFs leave outcome aggregation unspecified. Following the curator's direction
to choose a policy, our implementation uses these deterministic conventions:

1. Evaluate enabled rules by ascending priority, then rule ID in code-point order.
   A matching stop rule is included and prevents later rules from being evaluated.
2. Among the reached matching rules, choose the strongest decision:
   **DECLINE > HOLD > APPROVE**. A later approval cannot undo an earlier decline
   or hold. A stop flag ends evaluation; it does not erase earlier matches.
3. Return every reached matched rule ID in evaluation order, including rules with
   weaker decisions.
4. Collect reasons from all reached matching rules, including weaker decisions.
   Remove duplicates, preserving first occurrence. Remove `NONE` if any fraud
   reason exists; return `["NONE"]` when there is no fraud reason.
5. Use the ruleset default decision and reason only when no rule matches.
6. Freeze only when the final decision is DECLINE and a reached matched DECLINE
   rule requests a freeze. Unmatched, disabled, and unreached rules cannot freeze.
7. Apply the existing bank pipeline afterward: a final HOLD can become APPROVE
   when analyst capacity is exhausted. That system reason replaces rule reasons,
   while matched rule IDs and facts remain intact.

Examples (all named rules match and continue unless marked stop):

| Rules in evaluation order | Combined decision | Explanation |
| --- | --- | --- |
| HOLD, then APPROVE | HOLD | Approval does not undo a hold |
| DECLINE, then APPROVE + stop | DECLINE | Earlier decline remains effective |
| APPROVE + stop, then DECLINE | APPROVE | The decline rule is never reached |
| HOLD / CARD_TESTING, then DECLINE / ACCOUNT_TAKEOVER | DECLINE | Both reasons remain in that order |
| Two HOLD rules with ACCOUNT_TAKEOVER | HOLD | Reason appears once; both IDs remain |

This is our selected interpretation, not an additional rule stated in the PDFs.

### Step 9: reproducible reliability checks

Run the full unit/integration suite:

```bash
.venv/bin/python -m unittest discover -s tests -q
```

Run the real HTTP suite:

```bash
.venv/bin/python scripts/check_service.py
```

This starts a temporary one-worker Uvicorn process on an available local port,
waits for health readiness, checks the service, then stops the process. It uses
only the standard library plus the already-installed server dependencies. Every
run uses fresh session IDs so cached answers from an earlier run cannot hide bugs.
The command exits nonzero on an incorrect response or an 8-second timeout.

To check an already-running local or deployed service instead:

```bash
.venv/bin/python scripts/check_service.py --base-url http://localhost:8000
```

The HTTP suite checks:

- All supplied Night 0 response fields, the published 4-before-3 wave, required
  payment explanations, and exact duplicate replay after the night ends.
- Two concurrent nights with 30 internal payments each, shuffled deliveries and
  duplicates, checking every sender balance and independently probing recipients
  to verify that credits occurred exactly once.
- Fraud release, legitimate capture, hourly hold capacity, confirmed fraudulent
  recipients, freezes, incoming credits, and repeated analyst verdicts.
- Real 1500 ms gaps, multiple missing slots, stale arrivals, payload mismatches,
  malformed JSON, and corrected invalid input reusing its sequence.
- 300 failed logins recorded before a new rule starts reading their history.

Step 9 local result: **118 unit/integration tests and 413 real HTTP checks passed**.
The latest HTTP run measured p95 **0.061 s** and maximum **1.504 s**; the maximum
includes the intentional 1500 ms missing-event wait. These are local measurements,
not deployment or 48-hour uptime guarantees.

The compiler tests also render 100 generated nested conditions into English and
compare 20 event/fact combinations for each against the original structured
condition (2000 truth-table comparisons). This review found and fixed an erroneous
422 when a feature's filter and threshold used the same comparison, such as small
card payments of at most 100 Taka with a count threshold of at most 100. Equivalent
parse candidates now collapse to one condition; genuinely different candidates
still fail compilation. Regression tests cover both the 100 and 10000 cases.

These checks cover the published practice case and our synthetic scenarios; they
do not prove coverage of all hidden English wording or replace remote hosting
checks. See the compiler and single-worker/in-memory limitations above.

Next: Step 10, deployment and submission preparation.

The PDFs and practice JSON in this repository are the challenge references.
