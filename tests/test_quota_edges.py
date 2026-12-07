from datetime import datetime, timedelta, timezone

import pytest

from otpguard import (
    MemoryStorage,
    OtpFlow,
    Quota,
    QuotaExceeded,
    ResendCooldown,
    StubSender,
)

SUBJECT = "alice"
PHONE = "+15551234567"
WINDOW = timedelta(days=1)
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(clock):
    return MemoryStorage(clock=clock)


@pytest.fixture
def quota():
    return Quota(limit=3, window=WINDOW)


def test_a_counter_already_past_the_cap_reads_as_spent(quota, store):
    store.set(quota.key(SUBJECT), "99")

    assert quota.used(store, SUBJECT) == 99
    assert quota.remaining(store, SUBJECT) == 0
    assert not quota.allows(store, SUBJECT)
    with pytest.raises(QuotaExceeded):
        quota.check(store, SUBJECT)
    with pytest.raises(QuotaExceeded):
        quota.claim(store, SUBJECT)
    assert quota.used(store, SUBJECT) == 100


def test_the_wait_is_the_whole_window_at_the_very_end_of_it(quota, store, clock):
    for _ in range(3):
        quota.claim(store, SUBJECT)

    clock.advance(86_399)
    with pytest.raises(QuotaExceeded) as excinfo:
        quota.claim(store, SUBJECT)
    assert excinfo.value.retry_after == WINDOW
    assert excinfo.value.retry_after_seconds == pytest.approx(86_400.0)


@pytest.mark.parametrize("subject", ["", "   ", "\t"])
def test_a_blank_subject_is_refused_by_every_reader(quota, store, subject):
    with pytest.raises(ValueError):
        quota.key(subject)
    with pytest.raises(ValueError):
        quota.used(store, subject)
    with pytest.raises(ValueError):
        quota.remaining(store, subject)
    with pytest.raises(ValueError):
        quota.allows(store, subject)
    with pytest.raises(ValueError):
        quota.check(store, subject)
    with pytest.raises(ValueError):
        quota.claim(store, subject)


def test_a_value_that_is_not_a_counter_is_a_fault_for_every_reader(quota, store):
    store.set(quota.key(SUBJECT), "3.5")

    with pytest.raises(ValueError):
        quota.used(store, SUBJECT)
    with pytest.raises(ValueError):
        quota.remaining(store, SUBJECT)
    with pytest.raises(ValueError):
        quota.allows(store, SUBJECT)
    with pytest.raises(ValueError):
        quota.check(store, SUBJECT)
    with pytest.raises(ValueError):
        quota.claim(store, SUBJECT)


def test_a_scope_and_a_subject_can_collide_into_one_counter(store):
    flat = Quota(limit=2, window=WINDOW, scope="sends")
    nested = Quota(limit=2, window=WINDOW, scope="sends:day")
    assert flat.key("day:alice") == nested.key("alice")

    assert flat.claim(store, "day:alice") == 1
    assert nested.used(store, "alice") == 1
    assert nested.remaining(store, "alice") == 1


def test_quotas_over_one_counter_share_what_a_refusal_spent(store):
    strict = Quota(limit=1, window=WINDOW, scope="sends:day")
    loose = Quota(limit=3, window=WINDOW, scope="sends:day")

    assert strict.claim(store, SUBJECT) == 1
    with pytest.raises(QuotaExceeded):
        strict.claim(store, SUBJECT)

    assert loose.used(store, SUBJECT) == 2
    assert loose.claim(store, SUBJECT) == 3
    with pytest.raises(QuotaExceeded):
        loose.claim(store, SUBJECT)


def test_a_spent_quota_stops_a_send_the_cooldown_would_allow(store, clock):
    sender = StubSender()
    flow = OtpFlow(
        store,
        sender,
        code_ttl=timedelta(minutes=5),
        cooldown=ResendCooldown(timedelta(seconds=60)),
    )
    daily = Quota(limit=1, window=WINDOW, scope="sends:day")

    daily.claim(store, SUBJECT)
    flow.request(SUBJECT, PHONE, now=NOW)

    clock.advance(60)
    with pytest.raises(QuotaExceeded):
        daily.claim(store, SUBJECT)
    assert len(sender.sent) == 1

    flow.request(SUBJECT, PHONE, now=NOW + timedelta(seconds=60))
    assert len(sender.sent) == 2


def test_the_quota_counter_does_not_collide_with_the_flow_keys(store):
    sender = StubSender()
    flow = OtpFlow(store, sender, code_ttl=timedelta(minutes=5))
    quota = Quota(limit=3, window=WINDOW)

    issued = flow.request(SUBJECT, PHONE, now=NOW)
    assert quota.used(store, SUBJECT) == 0

    assert quota.claim(store, SUBJECT) == 1
    assert store.get(f"sent:{SUBJECT}") is not None
    assert store.get(f"gate:{SUBJECT}") == "1"
    assert flow.verify(SUBJECT, issued.code, now=NOW)
    assert quota.used(store, SUBJECT) == 1
