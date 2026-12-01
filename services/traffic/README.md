# Traffic generator (sv-dev, Ticket 4.2: T088–T091)

Keeps the marketplace in use, so metrics, logs, traces and the AIOps work have something real to
look at. Locust runs headless as one Deployment (`gitops/services/traffic`); everything goes
through the BFF like a browser, from inside the cluster (`app/lab.py`, as the seed job does).

**Who it plays** (`app/locustfile.py`):

- **Visitors** (weight 6): signed out; the home page, half the time a search, then an item page.
- **Buyers** (weight 3): each signs in as one of the 50 synthetic buyers (`synthetic-buyer-NN`)
  and browses; on `BUY_CHANCE` of their tasks they check out an item instead. The payment is
  confirmed the way Stripe.js does it, with the pay page's publishable key and the PaymentIntent's
  client secret, so the generator holds **no Stripe secret**. Outcomes: `DECLINE_SHARE` with
  `pm_card_chargeDeclined`, `ABANDON_SHARE` never paid (Orders' 10-minute expiry cancels them
  through Payments), the rest `pm_card_visa`.
- **Restocker** (exactly one): every `RESTOCK_EVERY_SECONDS` it signs in as the next demo seller
  and lists new items (at most 5 a run) while fewer than `MIN_FOR_SALE` are for sale, so purchases
  never empty the shop. Its titles end in `(abc123)`, never `#NN`, which is the seed job's numbering.

**The daily curve** (`app/shape.py`, T089): tasks a second rise from `BASE_RPS` at the start of
each `CYCLE_MINUTES` cycle to `PEAK_RPS` half-way and back. One person runs a task about every 5
seconds, so people = rate × 5, plus the restocker. A task is one to five requests.

**Settings** come from the overlay's ConfigMap (`BASE_RPS`, `PEAK_RPS`, `CYCLE_MINUTES`,
`BUY_CHANCE`, `DECLINE_SHARE`, `ABANDON_SHARE`, `MIN_FOR_SALE`, `RESTOCK_EVERY_SECONDS`) and two
mounts: Secret `traffic-users` (Terraform: the synthetic buyers and the demo sellers' sign-ins,
`users.json`) and ConfigMap `lab-tls-cert`. Prod runs 0 replicas until prod's services are
promoted.

**Tests**: `pytest` (the HTML it reads, the curve, the outcome split, every action against a fake
BFF and a fake Stripe). Locust 2.47 depends on pytest itself, so pytest is in the image too.

Smoke run on 2026-11-30 from a venv on the lab host, 3 minutes at 1 task a second with
`BUY_CHANCE=0.5`: 33 paid, 4 declined, 2 left unpaid; 20 listings restocked; no failed request.
