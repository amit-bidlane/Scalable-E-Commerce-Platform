"""The tags in the generated OpenAPI schema, which group the routes in /docs. Tags change no response.

The schema is built from the app object alone, so there is no database or Redis fixture here.
"""

import pytest

from app.main import app

ORDERS = "/api/v1/orders"


@pytest.mark.parametrize(
    "method, path, tags",
    [
        ("get", ORDERS, ["orders"]),
        ("get", ORDERS + "/{order_id}", ["orders"]),
        ("patch", ORDERS + "/{order_id}/status", ["orders"]),
        ("post", ORDERS, ["orders", "payments"]),
        ("post", "/api/v1/payments/webhooks/{provider}", ["payments"]),
    ],
    ids=["list-orders", "order-detail", "order-status", "create-order", "payment-webhook"],
)
def test_route_tags(method, path, tags) -> None:
    assert sorted(app.openapi()["paths"][path][method].get("tags", [])) == tags


def test_the_orders_tag_has_a_description() -> None:
    entries = {tag["name"]: tag.get("description") for tag in app.openapi().get("tags", [])}

    assert "orders" in entries, sorted(entries)
    assert entries["orders"]
