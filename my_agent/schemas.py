from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class ProductInput(ToolInput):
    product_id: str = Field(pattern=r"^SKU-[0-9]{3}$", description="Product Id such as SKU-001")


class PriceInput(ProductInput):
    price: float = Field(gt=0, allow_inf_nan=False)


class EmptyInput(ToolInput):
    pass


class RestockInput(ProductInput):
    quantity: int = Field(gt=0)


class StatusInput(ProductInput):
    status: Literal["active", "hidden"]


class ProposedAction(ProductInput):
    action: Literal["update_price", "update_status", "restock", "monitor"]

    reason: str = Field(min_length=1, max_length=500)


class Plan(ToolInput):
    actions: list[ProposedAction]
