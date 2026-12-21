from __future__ import annotations

# Standard library imports
import logging
import secrets
import time
from typing import TYPE_CHECKING

# Third party imports
import pytest

# Local application imports
from opengeodeweb_back.app import MICROSERVICES_TOKEN_ENV, configure_microservices_token
from tests.event_helpers import chunk, read_next_chunk

if TYPE_CHECKING:
    from collections.abc import Generator

    from flask.testing import FlaskClient

TOKEN = secrets.token_urlsafe(32)
PING_ROUTE = "/opengeodeweb_back/ping"
EVENT_STREAM = {"Accept": "text/event-stream"}
LISTENER_CONNECT_SECONDS = 0.5


@pytest.fixture
def restored_token(client: FlaskClient) -> Generator[None]:
    config = client.application.config
    original = config.get("MICROSERVICES_TOKEN", "")
    yield
    config["MICROSERVICES_TOKEN"] = original


@pytest.fixture
def token(client: FlaskClient) -> Generator[str]:
    config = client.application.config
    original = config.get("MICROSERVICES_TOKEN", "")
    config["MICROSERVICES_TOKEN"] = TOKEN
    yield TOKEN
    config["MICROSERVICES_TOKEN"] = original


@pytest.mark.usefixtures("token")
def test_rejects_missing_token(client: FlaskClient) -> None:
    response = client.post(PING_ROUTE, json={})
    assert response.status_code == 401


def test_accepts_valid_token(client: FlaskClient, token: str) -> None:
    response = client.post(PING_ROUTE, json={}, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200


@pytest.mark.usefixtures("token")
@pytest.mark.parametrize("authorization", ["Bearer ", "Bearer wrong", f"Basic {TOKEN}", TOKEN])
def test_rejects_malformed_authorization(client: FlaskClient, authorization: str) -> None:
    response = client.post(PING_ROUTE, json={}, headers={"Authorization": authorization})
    assert response.status_code == 401


@pytest.mark.usefixtures("token")
def test_rejection_does_not_count_as_activity(client: FlaskClient) -> None:
    # An unauthenticated caller must not keep the server from timing out
    config = client.application.config
    last_request_time = config["LAST_REQUEST_TIME"]
    client.post(PING_ROUTE, json={})
    assert config["REQUEST_COUNTER"] == 0
    assert config["LAST_REQUEST_TIME"] == last_request_time


@pytest.mark.usefixtures("token")
def test_options_preflight_needs_no_token(client: FlaskClient) -> None:
    response = client.options(PING_ROUTE)
    assert response.status_code == 200


@pytest.mark.usefixtures("token")
def test_health_needs_no_token(client: FlaskClient) -> None:
    response = client.get("/health")
    assert response.status_code != 401


@pytest.mark.usefixtures("token")
def test_events_needs_token(client: FlaskClient) -> None:
    response = client.get("/events")
    assert response.status_code == 401


def test_rejected_request_publishes_no_event(client: FlaskClient, token: str) -> None:
    # An unauthenticated caller must not push events to the authenticated listeners
    listener = read_next_chunk(client, {"Authorization": f"Bearer {token}"})
    time.sleep(LISTENER_CONNECT_SECONDS)
    client.post(PING_ROUTE, json={}, headers=EVENT_STREAM)
    client.get("/health", headers=EVENT_STREAM)
    assert chunk(listener) == "event: health\ndata: {}\n\n"


@pytest.mark.usefixtures("restored_token")
def test_no_token_configured_allows_all(client: FlaskClient) -> None:
    configure_microservices_token(client.application, {})
    response = client.post(PING_ROUTE, json={})
    assert response.status_code == 200


@pytest.mark.usefixtures("restored_token")
def test_configure_reads_env(client: FlaskClient, caplog: pytest.LogCaptureFixture) -> None:
    app = client.application
    configure_microservices_token(app, {MICROSERVICES_TOKEN_ENV: TOKEN})
    assert app.config["MICROSERVICES_TOKEN"] == TOKEN

    with caplog.at_level(logging.WARNING):
        configure_microservices_token(app, {})
    assert not app.config["MICROSERVICES_TOKEN"]
    assert MICROSERVICES_TOKEN_ENV in caplog.text
