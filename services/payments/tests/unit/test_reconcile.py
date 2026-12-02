"""Payment reconciliation (app/reconcile.py) without a database: a PaymentIntent left behind by
a checkout Orders gave up on is cancelled once abandoned, and nothing a buyer may still pay is.
The Postgres pass over the table is in tests/contract/test_payments.py."""

import pytest

from app import stripe_api
from app.reconcile import _reconcile_one
from app.stripe_api import Intent, ProviderUnavailableError

PI = "pi_abandoned"


class FakeCharges:
    def __init__(self, status: str, cancel=True):
        self.status = status
        self.cancel = cancel
        self.cancelled: list[str] = []

    def retrieve_intent(self, payment_intent_id: str) -> Intent:
        return Intent(payment_intent_id, self.status)

    def cancel_intent(self, payment_intent_id: str) -> bool:
        if isinstance(self.cancel, Exception):
            raise self.cancel
        self.cancelled.append(payment_intent_id)
        return self.cancel


class FakeStore:
    def __init__(self):
        self.stored: list[tuple] = []

    def __call__(self, engine, key, event_type, source, payload, payment_intent_id) -> bool:
        self.stored.append((key, event_type, source, payload["data"]["object"]["status"]))
        return True


def reconcile(charges: FakeCharges, abandoned: bool) -> tuple[int, FakeStore]:
    store = FakeStore()
    return _reconcile_one(None, charges, PI, store, abandoned), store


@pytest.mark.parametrize(
    "status", ["requires_payment_method", "requires_confirmation", "requires_action"]
)
def test_an_abandoned_payment_intent_is_cancelled_and_stored_as_canceled(status):
    charges = FakeCharges(status)
    stored, store = reconcile(charges, abandoned=True)

    assert charges.cancelled == [PI]
    assert stored == 1
    assert store.stored == [
        (f"recon:{PI}:canceled", "payment_intent.canceled", "reconciliation", "canceled")
    ]


def test_a_young_payment_intent_waiting_for_the_buyer_is_left_alone():
    charges = FakeCharges("requires_payment_method")
    stored, store = reconcile(charges, abandoned=False)
    assert charges.cancelled == [] and stored == 0 and store.stored == []


@pytest.mark.parametrize("status", ["processing", "requires_capture"])
def test_a_payment_under_way_is_never_cancelled(status):
    charges = FakeCharges(status)
    stored, _ = reconcile(charges, abandoned=True)
    assert charges.cancelled == [] and stored == 0


def test_a_success_is_stored_as_a_success_even_when_old():
    charges = FakeCharges("succeeded")
    stored, store = reconcile(charges, abandoned=True)
    assert charges.cancelled == [] and stored == 1
    assert store.stored[0][1] == "payment_intent.succeeded"


@pytest.mark.parametrize("cancel", [False, ProviderUnavailableError("timeout")])
def test_a_cancel_that_did_not_happen_waits_for_the_next_pass(cancel):
    charges = FakeCharges("requires_payment_method", cancel=cancel)
    stored, store = reconcile(charges, abandoned=True)
    assert stored == 0 and store.stored == []


def test_payments_gives_up_on_stripe_before_orders_gives_up_on_payments():
    # Orders waits 20 s for Payments (PAYMENTS_TIMEOUT in Orders' app/clients.py). Every Stripe
    # try plus stripe-python's backoff between them (at most 2 s for one retry) must fit inside.
    worst = (
        stripe_api.STRIPE_TIMEOUT * (stripe_api.STRIPE_RETRIES + 1) + 2 * stripe_api.STRIPE_RETRIES
    )
    assert worst < 20.0
