import json
import math

import pytest

from app import pages, shape
from app.actions import Outcome, pick_outcome
from app.settings import from_env

ID1 = "11111111-1111-1111-1111-111111111111"
ID2 = "22222222-2222-2222-2222-222222222222"


def test_item_ids_in_order_without_repeats():
    html = f'<a href="/items/{ID2}">x</a><a href="/items/{ID1}"></a><a href="/items/{ID2}">'
    assert pages.item_ids(html) == [ID2, ID1]
    assert pages.item_ids('<a href="/items/not-an-id">') == []


def test_pay_page_carries_what_stripe_js_needs():
    html = (
        '<div data-publishable-key="pk_test_abc" data-client-secret="pi_123_secret_x&amp;y"'
        f' data-order-url="/orders/{ID1}">'
    )
    page = pages.pay_page(html)
    assert page.publishable_key == "pk_test_abc"
    assert page.client_secret == "pi_123_secret_x&y"
    assert page.payment_intent == "pi_123"
    assert page.order_id == ID1
    assert pages.pay_page("<p>sold</p>") is None


def test_csrf_and_login_action():
    assert pages.csrf('<input name="csrf_token" value="t0k">') == "t0k"
    assert pages.csrf("<form>") == ""
    form = '<form action="https://auth/x/login-actions/authenticate?a=1&amp;b=2">'
    assert pages.login_action(form) == "https://auth/x/login-actions/authenticate?a=1&b=2"


def test_for_sale_counts_only_that_section():
    html = (
        f'<h2>Your drafts</h2><a href="/items/{ID1}">'
        f'<h2>For sale</h2><a href="/items/{ID1}"><a href="/items/{ID2}">'
        f'<h2>Sold</h2><a href="/items/{"3" * 8}-3333-3333-3333-{"3" * 12}">'
    )
    assert pages.for_sale_count(html) == 2
    assert pages.for_sale_count("<h2>For sale</h2><p>Nothing published yet.</p>") == 0
    assert pages.for_sale_count("<p>no section</p>") == 0


def test_curve_is_quiet_at_the_start_and_busiest_half_way():
    cycle = 7200
    assert shape.rate(0, 0.5, 2, cycle) == pytest.approx(0.5)
    assert shape.rate(cycle / 2, 0.5, 2, cycle) == pytest.approx(2)
    assert shape.rate(cycle, 0.5, 2, cycle) == pytest.approx(0.5)  # repeats
    quarter = shape.rate(cycle / 4, 0.5, 2, cycle)
    assert quarter == pytest.approx(1.25)


def test_people_cover_the_rate_and_keep_the_fixed_seat():
    assert shape.people(0, fixed=1) == 2
    assert shape.people(2, fixed=1) == 1 + math.ceil(2 * shape.SECONDS_PER_TASK)


@pytest.mark.parametrize(
    ("roll", "expected"),
    [
        (0.0, Outcome.DECLINED),
        (0.09, Outcome.DECLINED),
        (0.1, Outcome.ABANDONED),
        (0.19, Outcome.ABANDONED),
        (0.2, Outcome.PAID),
        (0.99, Outcome.PAID),
    ],
)
def test_outcomes_split_by_share(roll, expected):
    assert pick_outcome(roll, 0.1, 0.1) is expected


BUYER, SELLER = "synthetic-buyer-01", "demo-seller-1"


def _users(tmp_path):
    f = tmp_path / "users.json"
    f.write_text(
        json.dumps(
            {
                "buyers": [{"key": BUYER, "email": "e", "password": "b1"}],
                "sellers": [{"key": SELLER, "password": "s1"}],
            }
        )
    )
    return str(f)


def test_settings_defaults_and_people(tmp_path):
    s = from_env({"USERS_FILE": _users(tmp_path)})
    assert (s.base_rps, s.peak_rps, s.cycle_minutes) == (0.5, 2.0, 120.0)
    assert (s.buy_chance, s.decline_share, s.abandon_share) == (0.03, 0.1, 0.1)
    assert [(p.key, p.password) for p in s.buyers] == [("synthetic-buyer-01", "b1")]
    assert [p.key for p in s.sellers] == ["demo-seller-1"]


@pytest.mark.parametrize(
    "env",
    [
        {"BASE_RPS": "3", "PEAK_RPS": "2"},
        {"BUY_CHANCE": "1.5"},
        {"DECLINE_SHARE": "0.6", "ABANDON_SHARE": "0.6"},
    ],
)
def test_settings_refuse_nonsense(tmp_path, env):
    with pytest.raises(ValueError):
        from_env({"USERS_FILE": _users(tmp_path), **env})
