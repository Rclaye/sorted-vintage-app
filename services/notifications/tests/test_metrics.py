from tests.test_auth import bearer


def metrics_text(client) -> str:
    return client.get("/metrics").text


def test_metrics_exposes_duration_histogram_by_route_and_status(client, make_token):
    client.get("/ping", headers=bearer(make_token()))
    text = metrics_text(client)
    assert "# TYPE http_server_request_duration_seconds histogram" in text
    assert 'route="/ping"' in text
    assert 'status="200"' in text


def test_rejected_requests_are_counted_with_their_route(client):
    client.get("/ping")  # no token
    assert 'route="/ping",status="401"' in metrics_text(client).replace('method="GET",', "")


def test_unknown_paths_do_not_create_new_label_values(client, make_token):
    client.get("/random/123", headers=bearer(make_token()))
    text = metrics_text(client)
    assert "/random/123" not in text
    assert 'route="unmatched"' in text


def test_server_errors_are_counted(client, make_token):
    client.get("/boom", headers=bearer(make_token()))
    assert 'status="500"' in metrics_text(client)


def test_email_sends_are_counted_on_metrics(client):
    client.app.state.consumer.on_send("item_sold_seller", "sent")
    body = client.get("/metrics").text
    assert 'notifications_emails_total{result="sent",template="item_sold_seller"} 1.0' in body


def test_a_rejected_request_to_an_included_router_keeps_its_route(client):
    """FastAPI 0.16x lists an included router as one entry with no path; looking up the route of
    a request the JWT middleware refused used to raise there (seen with 401 token_expired)."""
    from fastapi import APIRouter

    router = APIRouter()

    @router.get("/included/{item}")
    def included(item: str) -> dict:
        return {"item": item}

    client.app.include_router(router)
    assert client.get("/included/7").status_code == 401  # no token
    assert 'route="/included/{item}",status="401"' in metrics_text(client).replace(
        'method="GET",', ""
    )
