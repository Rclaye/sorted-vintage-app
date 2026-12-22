import dataclasses

import pytest

from app.config import Settings
from app.main import create_app
from tests.conftest import TOKEN


@pytest.fixture
def environment(monkeypatch, tmp_path):
    values = {
        "CORRELATOR_TOKEN": TOKEN,
        "DB_PATH": str(tmp_path / "state.db"),
        "GRAFANA_URL": "http://grafana.monitoring",
        "GRAFANA_USER": "robot",
        "GRAFANA_PASSWORD": "not-real",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


@pytest.mark.parametrize("token", [None, "", " \n"])
def test_without_a_token_it_refuses_to_start(environment, token):
    if token is None:
        environment.delenv("CORRELATOR_TOKEN")
    else:
        environment.setenv("CORRELATOR_TOKEN", token)
    with pytest.raises(RuntimeError, match="CORRELATOR_TOKEN"):
        create_app()


def test_missing_db_path_refuses_to_start(settings):
    with pytest.raises(RuntimeError, match="DB_PATH"):
        create_app(dataclasses.replace(settings, db_path=""), checks={})


def test_settings_come_from_the_environment(environment):
    environment.setenv("CORRELATOR_TOKEN", f"{TOKEN}\n")  # as a Secret made from a file has it
    s = Settings.from_env()
    assert (s.token, s.grafana_url) == (TOKEN, "http://grafana.monitoring")
    assert (s.grafana_user, s.grafana_password) == ("robot", "not-real")


def test_leftover_jwt_settings_are_ignored(environment):
    before = Settings.from_env()
    for name in ("JWT_AUDIENCE", "JWT_AZP", "JWT_ISSUER", "JWKS_URL"):
        environment.setenv(name, "http://keycloak.test/leftover")
    environment.setenv("PUBLIC_PATHS", "/correlations")
    assert Settings.from_env() == before
    create_app()


def test_no_secret_is_in_the_repr_of_the_settings(environment):
    text = repr(Settings.from_env())
    assert TOKEN not in text and "not-real" not in text
    assert "http://grafana.monitoring" in text


@pytest.mark.parametrize("name", ["LOKI_URL", "PROMETHEUS_URL", "GRAFANA_URL"])
def test_a_login_in_a_url_refuses_to_start_and_is_not_quoted(environment, name):
    environment.setenv(name, "http://robot:" + "not-real" + "@grafana.monitoring")
    with pytest.raises(RuntimeError, match=name) as error:
        create_app()
    assert "not-real" not in str(error.value)
