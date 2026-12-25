# sv-correlator

Links SLO alerts to the deploys and config changes that likely caused them

Generated from `templates/service-fastapi` (see `.copier-answers.yml`). Pull in template
changes with `copier update`. Its manifests and RED dashboard live in
`sorted-vintage-gitops/services/correlator`, generated from `templates/service-gitops`.

## Contract every route follows

- `GET /healthz`: 200 `{"status":"ok"}`, or 503 when a dependency is unreachable. No token.
- `GET /metrics`: Prometheus text, `http_server_request_duration_seconds{method,route,status}`. No token.
- Everything else needs `Authorization: Bearer <CORRELATOR_TOKEN>`; otherwise 401, with the same answer for
  a missing and a wrong token. Alertmanager cannot get a Keycloak token, so this service has one of its own.
- Errors: `{"error": "<machine_code>", "message": "<human text>"}`. Raise `app.errors.ApiError`.
- Logs: JSON lines with `timestamp`, `level`, `service`, `env`, `trace_id`, `span_id`, `message`.

## Configuration (environment)

| Variable | Meaning |
| --- | --- |
| `ENV` | `dev`, `prod` or `local`; appears in every log line |
| `CORRELATOR_TOKEN` | The bearer token of every protected route; required, the service does not start without it |
| `DATABASE_URL`, `AMQP_URL` | Dependencies `/healthz` probes (TCP connect); empty means not used |
| `DB_PATH` | The SQLite state file on the service's volume; required |
| `LOKI_URL` | Loki base URL, such as `http://loki.monitoring:3100`; empty means the log miner does not run, and every verdict is `degraded` |
| `PROMETHEUS_URL` | Prometheus base URL, to find the noisy minutes after the lab starts; empty means they are not left out, and every verdict on a journey is `degraded` |
| `GRAFANA_URL` | Grafana base URL without a path, such as `http://grafana.monitoring`; empty means no annotations |
| `GRAFANA_USER`, `GRAFANA_PASSWORD` | A Grafana login that may write annotations |
| `MINER_NAMESPACES` | Comma-separated namespaces whose logs are mined (default `sv-dev`) |
| `MINER_INTERVAL_S` | Seconds between two miner cycles (default `300`) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP/HTTP collector base URL; empty disables export |

A URL that holds a login is refused. `JWT_*`, `JWKS_URL` and `PUBLIC_PATHS` are no longer read.

## Log miner

Every `MINER_INTERVAL_S` it stores new deploy events, then turns the log lines since the last cycle
into templates, one for each shape of line, after removing secrets and personal data. It reads up
to 90 seconds ago. `GET /templates/new` (`env`, `service`, `status`, `limit`) lists the ones that stand out:

- `new`: never seen before for that service. Everything is `known` in a service's first hour.
- `spiking`: an `error` or `warning` at 5 times its hourly rate on the earlier release, or more,
  with at least 10 lines in at least 10 minutes. It stays `spiking` for that release.

Lines from the first 3 minutes after the lab was off count in a template's `total_count`, but not in
a release's `line_count` or `rate_per_hour`. Time when the lab was off does not count either.

| Metric | Labels |
| --- | --- |
| `log_templates_new_total`, `log_templates_spiking_total` | `service`, `env`, `level` |
| `log_templates_mined_lines_total` | `service`, `env` |
| `correlator_miner_last_success_timestamp_seconds` | none |

### Replay a saved log file

```bash
.venv/bin/python -m app.cli mine-once --input logs.jsonl --changes changes.jsonl
```

This runs the same miner offline and prints every template as JSON; the same files always give the
same output. `logs.jsonl` holds `{"ts_ns": 1797940800000000000, "labels": {"namespace": "sv-dev",
"service": "bff"}, "raw": "..."}` on each line. `changes.jsonl` holds deploy events, either in that
same form or as `env`, `app`, `service`, `version`, `revision` and `deployed_at`. `--db PATH` keeps
the state file, and `--learn-minutes N` changes the first hour in which nothing is `new`.

## Change correlation

`POST /webhooks/alertmanager` takes an Alertmanager notice. For each new incident the service reads the
latest deploys and log lines, finds when the symptom began, and ranks the changes before that. It answers
within 25 seconds. The same evidence always gives the same verdict:

| Verdict | Meaning |
| --- | --- |
| `correlated` | The first candidate scores at least the threshold: it is the suspect |
| `no_correlated_change` | No change before the symptom scores enough |
| `degraded` | Evidence could not be read, so nothing is suspected. The next notice judges it again |

- Alerts of one environment and journey that start within 60 minutes of each other are one incident, with
  one verdict. A `resolved` notice sets its `status` and `ends_at`.
- An alert without a known `slo` label is about the `platform`: its onset is its start, and there is no
  service map to score with.
- A malformed notice is a 400. Trouble with the evidence is a stored `degraded` verdict and a 200.

`GET /correlations` (`env`, `verdict`, `limit`) lists the verdicts, newest first, and
`GET /correlations/{verdict_id}` adds the candidates with their scores and reasons.

Each verdict is stored, and then written out three times. A failure of these never changes the verdict:

- one JSON log line with `"event": "correlation_verdict"`;
- one Grafana annotation at the onset, with the tag `correlation`. The client can do nothing else in Grafana;
- metrics. Names that are not known count as `other`:

| Metric | Labels |
| --- | --- |
| `change_correlations_total` | `env`, `alertname`, `verdict` |
| `change_correlation_duration_seconds` | `env` |
| `change_correlation_annotation_failures_total` | none |

### Judge a saved incident again

```bash
.venv/bin/python -m app.cli correlate --input bundle.json
```

This judges an evidence bundle (`app/evidence-bundle.schema.json`) with the same code as the webhook, and
prints the verdict as JSON. It uses no network and no clock, and the same bundle always gives the same
bytes: `verdict_id` is made from the incident, `created_at` is when the bundle was captured, and
`latency_ms` is 0. A bundle without an alert gives `"verdict": "no_alert"`. `--git-repo PATH` adds the
commits behind each candidate that this local clone has. It changes no score.

### Save an incident

```bash
python -m app.cli capture --label label.json --env sv-dev --alert-name CheckoutAvailabilityFastBurn \
  --starts-at 2026-12-22T18:04:30Z --output bundle.json
```

Run it where the state file and Prometheus can be reached, such as in the service's container.
`--starts-at` is the alert's `startsAt`. Leave it and `--alert-name` out if no alert fired. The state file (`--db`,
default `DB_PATH`) is opened read-only, and `--prometheus-url` defaults to `PROMETHEUS_URL`. It writes
nothing if the output exists, if some evidence cannot be read, if the log miner has not read up to the
alert yet (this takes one cycle), or if a text still looks like a secret.

### Score the Failure Lab runs

```bash
python -m app.cli score --scenarios path/to/held_out --expected-hash HASH --markdown
```

This prints the scorecard of the saved runs in one or more folders, as JSON without `--markdown`. It uses
no network and no clock. For each scenario a folder has:

| File | What |
| --- | --- |
| `NAME.label.json` | The label, written before the run (optional) |
| `NAME.json` | The bundle that `capture` saved, with the label in it |
| `NAME.verdict.json` | What the live service said: `GET /correlations/{verdict_id}` (optional) |

- The live answer is scored if there is one, so a live failure is a miss even if the replay is right.
  Where the replay says something else, the scorecard lists it.
- Without it the replay is scored, and the scorecard says so. Only live verdicts have a latency.
- `--expected-hash` is the `ranker_config_hash` of the freeze. Held-out runs need it, and code with
  another hash is refused.
- A scenario without a bundle, or a file that cannot be read, is refused and never left out.

## Develop

```bash
uv venv --python 3.12 && uv pip install -r requirements-dev.txt
.venv/bin/pytest --cov --cov-report=xml
```

Update pins with `uv pip compile --universal --python-version 3.12 requirements.in -o requirements.txt`
(and the same for `requirements-dev.in`).
