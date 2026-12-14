"""A generated tag must appear in the inventory list right away."""

from fastapi.testclient import TestClient

from conftest import tenant_user


def test_generated_tags_are_listed_by_the_inventory(mocked_db) -> None:
    """The HTTP round-trip: generate on one page, list on the inventory."""

    from bill_service.auth_helper import get_current_user
    from bill_service.main import app

    user = tenant_user()
    client = TestClient(app)

    # The test harness has no auth server: override the dependency.
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        generated = client.post(
            "/linens/generate-tags",
            json={
                "category": "TOWEL",
                "item_type": "Bath Towel",
                "client_name": "Goldi Sands",
                "quantity": 1,
                "hotel_id": "goldi-sands",
                "hotel_code": "G",
            },
        )
        assert generated.status_code == 201, generated.text
        linen_id = generated.json()["items"][0]["linen_id"]

        listed = client.get("/linens", params={"limit": 5})
        assert listed.status_code == 200, listed.text
        items = listed.json()["items"]
        assert linen_id in [row["linen_id"] for row in items]
        # Newest first, so a freshly generated batch is on the first page.
        assert items[0]["linen_id"] == linen_id
    finally:
        app.dependency_overrides.pop(get_current_user, None)
