# otpguard

Passwordless one-time codes done safely: resend cooldown, attempt counting,
lockout and pluggable delivery channels.

A one-time code is easy to generate and easy to get wrong. otpguard carries the
parts that are usually left to the application: a code drawn from the system
CSPRNG and stored only as a salted digest, a resend cooldown with an absolute
cap above it, an attempt tally that survives a restart, a delivery contract, a
test mode that cannot be left switched on quietly, and a flow object that holds
them together.

## Status

Early development. The public API is not stable yet.

## Installation

```bash
pip install otpguard
pip install "otpguard[redis]"   # for the redis adapter
```

Python 3.10 or newer. The core library has no dependencies.

## Quickstart

Two entry points: one asks for a code, the other spends it. Every piece of state
lives in a `Storage`, so nothing below keeps state in the process.

```python
from datetime import timedelta

from otpguard import (
    LockoutPolicy,
    MemoryStorage,
    OtpFlow,
    ResendCooldown,
    StubSender,
)

flow = OtpFlow(
    MemoryStorage(),
    StubSender(),                  # a real channel goes here in a deployment
    code_ttl=timedelta(minutes=5),
    cooldown=ResendCooldown(timedelta(seconds=60)),
    lockout=LockoutPolicy(max_attempts=5, duration=timedelta(minutes=15)),
)

issued = flow.request("alice", "+15551234567")   # drawn, stored, delivered
issued.resend_allowed_at                          # when another one may be asked for

flow.verify("alice", "482913")                    # True once, False afterwards
```

`flow.request` raises `ResendTooSoon` while the cooldown is running and
`flow.verify` raises `LockedOut` while the identifier is locked; both exceptions
carry `retry_after_seconds`, ready for a `Retry-After` header. Every piece the
flow composes also works on its own, and the sections below take them one at a
time.

## The pieces

### The flow

`OtpFlow` is the two entry points with the rules already wired: `request` draws a
code, stores its digest and hands it to the channel; `verify` spends the pending
code or charges the attempt to the tally. The flow keeps nothing in the process —
the pending digest, the resend gate, the moment of the last delivery, the spend
claim and the attempt tally are five keys in the store, so any number of workers
can share one flow.

```python
from otpguard import LockedOut, ResendTooSoon

try:
    issued = flow.request("alice", "+15551234567")
except ResendTooSoon as exc:
    exc.retry_after_seconds          # 43.0
else:
    issued.code                      # the clear-text code, already delivered
    issued.expires_at                # the moment the digest runs out
    issued.resend_allowed_at         # the moment another code may go out

try:
    flow.verify("alice", candidate)  # True, or False with an attempt spent
except LockedOut as exc:
    exc.retry_after_seconds          # 812.4

flow.remaining_attempts("alice")     # 4
```

The keys are per identifier, and that is the whole state of a flow:

| Key | Holds |
| --- | --- |
| `code:<id>` | the salted digest of the pending code, for `code_ttl` |
| `sent:<id>` | the moment of the last delivery, for the cooldown interval |
| `gate:<id>` | the resend claim: the counter whose creation owns the send |
| `used:<id>` | the spend claim, so one code can succeed only once |
| `fails:<id>` | the encoded `AttemptRecord` |

The parts worth knowing about:

- **The resend gate is a counter, not a timestamp.** `request` calls
  `Storage.incr` with the cooldown as the lifetime, so whoever creates the
  counter owns the send and two requests arriving together still cost one
  message.
- **A refused delivery costs nothing.** A `DeliveryError` from the channel
  releases the gate and reaches the caller, so the cooldown has not started and
  the next request may try again.
- **A resend replaces the digest, not the tally.** The old code stops working and
  `fails:` is left alone, so the resend endpoint is not an attempt-counter reset.
- **A missing digest is a failure.** An expired or already spent code is a wrong
  code rather than an error; the only submission that costs no attempt is a
  repeat of a success.
- **Success spends the code atomically.** The spend claim is incremented before
  the digest is removed, so of several correct submissions arriving together
  exactly one is told it won.
- **The tally outlives the lock it carries.** `fails:` is written with
  `lock_duration(record)` plus `code_ttl`, so a record that expired with its own
  lock cannot take the locks it counted with it.
- **The code stays out of logs.** `RequestedCode.__repr__` masks it, as
  `Message` and `TestMode` do.

Every method takes an optional `now` for testing and requires timezone-aware
datetimes. `policy`, `pepper` and `template` are handed down to code generation,
hashing and the message; `test_mode` is consulted on verification, after the
stored digest.

### Codes

Codes come from the system CSPRNG, are stored as a salted HMAC-SHA256 digest and
are compared in constant time. The clear-text code exists only long enough to be
delivered.

```python
from otpguard import generate_code, hash_code, verify_code

code = generate_code()                  # '482913'
stored = hash_code(code).encode()       # 'hmac-sha256$<salt>$<digest>'

verify_code("482913", stored)           # True
verify_code("000000", stored)           # False
```

Length and alphabet are configurable. The bundled `UPPERCASE_UNAMBIGUOUS`
alphabet drops the characters that are easy to confuse when a code is read aloud
or copied by hand:

```python
from otpguard import UPPERCASE_UNAMBIGUOUS, CodePolicy

policy = CodePolicy(length=8, alphabet=UPPERCASE_UNAMBIGUOUS)
policy.entropy_bits                       # 39.2

code = generate_code(policy)              # 'K7H2MQ4B'
stored = hash_code(code, policy)
verify_code("k7h2-mq4b", stored, policy)  # True, separators and case are folded
```

Pass a `pepper` to bind digests to a secret kept outside the database, so a
leaked table alone cannot be attacked offline:

```python
stored = hash_code(code, pepper=SERVER_SECRET)
verify_code(candidate, stored, pepper=SERVER_SECRET)
```

### Resend cooldown

A second code cannot be requested before the cooldown elapses, and the caller
learns exactly how long is left. The cooldown holds no state itself: store the
moment of the last delivery next to the pending code and pass it back.

```python
from datetime import timedelta
from otpguard import ResendCooldown, ResendTooSoon

cooldown = ResendCooldown(timedelta(seconds=60))

try:
    cooldown.check(last_sent_at)        # None on the first request
except ResendTooSoon as exc:
    exc.retry_after                     # timedelta(seconds=43)
    exc.retry_after_seconds             # 43.0
```

`retry_after()` returns the same remaining time without raising, `allows()`
answers with a bool, and `next_allowed_at()` gives the absolute moment the next
code may go out. Timestamps must be timezone-aware; any offset works.

### Quotas

The cooldown is a floor, not a ceiling: sixty seconds between codes still allows
1440 of them a day, and every one costs money. `Quota` is the ceiling — how many
times one subject may spend something inside one window, counted in the same
`Storage` as everything else.

```python
from datetime import timedelta
from otpguard import MemoryStorage, Quota, QuotaExceeded

store = MemoryStorage()
daily = Quota(limit=10, window=timedelta(days=1), scope="sends:day")

try:
    daily.claim(store, identifier)      # 1, then 2, then 3...
except QuotaExceeded as exc:
    exc.retry_after_seconds             # 86400.0
else:
    flow.request(identifier, destination)

daily.used(store, identifier)           # 3
daily.remaining(store, identifier)      # 7
daily.allows(store, identifier)         # True while there is room
```

The subject is whatever is worth capping, and that is the point: an identifier
for a daily send cap, a country code or number prefix to catch a flood spread
over fresh identifiers, the address a request came from to catch one guess spread
over many accounts. Each `scope` is a namespace of its own in the store, so
several quotas can watch the same subject.

The parts worth knowing about:

- **The claim is the count.** `claim` increments first and refuses afterwards, so
  two requests arriving together cannot both find room for the last send.
- **A refused claim still counts.** The lifetime is attached when the counter is
  created, so the window belongs to the first claim and hammering a spent quota
  cannot push the reset out.
- **`check` spends nothing.** Use it to answer "would this be allowed", and
  `claim` where the decision is actually made.
- **The wait is the whole window.** How much of a counter's lifetime is left is
  not part of the `Storage` contract, so `retry_after` overstates the wait rather
  than inviting a retry that is still refused.

### Attempt counting and lockout

Wrong codes are counted per identifier: after `max_attempts` of them the
identifier is locked for `duration`. The whole state of a lockout is a small
`AttemptRecord` you persist alongside the pending code, so a redeploy does not
hand an attacker a fresh set of attempts.

```python
from datetime import timedelta
from otpguard import AttemptRecord, LockedOut, LockoutPolicy

lockout = LockoutPolicy(max_attempts=5, duration=timedelta(minutes=15))

try:
    lockout.check(stored_record)             # an encoded record or None
except LockedOut as exc:
    exc.retry_after_seconds                  # 812.4
else:
    if verify_code(candidate, stored):
        record = lockout.register_success()
    else:
        record = lockout.register_failure(stored_record)
        lockout.remaining_attempts(record)   # 2

stored_record = record.encode()              # '{"failures":3}'
```

The encoded record is ASCII JSON and fits in a single column. Once the lock
expires the tally starts over, and attempts made while the identifier is locked
leave the record untouched, so hammering the endpoint cannot stretch the wait.
Methods accept either an `AttemptRecord` or its encoded form.

The restart is for the failures alone. The record also counts the locks it has
served, so a policy with an `escalation` factor can make each lock on the same
record last longer than the one before it. The factor requires a `max_duration`,
because a wait that keeps doubling with no ceiling is an account closed for good.

```python
lockout = LockoutPolicy(
    max_attempts=5,
    duration=timedelta(minutes=15),
    escalation=2,
    max_duration=timedelta(hours=4),
)

lockout.lock_duration(stored_record)   # 15 min, then 30, then 60... up to 4 h
record.locks                           # locks served so far
```

The default `escalation=1` keeps every lock the same length, a record written
before the field existed decodes as zero locks, and `register_success()` clears
the strikes with the failures: the escalation answers a run of lockouts, not an
account that eventually got in. Give the stored record a lifetime of at least
`lock_duration(record)` plus the lifetime of the code — a record that expires
with its own lock takes the strikes with it.

### Storage

Everything above is deliberately stateless, so the pending digest, the moment of
the last delivery and the attempt tally have to live somewhere. `Storage` is the
contract that somewhere has to meet: `get`, `set`, `incr` and `delete`, with a
lifetime attached to the key.

```python
from datetime import timedelta
from otpguard import MemoryStorage

store = MemoryStorage()
store.set("code:alice", stored, timedelta(minutes=5))
store.get("code:alice")                            # the digest, until it expires
store.incr("fails:alice", timedelta(minutes=15))   # 1, then 2, then 3...
```

`MemoryStorage` lives in the process and suits tests and a single worker. Once
there is more than one, hand the redis adapter a client; keys are prefixed so
the database can be shared with the rest of the application.

```python
import redis
from otpguard import RedisStorage

store = RedisStorage(redis.Redis(), prefix="otpguard:")
```

`incr` attaches the lifetime only when the counter is created, so a burst of
wrong codes cannot push the window further out. Any object with the four methods
will do; `isinstance(store, Storage)` answers whether it has them.

### Delivery channels

`Sender` is the whole contract for a channel: one `send` that takes a `Message`
and raises `DeliveryError` when the channel will not carry it.

```python
from otpguard import DeliveryError, Message

class SmsSender:
    def __init__(self, client):
        self._client = client

    def send(self, message: Message) -> None:
        try:
            self._client.send_sms(message.destination, message.body)
        except TimeoutError as exc:
            raise DeliveryError(str(exc)) from exc
```

`StubSender` stands in while there is no channel yet: it keeps messages in the
process, so a test or a local run can read the code back. A stub that reaches a
deployment accepts every code and delivers none, so each message is logged at
WARNING and the place where the application picks its channel can refuse one
outright.

```python
from otpguard import Message, StubSender, require_real_sender

sender = StubSender()
sender.send(Message("+15551234567", code))
sender.last.body                                      # '482913 is your verification code.'

sender = require_real_sender(build_sender(settings))   # raises on a stub
```

A flow carries one sender, so reaching both phone numbers and email addresses
takes something that can choose between channels. `ChannelRouter` is that
choice, and it is a sender itself, so the flow never learns there is more than
one:

```python
from otpguard import ChannelRouter

sender = ChannelRouter(
    [
        (lambda dest: dest.startswith("+"), SmsSender(sms_client)),
        (lambda dest: "@" in dest, EmailSender(smtp)),
    ]
)

sender.sender_for("+15551234567")   # the channel that destination goes to
```

The first route that claims the destination sends it. One that nothing claims
raises `UnroutableDestination`, a `DeliveryError`, so the flow releases the
resend gate and the endpoint answers exactly as it does for a delivered code —
an address nobody can reach is not a reply that confirms the address. Pass
`default=` to send everything else somewhere instead. The router reports itself
as a stub while any of its channels is one, so `require_real_sender` still
catches a half-wired deployment.

The body comes from a template, `'{code} is your verification code.'` unless you
pass another one, and `Message` keeps the code out of its own repr, so a log line
or a traceback carrying a live message does not hand it out.

### Test mode

A universal code that opens every account is the last thing a one-time code
library should carry by default, so `TestMode` is off unless it is asked for, and
asking takes both a code and the moment it stops working.

```python
from datetime import timedelta
from otpguard import TestMode

mode = TestMode()                                    # off
mode = TestMode("000111", ttl=timedelta(hours=1))    # on, and already expiring
```

`ttl` is required next to the code, must be positive and cannot exceed
`MAX_TEST_MODE_TTL`, which is one day. Switching it on logs at CRITICAL, every
accepted universal code logs at ERROR, and a code offered after it expired is
refused and logged at WARNING. Verification goes through the mode, which tries
the stored digest first, so test mode cannot shadow a real code:

```python
from otpguard import require_no_test_mode

mode.verify(candidate, stored)   # the stored digest, then the test code
mode.accepts(candidate)          # the test code alone

mode = TestMode.from_env()       # OTPGUARD_TEST_MODE_CODE + OTPGUARD_TEST_MODE_TTL
require_no_test_mode(mode)       # raises while a universal code exists at all
```

`from_env` refuses a code outright when `OTPGUARD_ENV` names a production
environment, and `require_no_test_mode` refuses a configured mode whether or not
it has already run out: the expiry is a safety net for a forgotten code, not a
licence to ship one.

## Threat notes

The library closes the holes that live in the code path. The rest of this section
is what it cannot close for you.

### Account enumeration

otpguard never learns whether an identifier exists: it sees a digest, a timestamp
and a tally. That makes enumeration entirely a property of your endpoint, and the
things that leak are the obvious ones:

- **Response shape.** Answer a request for an unknown identifier exactly as you
  answer a known one: same status, same body, same `Retry-After`. "No account
  with that number" is a free list of your users.
- **Timing.** Verification itself is a constant-time digest compare
  (`hmac.compare_digest`), and `TestMode` compares its universal code the same
  way. What leaks instead is the work around it, so avoid skipping the hash for
  a missing identifier and returning early.
- **Cooldown bookkeeping.** Run the cooldown for unknown identifiers too, or the
  presence of a wait becomes the answer.
- **Delivery errors.** A gateway rejecting an address tells you the address is
  wrong; do not pass that distinction to the client.

### Brute force

A six-digit code is 19.9 bits. It is not strong, and it is not meant to be: what
makes it safe is a short life and a hard cap on guesses.

| alphabet | length | combinations | entropy |
| --- | --- | --- | --- |
| `DIGITS` | 6 | 1.0e6 | 19.9 bits |
| `DIGITS` | 8 | 1.0e8 | 26.6 bits |
| `UPPERCASE_UNAMBIGUOUS` | 6 | 7.3e8 | 29.4 bits |
| `UPPERCASE_UNAMBIGUOUS` | 8 | 6.6e11 | 39.2 bits |

With the default policy and `max_attempts=5`, one code window gives an attacker
about a 1-in-200,000 chance. That arithmetic only holds if every one of these is
true. `OtpFlow` does all five; the list is what to hold on to if you wire the
pieces together yourself:

- **The tally is persisted.** `AttemptRecord.encode()` goes into storage next to
  the pending code. A tally held in memory is a tally an attacker resets by
  waiting for a redeploy or by reaching another worker.
- **The code is single-use.** Delete the digest on success, and treat a submission
  with no pending digest as a failure rather than an error.
- **The code expires.** Give the digest a short TTL (five minutes is typical); the
  library takes the lifetime from you and never defaults it.
- **A resend does not reset the tally.** Replace the digest on resend, leave
  `fails:` alone. Otherwise the resend endpoint is an attempt-counter reset.
- **Attempts while locked stay locked.** `register_failure` returns a locked
  record unchanged, so repeated tries neither extend nor shorten the wait.

A patient attacker waits out each lock and spends the next set of attempts, which
is what `escalation` is for: the failures restart but the strikes do not, so the
wait grows with every lock the identifier has served, up to `max_duration`. Keep
the record alive at least that long, or expiry becomes the reset.

Lockout is per identifier. An attacker spreading one guess over many identifiers
is a different shape of attack, and the counter for it is a `Quota` keyed by
source rather than by identifier:
`Quota(limit=20, window=timedelta(hours=1), scope="guesses").claim(store, address)`
in front of `flow.verify` caps the whole spread.

### SMS cost and pumping

Every delivery costs money, and a request endpoint that sends an SMS to any
number it is given is an endpoint someone can bill you for. Traffic pumping loops
it against ranges that pay the attacker a share of the fee.

- **The cooldown is a floor, not a cap.** Sixty seconds still allows 1440
  messages per identifier per day. Put a `Quota` above it:
  `Quota(limit=10, window=timedelta(days=1), scope="sends:day")` refuses the
  eleventh code of the day, so the bill has a ceiling you chose.
- **Check before you send.** The cooldown gate is claimed ahead of `sender.send`,
  so a refused request costs nothing. Generating the code first is free; sending
  it is not.
- **Cap by destination, not only by identifier.** A `Quota` whose subject is the
  country code or number prefix catches a flood spread over fresh identifiers,
  which a per-identifier cooldown never sees.
- **Prefer the cheaper channel when you can.** `Sender` is one method, so email
  or push can serve the same flow at a fraction of the cost, and a
  `ChannelRouter` picks between them per destination.
- **Watch the stub.** `StubSender` logs every message at WARNING and
  `require_real_sender` refuses one at startup — a channel that silently delivers
  nothing looks exactly like a channel that works.

### Codes in logs and stores

The clear-text code lives for one function call. `RequestedCode.__repr__`,
`Message.__repr__` and `TestMode.__repr__` mask it so a traceback or a log line
does not hand it out, and nothing in the library logs a code or a universal code.
Keep your own logging to the same rule, and if you use a pepper, keep it out of
the database whose leak it is meant to survive.

## Responses at the endpoint

The library raises; the status code is yours. This is the mapping to copy, and
the reason it looks the way it does is the section above: every row is reached
identically for an identifier you know and one you have never seen, so the
response carries no answer to "does this account exist".

| Raised | Where | Status | `Retry-After` | Log | Body may say |
| --- | --- | --- | --- | --- | --- |
| `ResendTooSoon` | `flow.request` | `429` | `ceil(exc.retry_after_seconds)` | INFO | "If that number is registered, a code is on its way." |
| `QuotaExceeded` | wherever you claim a `Quota` | `429` | `ceil(exc.retry_after_seconds)` | WARNING | whatever a success at that endpoint says |
| `LockedOut` | `flow.verify` | `429` | `ceil(exc.retry_after_seconds)` | WARNING | "Too many attempts. Try again later." |
| `DeliveryError` | `flow.request`, from the channel | whatever a success gets (`202`) | whatever a success gets | ERROR | whatever a success says |
| `StubSenderInProduction` | `require_real_sender`, at wiring | `500` | — | CRITICAL | "Something went wrong." |
| `TestModeInProduction` | `require_no_test_mode`, `TestMode.from_env` | `500` | — | CRITICAL | "Something went wrong." |
| `ValueError` | decoding stored state | `500` | — | ERROR | "Something went wrong." |

Most traffic raises nothing at all, and those answers belong in the same table:

| Outcome | Status | `Retry-After` | Log | Body may say |
| --- | --- | --- | --- | --- |
| `flow.request` returns | `202` | `ceil` of the wait to `resend_allowed_at` | INFO | "If that number is registered, a code is on its way." |
| `flow.verify` returns `True` | `200` | — | INFO | the session or token |
| `flow.verify` returns `False` | `401` | — | INFO | "That code is not valid." |

What the table is doing:

- **One body per status, built from the status alone.** Never from `str(exc)`:
  the messages name waits to one decimal place, and `TestModeInProduction` names
  environment variables. They are written for your logs.
- **Round `Retry-After` up.** The header is integer seconds; truncating 43.6 to
  43 invites a retry that is still inside the window. Both exceptions carry
  `retry_after` as a `timedelta` and `retry_after_seconds` as a float.
- **Send `Retry-After` on the success too.** A `429` that carries the header and
  a `202` that does not is a two-state oracle on its own.
- **A quota answers like the endpoint it guards.** A cap on sends is about your
  bill, not about the account, so the client gets the ordinary request response
  and the `429` is for your logs and your alerts.
- **The request endpoint has to run the cooldown for an unknown identifier.**
  Otherwise the second request within the minute gets `202` for a stranger and
  `429` for a user, and the presence of a wait is the answer.
- **Verification is uniform already.** An unknown identifier has no pending
  digest, `flow.verify` charges that to the tally like any wrong code, so it
  walks the same `401`s and reaches the same `429`.
- **`DeliveryError` is the row that tempts you.** A gateway refusing an address
  is information about the address, so the client gets the success response
  unchanged. The same goes for `UnroutableDestination`, which is one of these:
  a destination no channel claims is a fact about the address too. The price is
  that an outage then looks like success from outside, which is why it is the
  one expected exception logged at ERROR: alert on the rate, do not forward the
  distinction.
- **Malformed stored state is a fault, not a wrong code.** A `ValueError` out of
  `AttemptRecord.decode`, `HashedCode.decode` or `Storage.incr` means the state
  is not what this library wrote. Answer `500` and grant nothing — and do not
  "recover" by deleting the key, because dropping `fails:` is exactly the
  attempt-counter reset an attacker who can write junk into it is after.
- **The two production guards should never reach a handler.** Both belong where
  the application wires itself together, so they refuse to boot rather than
  serve. The `500` row is only what to do if you construct the flow per request.

## Configuration reference

No global configuration and no settings file: everything is an argument with a
default.

### Flow

| Setting | Default | What it does |
| --- | --- | --- |
| `OtpFlow(store, sender)` | required | Any `Storage` and any `Sender` |
| `OtpFlow(code_ttl=)` | required | Lifetime of the pending digest; never defaulted |
| `OtpFlow(cooldown=)` | `ResendCooldown()` | Also the lifetime of the resend gate |
| `OtpFlow(lockout=)` | `LockoutPolicy()` | Attempt cap and how long a lock lasts |
| `OtpFlow(policy=)` | `DEFAULT_POLICY` | Shape of the code and input normalization |
| `OtpFlow(test_mode=)` | off, using `policy` | Consulted after the stored digest |
| `OtpFlow(pepper=)` | `b""` | Mixed into every digest the flow writes and reads |
| `OtpFlow(template=)` | `DEFAULT_TEMPLATE` | Body of every message the flow sends |

### Codes

| Setting | Default | What it does |
| --- | --- | --- |
| `CodePolicy.length` | `6` | Characters in a generated code; at least 4 |
| `CodePolicy.alphabet` | `DIGITS` | Characters drawn from; no duplicates, no overlap with separators |
| `CodePolicy.case_sensitive` | `False` | When false, input and stored code are folded to uppercase |
| `CodePolicy.separators` | `DEFAULT_SEPARATORS` | Characters stripped from user input: space, hyphen, tab, carriage return, newline |
| `CodePolicy.entropy_bits` | — | Read-only: `length * log2(len(alphabet))` |
| `hash_code(..., pepper=)` | `b""` | Secret mixed into the digest; must be supplied again to verify |
| `hash_code(..., salt=)` | fresh 16 bytes | Override only to recompute a known digest |
| `DEFAULT_POLICY` | `CodePolicy()` | The policy used when none is passed |
| `ALGORITHM` | `"hmac-sha256"` | Prefix of an encoded digest; another algorithm never verifies |
| `SALT_BYTES` | `16` | Salt length drawn per code |
| `UPPERCASE_UNAMBIGUOUS` | 30 characters | Uppercase letters and digits without `0/O`, `1/I`, `5/S` |

### Cooldown and lockout

| Setting | Default | What it does |
| --- | --- | --- |
| `ResendCooldown.interval` | `DEFAULT_COOLDOWN` (60s) | Minimum delay between two deliveries to one identifier |
| `LockoutPolicy.max_attempts` | `DEFAULT_MAX_ATTEMPTS` (5) | Wrong codes allowed before the identifier is locked |
| `LockoutPolicy.duration` | `DEFAULT_LOCKOUT` (15 min) | How long the first lock on a record lasts |
| `LockoutPolicy.escalation` | `1.0` | Factor every further lock on the same record multiplies by |
| `LockoutPolicy.max_duration` | `None` | Ceiling on an escalating lock; required above `1.0` |
| `LockoutPolicy.lock_duration()` | — | How long the next lock would last, and the lifetime the record needs |
| `AttemptRecord.locks` | `0` | Locks the record has served; absent from an older encoded record |

Both take an optional `now` on every method for testing, and require
timezone-aware datetimes.

### Quotas

| Setting | Default | What it does |
| --- | --- | --- |
| `Quota.limit` | required | Claims allowed inside one window; at least 1 |
| `Quota.window` | required | Lifetime of the counter, anchored to the first claim |
| `Quota.scope` | `DEFAULT_SCOPE` (`"sends"`) | Namespace of the key, `<scope>:<subject>` |
| `Quota.claim(store, subject)` | — | Counts one use, raising `QuotaExceeded` past the cap |
| `Quota.check(store, subject)` | — | Raises without spending anything |
| `Quota.used()` / `.remaining()` / `.allows()` | — | Read the counter for a subject |
| `Quota.key(subject)` | — | The key the count lives under; pick a scope of your own |

### Storage

| Setting | Default | What it does |
| --- | --- | --- |
| `MemoryStorage(clock=)` | `time.monotonic` | Time source; replace it to test expiry |
| `MemoryStorage.purge()` | — | Drops entries whose lifetime has run out |
| `RedisStorage(client)` | required | Any synchronous redis-py-shaped client |
| `RedisStorage(prefix=)` | `DEFAULT_PREFIX` (`"otpguard:"`) | Key prefix, so the database can be shared |
| `ttl` on `set` / `incr` | `None` | No lifetime at all; the caller picks every TTL |

### Channels

| Setting | Default | What it does |
| --- | --- | --- |
| `Message.template` | `DEFAULT_TEMPLATE` | Body text; must contain `{code}` |
| `StubSender(logger=)` | `otpguard.channels` logger | Where the stub's WARNING per message goes |
| `ChannelRouter(routes)` | `()` | `(predicate, sender)` pairs; the first claim sends |
| `ChannelRouter(default=)` | `None` | Where a destination no route claims goes |
| `ChannelRouter.sender_for(dest)` | — | The channel a destination would go to |
| `ChannelRouter.is_stub` | — | True while any channel behind the router is a stub |
| `require_real_sender(sender)` | — | Raises `StubSenderInProduction` for anything with `is_stub` |

### Test mode

| Setting | Default | What it does |
| --- | --- | --- |
| `TestMode(universal_code)` | `None` | Off unless a code is passed |
| `TestMode(ttl=)` | required with a code | Positive, and at most `MAX_TEST_MODE_TTL` (24h) |
| `TestMode(policy=)` | `DEFAULT_POLICY` | Normalization applied to the universal code |
| `TestMode(logger=)` | `otpguard.testmode` logger | Where CRITICAL, ERROR and WARNING lines go |
| `require_no_test_mode(mode)` | — | Raises `TestModeInProduction` while a code is configured |

Environment variables, read by `TestMode.from_env()`:

| Variable | Meaning |
| --- | --- |
| `OTPGUARD_TEST_MODE_CODE` | The universal code; absent or blank leaves the mode off |
| `OTPGUARD_TEST_MODE_TTL` | Lifetime in seconds; mandatory when a code is set |
| `OTPGUARD_ENV` | Deployment name; `live`, `prod` or `production` refuses a code outright |

## Development

```bash
pip install -e .
python -m pytest
```

## License

MIT

Maintained by [Shipmind Labs](https://shipmindlabs.com).
