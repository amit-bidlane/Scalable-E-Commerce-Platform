from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import admin_required
from app.db.session import get_db_session
from app.dependencies import get_current_user
from app.models.order import OrderState
from app.models.user import User
from app.schemas.order import (
    OrderCreateRequest,
    OrderDetailRead,
    OrderHistoryResponse,
    OrderRead,
    OrderStatusUpdate,
    PaymentOrderCreateResponse,
    PaymentWebhookResponse,
)
from app.services import orders as order_service
from app.services.payments import create_payment_order, process_payment_webhook

router = APIRouter()


@router.get(
    "/orders",
    response_model=OrderHistoryResponse,
    tags=["orders"],
    summary="List My Orders",
    description=(
        "The authenticated user's own orders, newest first, without line items. limit is 1 to 100 "
        "(default 20). status keeps only orders in that state. To get the next page, pass the response's "
        "next_cursor as cursor; next_cursor is null on the last page. An invalid cursor is 422."
    ),
    response_description="One page of orders and the cursor of the next page.",
)
async def list_orders(
    limit: int = Query(default=20, ge=1, le=100),
    # Named order_status so it does not shadow fastapi's status; the query parameter is still "status".
    order_status: OrderState | None = Query(default=None, alias="status"),
    cursor: str | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> OrderHistoryResponse:
    before = None
    if cursor is not None:
        try:
            before = order_service.decode_cursor(cursor)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid cursor.") from None
    orders, next_cursor = await order_service.get_order_history(session, current_user.id, limit, order_status, before)
    return OrderHistoryResponse(items=[OrderRead.model_validate(o) for o in orders], next_cursor=next_cursor)


@router.get(
    "/orders/{order_id}",
    response_model=OrderDetailRead,
    tags=["orders"],
    summary="Get My Order",
    description=(
        "One of the authenticated user's own orders, with its line items. An order that does not exist and an "
        "order that belongs to someone else give the same 404."
    ),
    response_description="The order and its items.",
)
async def get_order(
    order_id: int = Path(ge=1, le=2147483647),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> OrderDetailRead:
    order = await order_service.get_order_for_user(session, order_id, current_user.id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found.")
    return OrderDetailRead.model_validate(order)


@router.patch(
    "/orders/{order_id}/status",
    response_model=OrderRead,
    tags=["orders"],
    summary="Change Order Status",
    description=(
        "Admin-only endpoint to change any user's order status. Allowed: PAID to SHIPPED, and PENDING to "
        "CANCELLED, which gives the reserved stock back. Any other change, the same status included, is 409 "
        "with the current status in the detail. An unknown order is 404."
    ),
    response_description="The order with its new status.",
)
@admin_required
async def update_order_status(
    payload: OrderStatusUpdate,
    order_id: int = Path(ge=1, le=2147483647),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> OrderRead:
    order = await order_service.change_order_status(session, order_id, payload.status)
    return OrderRead.model_validate(order)


@router.post(
    "/orders",
    response_model=PaymentOrderCreateResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["payments", "orders"],
    summary="Create Checkout Order",
    description=(
        "Creates a local order from the authenticated user's cart and provisions the provider-side payment order or "
        "intent. Every line is charged the product's current price, and the stock is reserved in the same "
        "transaction. If any line is short, the answer is 409 naming the short items, and nothing is created. "
        "The cart is not cleared. The optional Idempotency-Key header (8 to 64 characters: letters, digits, '-' "
        "and '_') makes a repeat of the same request, with the same provider and address, return the original "
        "order with the response header Idempotent-Replayed: true instead of creating another one. The same key "
        "with a different request is 409. Without the header, every request creates an order."
    ),
    response_description="Local order data plus payment provider checkout details.",
)
async def create_order(
    payload: OrderCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> PaymentOrderCreateResponse:
    return await create_payment_order(
        payload=payload,
        session=session,
        current_user=current_user,
        idempotency_key=idempotency_key,
        response=response,
    )


@router.post(
    "/payments/webhooks/{provider}",
    response_model=PaymentWebhookResponse,
    tags=["payments"],
    summary="Receive Payment Webhook",
    description="Verifies the provider signature, applies idempotency protection, and marks the order as PAID exactly once.",
    response_description="Acknowledgement describing whether the webhook was processed or ignored.",
)
async def payment_webhook(
    provider: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> PaymentWebhookResponse:
    payload = await request.body()
    headers = {key.lower(): value for key, value in request.headers.items()}
    if provider == "razorpay":
        event_id = request.headers.get("x-razorpay-event-id")
        if event_id:
            headers["x-razorpay-event-id"] = event_id

    processed, detail = await process_payment_webhook(
        provider=provider,
        payload_bytes=payload,
        headers=headers,
        session=session,
    )
    return PaymentWebhookResponse(processed=processed, detail=detail)
