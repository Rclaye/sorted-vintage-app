"""T045, T069: reconciliation at startup and every 5 minutes (research R5).

T069, payments: a PaymentIntent whose order is still open after 2 minutes is read from Stripe,
and its outcome is stored in the inbox as `recon:<payment_intent_id>:<status>`, so it goes
through the same worker as a webhook event and a payment that finished while the forwarder was
off still settles.

A PaymentIntent still waiting for the buyer 30 minutes after it was made is abandoned: Orders'
hold is 10 minutes, and its expiry has cancelled every PaymentIntent it knew about. What is left
was made for a checkout Orders gave up on before it heard the answer (a slow Stripe, sv-dev
2026-12-02), so nobody holds its client secret. It is cancelled in Stripe and stored as
`canceled`, so the worker settles it like any other.

T045, onboarding:

Events are only forwarded while stripe listen runs, so a seller who finishes onboarding while
the lab is off would otherwise stay pending. The loop asks Stripe about every account that is
not ready and applies the answer through the same code as the Connect webhook.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, select

from app import accounts
from app.db import payment_intent
from app.stripe_api import StripeCharges, StripeConnect
from app.telemetry import order_scope

log = logging.getLogger(__name__)


def refresh_account(engine: Engine, connect: StripeConnect, stripe_account_id: str) -> bool:
    """Reads an account's capabilities from Stripe and records them; True when now ready."""
    caps = connect.capabilities(stripe_account_id)
    if not accounts.apply_capabilities(engine, stripe_account_id, caps):
        log.info(
            "event for an account Payments does not know",
            extra={"stripe_account": stripe_account_id},
        )
        return True  # nothing of ours to wait for
    return accounts.payout_status(caps.card_payments, caps.stripe_transfers) == "ready"


def reconcile_accounts(engine: Engine, connect: StripeConnect) -> int:
    """One pass over the accounts that are not ready; returns how many were refreshed."""
    refreshed = 0
    for account_id in accounts.not_ready(engine):
        try:
            refresh_account(engine, connect, account_id)
            refreshed += 1
        except Exception:
            log.warning(
                "could not refresh a connected account",
                extra={"stripe_account": account_id},
                exc_info=True,
            )
    if refreshed:
        log.info("onboarding reconciliation refreshed accounts", extra={"count": refreshed})
    return refreshed


# What a PaymentIntent's status means as an event; other statuses are still in progress.
_EVENT_FOR = {"succeeded": "payment_intent.succeeded", "canceled": "payment_intent.canceled"}
# Older than this and still open: stop asking (Stripe would not let it be cancelled).
_GIVE_UP_AFTER = timedelta(days=7)
# Older than this and still waiting for the buyer: cancel it (three times Orders' hold).
ABANDON_AFTER = timedelta(minutes=30)
# Statuses Stripe lets a PaymentIntent be cancelled in that mean nobody has paid yet.
_WAITING_FOR_BUYER = {"requires_payment_method", "requires_confirmation", "requires_action"}


def reconcile_payments(engine: Engine, charges: StripeCharges, pending_after_seconds: float) -> int:
    """One pass over the open PaymentIntents; returns how many outcomes were stored."""
    from app.webhooks import store  # webhooks imports this module

    now = datetime.now(UTC)
    with engine.connect() as conn:
        open_intents = list(
            conn.execute(
                select(
                    payment_intent.c.payment_intent_id,
                    payment_intent.c.order_id,
                    payment_intent.c.created_at,
                ).where(
                    payment_intent.c.settled_at.is_(None),
                    payment_intent.c.created_at < now - timedelta(seconds=pending_after_seconds),
                    payment_intent.c.created_at > now - _GIVE_UP_AFTER,
                )
            )
        )
    stored = 0
    for payment_intent_id, order_id, created_at in open_intents:
        abandoned = created_at < now - ABANDON_AFTER
        # Each PaymentIntent's Stripe read and log lines carry its order (T083).
        with order_scope(order_id):
            stored += _reconcile_one(engine, charges, payment_intent_id, store, abandoned)
    if stored:
        log.info("payment reconciliation stored outcomes", extra={"count": stored})
    return stored


def _reconcile_one(
    engine: Engine,
    charges: StripeCharges,
    payment_intent_id: str,
    store,
    abandoned: bool = False,
) -> int:
    """Stores a PaymentIntent's outcome once it has one, cancelling it first when it is
    abandoned and still waiting for the buyer; 1 if newly stored."""
    try:
        intent = charges.retrieve_intent(payment_intent_id)
    except Exception:
        log.warning(
            "could not read a PaymentIntent",
            extra={"payment_intent": payment_intent_id},
            exc_info=True,
        )
        return 0
    status, event_type = intent.status, _EVENT_FOR.get(intent.status)
    if event_type is None and intent.status == "requires_payment_method" and intent.failure_code:
        status, event_type = "payment_failed", "payment_intent.payment_failed"
    if event_type is None and abandoned and intent.status in _WAITING_FOR_BUYER:
        if not _cancel_abandoned(charges, payment_intent_id, intent.status):
            return 0
        status, event_type = "canceled", _EVENT_FOR["canceled"]
    if event_type is None:
        return 0
    key = f"recon:{payment_intent_id}:{status}"
    payload = {
        "id": key,
        "type": event_type,
        "data": {
            "object": {
                "id": payment_intent_id,
                "status": "canceled" if status == "canceled" else intent.status,
                "last_payment_error": {"code": intent.failure_code},
            }
        },
    }
    return 1 if store(engine, key, event_type, "reconciliation", payload, payment_intent_id) else 0


def _cancel_abandoned(charges: StripeCharges, payment_intent_id: str, was: str) -> bool:
    """True when Stripe now has it cancelled. False leaves it for the next pass: Stripe could
    not be reached, or it changed under us (paid meanwhile), and the next read says which."""
    context = {"payment_intent": payment_intent_id, "status": was}
    try:
        canceled = charges.cancel_intent(payment_intent_id)
    except Exception:
        log.warning("could not cancel an abandoned PaymentIntent", extra=context, exc_info=True)
        return False
    if canceled:
        log.info("abandoned PaymentIntent cancelled", extra=context)
    return canceled


async def run_forever(
    engine: Engine,
    connect: StripeConnect,
    interval_seconds: int,
    charges: StripeCharges | None = None,
    pending_after_seconds: float = 120.0,
) -> None:
    """Startup pass, then one every interval, until the app stops."""
    while True:
        try:
            await asyncio.to_thread(reconcile_accounts, engine, connect)
        except Exception:
            log.exception("onboarding reconciliation failed; trying again next interval")
        if charges is not None:
            try:
                await asyncio.to_thread(reconcile_payments, engine, charges, pending_after_seconds)
            except Exception:
                log.exception("payment reconciliation failed; trying again next interval")
        await asyncio.sleep(interval_seconds)
