"""The app runs on ASGI in production; check the middleware stack there."""

import pytest
from django.urls import reverse

pytestmark = pytest.mark.django_db(transaction=True)


async def test_async_login_flow(async_client, django_user_model):
    from asgiref.sync import sync_to_async

    await sync_to_async(django_user_model.objects.create_user)(
        username="jason", password="a-long-test-password-123"
    )
    assert (await async_client.get(reverse("core:home"))).status_code == 302
    response = await async_client.post(
        reverse("accounts:login"),
        {"username": "jason", "password": "a-long-test-password-123"},
    )
    assert response.status_code == 302
    page = await async_client.get(reverse("core:home"))
    assert page.status_code == 200
    assert page["Cache-Control"] == "no-store"


async def test_async_healthz(async_client):
    response = await async_client.get("/healthz")
    assert response.status_code == 200
