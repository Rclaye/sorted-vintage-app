"""The traffic generator (Ticket 4.2): run headless by the Deployment in gitops services/traffic.

Three kinds of people, all through the BFF like browsers (app.lab):
- Visitor (most): signed out; the home page, searches, item pages.
- Buyer: signed in as one of the 50 synthetic buyers; browses, and now and then checks out
  (BUY_CHANCE): paid with pm_card_visa, declined, or left unpaid for Orders' expiry.
- Restocker (exactly one): signed in as a demo seller in turn; lists new items when fewer than
  MIN_FOR_SALE are for sale, so purchases never empty the shop.

DailyCurve sets how many people run (app.shape). Locust's own stats print only at the end.
"""

import contextlib
import itertools
import logging
import random

import httpx
from locust import LoadTestShape, User, between, constant, task

from app import actions, shape
from app.lab import Browser, LabTransport, Sample, SignedOutError, TrafficError, pinned_context
from app.settings import from_env

SETTINGS = from_env()
# httpx logs every request at INFO; Locust counts them already, and Loki needs no line each.
logging.getLogger("httpx").setLevel(logging.WARNING)
_sellers = itertools.cycle(SETTINGS.sellers or ())


class LabUser(User):
    abstract = True
    wait_time = between(shape.SECONDS_PER_TASK * 0.5, shape.SECONDS_PER_TASK * 1.5)

    def on_start(self) -> None:
        self.rnd = random.Random()  # noqa: S311 - traffic choices, not secrets
        transport = LabTransport(
            SETTINGS.traefik_host, verify=pinned_context(SETTINGS.tls_cert_file)
        )
        self.browser = Browser(
            SETTINGS.site_url, httpx.Client(transport=transport, timeout=30), self._report
        )

    def on_stop(self) -> None:
        self.browser.client.close()

    def _report(self, s: Sample) -> None:
        self.environment.events.request.fire(
            request_type=s.method,
            name=s.name,
            response_time=s.ms,
            response_length=s.length,
            exception=s.error,
            context={},
        )

    def _run(self, step) -> None:
        with contextlib.suppress(TrafficError):  # already recorded as a failed request
            step()


class Visitor(LabUser):
    weight = 6

    @task
    def look_around(self) -> None:
        self._run(lambda: actions.browse(self.browser, self.rnd))


class Buyer(LabUser):
    weight = 3

    def on_start(self) -> None:
        super().on_start()
        self.stripe = httpx.Client(timeout=60)
        self.person = self.rnd.choice(SETTINGS.buyers)
        self._run(self._sign_in)

    def _sign_in(self) -> None:
        self.browser.client.cookies.clear()
        self.browser.csrf = ""
        self.browser.sign_in(self.person.key, self.person.password)

    def on_stop(self) -> None:
        self.stripe.close()
        super().on_stop()

    def _stripe(self, call, ok) -> None:
        self.browser.report_call("POST", "stripe: confirm", call, ok)

    @task
    def shop(self) -> None:
        if not self.browser.csrf:
            self._run(self._sign_in)  # the last sign-in failed (it is in the stats): try again
            return
        if self.rnd.random() >= SETTINGS.buy_chance:
            self._run(lambda: actions.browse(self.browser, self.rnd))
            return
        outcome = actions.pick_outcome(
            self.rnd.random(), SETTINGS.decline_share, SETTINGS.abandon_share
        )
        self._run(lambda: self._buy(outcome))

    def _buy(self, outcome: actions.Outcome) -> None:
        try:
            actions.buy(self.browser, self.stripe, self.rnd, outcome, self._stripe)
        except SignedOutError:
            # The session ran out (reported as a failure): sign in again so the next buy works.
            self._sign_in()


class Restocker(LabUser):
    fixed_count = 1
    wait_time = constant(SETTINGS.restock_every_s)

    @task
    def restock(self) -> None:
        if not SETTINGS.sellers:
            return
        person = next(_sellers)
        self.browser.client.cookies.clear()

        def run() -> None:
            self.browser.sign_in(person.key, person.password)
            actions.restock(self.browser, SETTINGS.min_for_sale, self.rnd)

        self._run(run)


class DailyCurve(LoadTestShape):
    """People follow the daily curve, for ever; Restocker's one seat comes on top."""

    use_common_options = False

    def tick(self):
        cycle_s = SETTINGS.cycle_minutes * 60
        rate = shape.rate(self.get_run_time(), SETTINGS.base_rps, SETTINGS.peak_rps, cycle_s)
        people = shape.people(rate, fixed=1)
        return people, max(1, people)
