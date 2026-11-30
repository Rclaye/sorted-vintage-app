"""Settings from the environment: the gitops overlay's ConfigMap (rates, shares) and mounts."""

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Person:
    key: str
    password: str


@dataclass(frozen=True)
class Settings:
    site_url: str
    traefik_host: str
    tls_cert_file: str
    base_rps: float
    peak_rps: float
    cycle_minutes: float
    buy_chance: float  # share of a signed-in buyer's tasks that check out
    decline_share: float  # of checkouts: paid with pm_card_chargeDeclined
    abandon_share: float  # of checkouts: never paid, so Orders' expiry cancels them
    min_for_sale: int  # a demo seller lists more when fewer than this are for sale
    restock_every_s: float
    buyers: tuple[Person, ...]
    sellers: tuple[Person, ...]


def _share(env: dict[str, str], name: str, default: str) -> float:
    value = float(env.get(name, default))
    if not 0 <= value <= 1:
        raise ValueError(f"{name} must be between 0 and 1, not {value}")
    return value


def load_people(path: str) -> tuple[tuple[Person, ...], tuple[Person, ...]]:
    """Secret traffic-users (Terraform): {"buyers": [...], "sellers": [...]}, key and password."""
    raw = json.loads(Path(path).read_text())

    def people(kind: str) -> tuple[Person, ...]:
        return tuple(Person(str(p["key"]), str(p["password"])) for p in raw.get(kind, []))

    return people("buyers"), people("sellers")


def from_env(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    buyers, sellers = load_people(env.get("USERS_FILE", "/etc/traffic/users/users.json"))
    base, peak = float(env.get("BASE_RPS", "0.5")), float(env.get("PEAK_RPS", "2"))
    if not 0 <= base <= peak:
        raise ValueError(f"need 0 <= BASE_RPS <= PEAK_RPS, not {base} and {peak}")
    decline, abandon = _share(env, "DECLINE_SHARE", "0.1"), _share(env, "ABANDON_SHARE", "0.1")
    if decline + abandon > 1:
        raise ValueError("DECLINE_SHARE + ABANDON_SHARE must not exceed 1")
    return Settings(
        site_url=env.get("SITE_URL", "https://dev.sortedvtg.lan:8443").rstrip("/"),
        traefik_host=env.get("TRAEFIK_HOST", "traefik.traefik.svc.cluster.local"),
        tls_cert_file=env.get("TLS_CERT_FILE", "/etc/traffic/tls/tls.crt"),
        base_rps=base,
        peak_rps=peak,
        cycle_minutes=float(env.get("CYCLE_MINUTES", "120")),
        buy_chance=_share(env, "BUY_CHANCE", "0.03"),
        decline_share=decline,
        abandon_share=abandon,
        min_for_sale=int(env.get("MIN_FOR_SALE", "20")),
        restock_every_s=float(env.get("RESTOCK_EVERY_SECONDS", "60")),
        buyers=buyers,
        sellers=sellers,
    )
