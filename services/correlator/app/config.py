"""Settings, read once from environment variables."""

import os
import re
from dataclasses import dataclass

# A Kubernetes name. It goes into a LogQL query, so nothing else is let in.
NAMESPACE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")


def _csv(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    service_name: str = "correlator"
    env: str = "local"
    log_level: str = "INFO"
    # Keycloak: tokens must be signed by a key in jwks_url. Then either aud must contain
    # jwt_audience, or (jwt_audience empty) azp must equal jwt_azp.
    jwt_audience: str = "correlator"
    jwt_azp: str = ""
    jwt_issuer: str = ""
    jwks_url: str = ""
    # Dependencies that /healthz probes with a TCP connect. Empty means not used.
    database_url: str = ""
    amqp_url: str = ""
    # The SQLite state file (app/db.py), on the service's volume.
    db_path: str = ""
    # The log miner (app/miner.py) reads these. With no loki_url it does not run.
    loki_url: str = ""
    prometheus_url: str = ""
    miner_namespaces: tuple[str, ...] = ("sv-dev",)
    miner_interval_s: int = 300
    # OTLP/HTTP collector, e.g. http://otel-collector.monitoring:4318. Empty disables export.
    otlp_endpoint: str = ""
    public_paths: tuple[str, ...] = ("/healthz", "/metrics")

    def validate(self) -> None:
        """Fail closed: an empty issuer, audience or azp would silently switch a check off."""
        if not self.jwt_issuer:
            raise RuntimeError("JWT_ISSUER is not set: tokens cannot be verified without it.")
        if not (self.jwt_audience or self.jwt_azp):
            raise RuntimeError("Set JWT_AUDIENCE or JWT_AZP: a service must check one of them.")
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
            jwt_audience=env.get("JWT_AUDIENCE", defaults.jwt_audience),
            jwt_azp=env.get("JWT_AZP", defaults.jwt_azp),
            jwt_issuer=env.get("JWT_ISSUER", ""),
            jwks_url=env.get("JWKS_URL", ""),
            database_url=env.get("DATABASE_URL", ""),
            amqp_url=env.get("AMQP_URL", ""),
            db_path=env.get("DB_PATH", ""),
            loki_url=env.get("LOKI_URL", ""),
            prometheus_url=env.get("PROMETHEUS_URL", ""),
            miner_namespaces=_csv(env.get("MINER_NAMESPACES", "")) or defaults.miner_namespaces,
            miner_interval_s=int(env.get("MINER_INTERVAL_S") or defaults.miner_interval_s),
            otlp_endpoint=env.get("OTEL_EXPORTER_OTLP_ENDPOINT", ""),
            public_paths=_csv(env.get("PUBLIC_PATHS", "")) or defaults.public_paths,
        )
