"""Settings from the environment, set by the Job in sorted-vintage-gitops services/seed."""

import json
import os
from dataclasses import dataclass
from pathlib import Path

VERIFY_SELLER = "verify-seller"
# Ticket 3.8 (T075, T058): the sv-dev buyer for verify_sprint3.sh and the double-sell test. It only
# buys, so it has no Stripe account and no listings.
VERIFY_BUYER = "verify-buyer"
# Ticket 4.2 (T090, decided 2026-11-30): the traffic generator's 50 synthetic buyers, from Secret
# traffic-users (Terraform). Buyers only: each Stripe test account is onboarded by hand, so the
# generator's selling is done by the demo sellers.
SYNTHETIC_BUYER_PREFIX = "synthetic-buyer-"


@dataclass(frozen=True)
class Seller:
    key: str
    email: str
    stripe_account_id: str
    password: str

    @property
    def display_name(self) -> str:
        # demo-seller-1 -> Demo Seller 1
        return " ".join(part.capitalize() for part in self.key.split("-"))

    @property
    def is_demo(self) -> bool:
        return self.key != VERIFY_SELLER and not self.buys_only

    @property
    def buys_only(self) -> bool:
        return self.key == VERIFY_BUYER or self.key.startswith(SYNTHETIC_BUYER_PREFIX)


@dataclass(frozen=True)
class Settings:
    keycloak_url: str  # in-cluster, for the seed client's own token and the admin API
    realm: str
    client_id: str
    client_secret: str
    payments_url: str
    listings_url: str
    site_url: str  # the BFF as a browser reaches it: https://dev.sortedvtg.lan:8443
    traefik_host: str  # where the browser names lead inside the cluster
    tls_cert_file: str  # the lab's certificate for *.sortedvtg.lan, pinned
    listings_total: int
    sellers: tuple[Seller, ...]


def load_sellers(path: str) -> tuple[Seller, ...]:
    raw = json.loads(Path(path).read_text())
    return tuple(
        Seller(
            key=str(s["key"]),
            email=str(s["email"]),
            stripe_account_id=str(s["stripe_account_id"]),
            password=str(s["password"]),
        )
        for s in raw
    )


def with_verify_seller(sellers: tuple[Seller, ...], verify_dir: str) -> tuple[Seller, ...]:
    """Add the verify seller from Secret verify-seller when seed-sellers does not list it yet.

    Its Stripe account can only be onboarded by hand once the user exists, and seed_sellers in
    Terraform only takes real account ids, so on the first run it is created without a link.
    """
    folder = Path(verify_dir)
    if any(s.key == VERIFY_SELLER for s in sellers) or not (folder / "password").is_file():
        return sellers
    email = (folder / "username").read_text().strip()
    password = (folder / "password").read_text().strip()
    return (*sellers, Seller(VERIFY_SELLER, email, "", password))


def with_verify_buyer(users: tuple[Seller, ...], buyer_dir: str) -> tuple[Seller, ...]:
    """Add the verify buyer from Secret verify-buyer (Terraform), when it is mounted."""
    folder = Path(buyer_dir)
    if any(s.key == VERIFY_BUYER for s in users) or not (folder / "password").is_file():
        return users
    email = (folder / "username").read_text().strip()
    password = (folder / "password").read_text().strip()
    return (*users, Seller(VERIFY_BUYER, email, "", password))


def with_traffic_buyers(users: tuple[Seller, ...], path: str) -> tuple[Seller, ...]:
    """Add the synthetic buyers listed in Secret traffic-users (users.json), when it is mounted."""
    file = Path(path)
    if not file.is_file():
        return users
    have = {u.key for u in users}
    buyers = tuple(
        Seller(
            key=str(b["key"]),
            email=str(b["email"]),
            stripe_account_id="",
            password=str(b["password"]),
        )
        for b in json.loads(file.read_text()).get("buyers", [])
        if str(b["key"]).startswith(SYNTHETIC_BUYER_PREFIX) and str(b["key"]) not in have
    )
    return (*users, *buyers)


def from_env(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    sellers = load_sellers(env.get("SELLERS_FILE", "/etc/seed/sellers/sellers.json"))
    return Settings(
        keycloak_url=env.get("KEYCLOAK_URL", "http://keycloak-http.keycloak.svc.cluster.local"),
        realm=env.get("KEYCLOAK_REALM", "sv-dev"),
        client_id=env.get("KEYCLOAK_CLIENT_ID", "seed"),
        client_secret=env["KEYCLOAK_CLIENT_SECRET"],
        payments_url=env.get("PAYMENTS_URL", "http://payments"),
        listings_url=env.get("LISTINGS_URL", "http://listings"),
        site_url=env.get("SITE_URL", "https://dev.sortedvtg.lan:8443").rstrip("/"),
        traefik_host=env.get("TRAEFIK_HOST", "traefik.traefik.svc.cluster.local"),
        tls_cert_file=env.get("TLS_CERT_FILE", "/etc/seed/tls/tls.crt"),
        listings_total=int(env.get("LISTINGS_TOTAL", "50")),
        sellers=with_traffic_buyers(
            with_verify_buyer(
                with_verify_seller(sellers, env.get("VERIFY_DIR", "/etc/seed/verify")),
                env.get("BUYER_DIR", "/etc/seed/buyer"),
            ),
            env.get("TRAFFIC_USERS_FILE", "/etc/seed/traffic/users.json"),
        ),
    )
