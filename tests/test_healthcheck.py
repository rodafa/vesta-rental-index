import pytest
from django.test import Client


@pytest.mark.django_db
def test_healthcheck_returns_200():
    client = Client()
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.django_db
def test_database_is_localhost():
    """Guard: test runner must connect to localhost, never Railway."""
    from django.db import connection
    host = connection.settings_dict["HOST"]
    assert host in ("localhost", "127.0.0.1"), (
        f"Test DB host is {host!r}, expected localhost"
    )
