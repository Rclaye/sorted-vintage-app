# sv-correlator

Links SLO alerts to the deploys and config changes that likely caused them

Generated from `templates/service-fastapi` (see `.copier-answers.yml`). Pull in template
changes with `copier update`. Its manifests and RED dashboard live in
`sorted-vintage-gitops/services/correlator`, generated from `templates/service-gitops`.

## Contract every route follows

- `GET /healthz`: 200 `{"status":"ok"}`, or 503 when a dependency is unreachable. No token.
- `GET /metrics`: Prometheus text, `http_server_request_duration_seconds{method,route,status}`. No token.
- Everything else needs `Authorization: Bearer <Keycloak JWT>` with audience `correlator`; otherwise 401.
- Errors: `{"error": "<machine_code>", "message": "<human text>"}`. Raise `app.errors.ApiError`.
- Logs: JSON lines with `timestamp`, `level`, `service`, `env`, `trace_id`, `span_id`, `message`.

## Configuration (environment)

| Variable | Meaning |
| --- | --- |
| `ENV` | `dev`, `prod` or `local`; appears in every log line |
| `JWKS_URL`, `JWT_ISSUER` | Keycloak realm keys and issuer |
| `JWT_AUDIENCE` or `JWT_AZP` | Required audience, or required authorized party (`token_check`) |
| `DATABASE_URL`, `AMQP_URL` | Dependencies `/healthz` probes (TCP connect); empty means not used |
| `DB_PATH` | The SQLite state file on the service's volume; required |
| `LOKI_URL` | Loki base URL, such as `http://loki.monitoring:3100`; empty means the log miner does not run |
| `PROMETHEUS_URL` | Prometheus base URL, to find the noisy minutes after the lab starts; empty means they are not left out |
| `MINER_NAMESPACES` | Comma-separated namespaces whose logs are mined (default `sv-dev`) |
| `MINER_INTERVAL_S` | Seconds between two miner cycles (default `300`) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP/HTTP collector base URL; empty disables export |
| `PUBLIC_PATHS` | Comma-separated paths that skip the JWT check (default `/healthz,/metrics`) |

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

## Develop

```bash
uv venv --python 3.12 && uv pip install -r requirements-dev.txt
.venv/bin/pytest --cov --cov-report=xml
```

Update pins with `uv pip compile --universal --python-version 3.12 requirements.in -o requirements.txt`
(and the same for `requirements-dev.in`).
