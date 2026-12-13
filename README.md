# sorted-vintage-app

Service code for **Sorted Vintage**, a peer-to-peer resale marketplace: sign up, list clothes with photos, buy in Stripe test mode, and notify the seller.

**Status (Gate 1, December 2026):** Project 1 of 6 is done: all five services run in dev, and the first AI feature, an incident explainer, is scored in public. Planning, decisions, measured results and the scorecard live in [sorted-vintage-infra](https://github.com/Rclaye/sorted-vintage-infra) and in the [case study](https://rclaye.github.io/sorted-vintage.html).

## Services

| Service | Stack | Purpose |
| --- | --- | --- |
| bff | FastAPI, Jinja, HTMX | Pages and session |
| listings | Spring Boot | Items, photos, search, reservations |
| orders | FastAPI | Checkout orchestration |
| payments | FastAPI | Stripe Connect Express, webhooks, ledger |
| notifications | FastAPI worker | Email from RabbitMQ events |
| traffic | Locust | Synthetic shoppers that browse and buy in dev all day |
| seed | Python job | Demo sellers, listings and synthetic buyers in dev |

## Tools

| Tool | Purpose |
| --- | --- |
| [`tools/explainer`](tools/explainer) | The AI incident explainer: given an order ID, it reads that order's evidence from Loki and Tempo (read-only), removes secrets, and asks a local model for a short explanation that cites its evidence. Standard library only; its tests prove no planted secret reaches a prompt and that it only reads. [Scorecard](https://github.com/Rclaye/sorted-vintage-infra/blob/main/sprints/sprint-4/evidence.md) |

## A new service

Two Copier templates, one pull request to each repo (T092):

```bash
copier copy templates/service-fastapi services/<name>
```

then, from the `sorted-vintage-gitops` checkout beside this one, reusing the same answers:

```bash
copier copy --data-file ../sorted-vintage-app/services/<name>/.copier-answers.yml ../sorted-vintage-app/templates/service-gitops services/<name>
```

Use relative paths as shown: Copier records the template path in `.copier-answers.yml`.

The first makes the FastAPI service; the second its `base/`, its dev and prod overlays and its RED dashboard. CI creates the service's SonarQube Cloud project on its first build, and its first dev deploy sets the image tag and starts one replica.

## Pipeline

GitHub Actions builds each service on arm64 runners, scans it, publishes the image to GitHub Container Registry and commits the new tag to `sorted-vintage-gitops`. It never touches the cluster ([ADR-0002](https://github.com/Rclaye/sorted-vintage-infra/blob/main/docs/adr/0002-git-is-the-only-path-to-the-cluster.md)).
