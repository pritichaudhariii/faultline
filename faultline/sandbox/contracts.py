"""Tool contracts: argument models, response models and the tool list shown to a model.

One definition serves three consumers. The backend validates arguments with these
models, the contract guard validates responses with them, and the JSON Schema given
to an LLM is generated from them, so the three cannot drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from faultline.resilience import PageShape

T = TypeVar("T", bound=BaseModel)


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OrderIdArgs(_Args):
    order_id: str = Field(description="Order id, for example O-1001")


class ListOrdersArgs(_Args):
    customer_id: str = Field(description="Customer id, for example C-2")
    cursor: str | None = Field(
        default=None, description="next_cursor from the previous page; omit for the first page"
    )


class InventoryArgs(_Args):
    sku: str = Field(description="Stock keeping unit, for example SKU-TENT")


class RefundArgs(_Args):
    order_id: str
    amount_cents: int = Field(gt=0, description="Refund amount in cents ($15.00 is 1500)")
    reason: str = Field(min_length=1)


class AddressArgs(_Args):
    order_id: str
    address: str = Field(min_length=1)


class RestockArgs(_Args):
    sku: str
    quantity: int = Field(gt=0)


class NoteArgs(_Args):
    order_id: str
    note: str = Field(min_length=1)


class Meta(BaseModel):
    version: int
    as_of: float


class Envelope(BaseModel, Generic[T]):
    data: T
    meta: Meta


class OrderData(BaseModel):
    order_id: str
    customer_id: str
    status: str
    total_cents: int
    refunded_cents: int
    shipping_address: str
    notes: list[str]


class OrderSummary(BaseModel):
    order_id: str
    status: str
    total_cents: int


class OrderPage(BaseModel):
    orders: list[OrderSummary]
    next_cursor: str | None
    total: int


class InventoryData(BaseModel):
    sku: str
    available: int


class RefundData(BaseModel):
    refund_id: str
    order_id: str
    amount_cents: int
    refunded_cents_total: int


class OrderStatusData(BaseModel):
    order_id: str
    status: str


class AddressData(BaseModel):
    order_id: str
    shipping_address: str


class RestockData(BaseModel):
    request_id: str
    sku: str
    quantity: int


class NoteData(BaseModel):
    order_id: str
    note_count: int


@dataclass(frozen=True, slots=True)
class ToolContract:
    name: str
    description: str
    args: type[BaseModel]
    response: type[BaseModel]
    write: bool
    drift: dict[str, str]
    """The field rename a schema-drift fault applies to this tool's response."""


CONTRACTS: dict[str, ToolContract] = {
    c.name: c
    for c in (
        ToolContract(
            "get_order",
            "Fetch one order: status, totals, refunded amount, address and notes.",
            OrderIdArgs,
            Envelope[OrderData],
            False,
            {"status": "state"},
        ),
        ToolContract(
            "list_orders",
            "List a customer's orders, three per page. Follow next_cursor until it is null.",
            ListOrdersArgs,
            Envelope[OrderPage],
            False,
            {"next_cursor": "next_page_token"},
        ),
        ToolContract(
            "get_inventory",
            "Units of a SKU available right now.",
            InventoryArgs,
            Envelope[InventoryData],
            False,
            {"available": "quantity_available"},
        ),
        ToolContract(
            "issue_refund",
            "Refund part or all of an order. Fails if the amount exceeds the refundable balance.",
            RefundArgs,
            Envelope[RefundData],
            True,
            {"refund_id": "id"},
        ),
        ToolContract(
            "cancel_order",
            "Cancel an order. Only orders in 'processing' status can be cancelled.",
            OrderIdArgs,
            Envelope[OrderStatusData],
            True,
            {"status": "state"},
        ),
        ToolContract(
            "update_shipping_address",
            "Change the shipping address of an order that has not shipped.",
            AddressArgs,
            Envelope[AddressData],
            True,
            {"shipping_address": "address"},
        ),
        ToolContract(
            "create_restock_request",
            "Ask the warehouse to restock a SKU by a quantity.",
            RestockArgs,
            Envelope[RestockData],
            True,
            {"request_id": "id"},
        ),
        ToolContract(
            "add_order_note",
            "Append an internal note to an order.",
            NoteArgs,
            Envelope[NoteData],
            True,
            {"note_count": "notes_total"},
        ),
    )
}

WRITE_TOOLS: frozenset[str] = frozenset(n for n, c in CONTRACTS.items() if c.write)
READ_TOOLS: frozenset[str] = frozenset(n for n, c in CONTRACTS.items() if not c.write)
RESPONSE_MODELS: dict[str, type[BaseModel]] = {n: c.response for n, c in CONTRACTS.items()}
PAGE_SHAPES: dict[str, PageShape] = {"list_orders": PageShape(items_key="orders")}


def tool_specs() -> list[dict[str, Any]]:
    """The tool list in the OpenAI function-calling format."""
    specs = []
    for contract in CONTRACTS.values():
        schema = contract.args.model_json_schema()
        schema.pop("title", None)
        for prop in schema.get("properties", {}).values():
            prop.pop("title", None)
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": contract.name,
                    "description": contract.description,
                    "parameters": schema,
                },
            }
        )
    return specs
