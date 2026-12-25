"""Settings, read once from environment variables."""

import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

# A Kubernetes name. It goes into a LogQL query, so nothing else is let in.
NAMESPACE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")


def _csv(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    service_name: str = "correlator"
    env: str = "local"
    log_level: str = "INFO"
    # What every caller must send (app/auth.py). Not in repr(), like the Grafana password.
    token: str = field(default="", repr=False)
    # Dependencies that /healthz probes with a TCP connect. Empty means not used.
    database_url: str = ""
    amqp_url: str = ""
    # The SQLite state file (app/db.py), on the service's volume.
    db_path: str = ""
    # The log miner (app/miner.py) reads these. With no loki_url it does not run.
    loki_url: str = ""
    prometheus_url: str = ""
    # Where verdicts are written as annotations. Empty means nowhere.
    grafana_url: str = ""
    grafana_user: str = ""
    grafana_password: str = field(default="", repr=False)
    miner_namespaces: tuple[str, ...] = ("sv-dev",)
    miner_interval_s: int = 300
    # OTLP/HTTP collector, e.g. http://otel-collector.monitoring:4318. Empty disables export.
    otlp_endpoint: str = ""

    def validate(self) -> None:
        """Fail closed: without a token, anybody could call the service."""
        if not self.token:
            raise RuntimeError("CORRELATOR_TOKEN is not set: the service would be open to anyone.")
        urls = {
            "LOKI_URL": self.loki_url,
            "PROMETHEUS_URL": self.prometheus_url,
            "GRAFANA_URL": self.grafana_url,
        }
        for name, url in urls.items():
            if "@" in urlsplit(url).netloc:  # the HTTP client logs every URL it calls
                raise RuntimeError(f"{name} holds a login. Leave it out of the URL.")
        if not self.db_path:
            raise RuntimeError("DB_PATH is not set: the correlator needs its state file.")
        if self.miner_interval_s < 1:
            raise RuntimeError("MINER_INTERVAL_S must be at least 1 second.")
        if not all(NAMESPACE.fullmatch(name) for name in self.miner_namespaces):
            raise RuntimeError("MINER_NAMESPACES holds something that is not a namespace name.")

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        defaults = cls()
        return cls(
            service_name=env.get("SERVICE_NAME", defaults.service_name),
            env=env.get("ENV", defaults.env),
            log_level=env.get("LOG_LEVEL", defaults.log_level).upper(),
            # A Secret made from a file often ends in a line break.
            token=env.get("CORRELATOR_TOKEN", "").strip(),
            database_url=env.get("DATABASE_URL", ""),
            amqp_url=env.get("AMQP_URL", ""),
            db_path=env.get("DB_PATH", ""),
            loki_url=env.get("LOKI_URL", ""),
            prometheus_url=env.get("PROMETHEUS_URL", ""),
            grafana_url=env.get("GRAFANA_URL", ""),
            grafana_user=env.get("GRAFANA_USER", "").strip(),
            grafana_password=env.get("GRAFANA_PASSWORD", "").strip(),
            miner_namespaces=_csv(env.get("MINER_NAMESPACES", "")) or defaults.miner_namespaces,
            miner_interval_s=int(env.get("MINER_INTERVAL_S") or defaults.miner_interval_s),
            otlp_endpoint=env.get("OTEL_EXPORTER_OTLP_ENDPOINT", ""),
        )
