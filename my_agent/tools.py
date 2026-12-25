import sqlite3
import time

import httpx

from .analysis import MAX_ORDER_USD, analyze, cents
from .client import request
from .schemas import EmptyInput as Empty
from .schemas import PriceInput as Price
from .schemas import ProductInput as Product
from .schemas import RestockInput as Quantity
from .schemas import StatusInput as Status

# Schema, HTTP method and route. No arbitrary URL or store admin access.
TOOLS = {
    "products": (Empty, "GET", "/products"),
    "product": (Product, "GET", "/products/{sku}"),
    "metrics": (Empty, "GET", "/metrics"),
    "history": (Empty, "GET", "/change-history"),
    "orders": (Empty, "GET", "/restock-orders"),
    "analysis": (Empty, "SQL", ""),
    "price": (Price, "PATCH", "/products/{sku}/price"),
    "status": (Status, "PATCH", "/products/{sku}/status"),
    "quantity": (Quantity, "POST", "/restock-orders"),
}


def policy(args, p=None, orders=()):
    if not isinstance(args, (Price, Status, Quantity)):
        return "allow", "read only"
    if isinstance(args, Price):
        return price_policy(args, p)
    if isinstance(args, Quantity):
        return order_policy(args, p, orders)
    return "ask", "review required"


def price_policy(args, p):
    target, current = cents(args.price), cents(p["price"])
    if target != target.to_integral_value():
        return "block", "fractional cents"
    if target < cents(p["unit_cost"]):
        return "block", "below cost"
    if target < current and p["stock"] <= 0:
        return "block", "out of stock"
    if abs(target - current) * 100 > current * 30:
        return "block", "over 30%"
    return "ask", "review required"


def order_policy(args, p, orders):
    if not 0 < args.quantity <= p["supplier_max_restock"]:
        return "block", "supplier limit"
    if args.quantity * cents(p["unit_cost"]) > cents(MAX_ORDER_USD):
        return "block", "over budget"
    if any(o["product_id"] == args.product_id and o["status"] == "open" for o in orders):
        return "block", "open order exists"
    return "ask", "review required"


class Tools:
    def __init__(self, client, log):
        self.client, self.log = client, log

    def validate(self, schema, inputs, record):
        values = inputs.copy()
        if "sku" in values:
            values["product_id"] = values.pop("sku")
        try:
            return schema(**values)
        except ValueError:
            self.log("policy", **record, decision="block", reason="invalid arguments")
            raise

    def call(self, tool, *, approval=None, **inputs):
        start = time.monotonic()
        record = {"tool": tool, "inputs": inputs}
        try:
            schema, method, path = TOOLS[tool]
            args = self.validate(schema, inputs, record)
            body = None
            product = None
            orders = []
            if method in ("POST", "PATCH"):
                product = self.call("product", sku=args.product_id)
                if method == "POST":
                    orders = self.call("orders")
            decision, reason = policy(args, product, orders)
            self.log("policy", **record, decision=decision, reason=reason)
            if decision == "block":
                raise ValueError(reason)
            if decision == "ask":
                if approval is None:
                    record["output"] = "awaiting review"
                    return None
                if approval["state"] != "approved" or approval["action"] != {
                    "tool": tool,
                    **inputs,
                }:
                    raise ValueError("approval mismatch")
                if product != approval["baseline"]:
                    raise ValueError("stale proposal")
                body = {tool: inputs[tool], "reason": approval["reason"]}
                if method == "POST":
                    body["product_id"] = args.product_id
            result = (
                analyze(self.call("metrics"))
                if method == "SQL"
                else request(self.client, self.log, method, path.format(**inputs), body)
            )
            record["output"] = result
            return result
        except (httpx.HTTPError, ValueError, KeyError, sqlite3.Error) as exc:
            record["error"] = str(exc)
            raise
        finally:
            self.log("tool", **record, ms=round((time.monotonic() - start) * 1000))

    def execute(self, item):
        action = item["action"]
        field, sku = action["tool"], action["sku"]
        for _attempt in range(2 if field == "price" else 1):
            receipt = self.call(**action, approval=item)
            if field == "quantity":
                seen = next((o for o in self.call("orders") if o["id"] == receipt["id"]), None)
                item["observed"] = seen
                if (
                    seen
                    and seen["product_id"] == sku
                    and seen["quantity"] == action[field]
                    and seen["status"] == "open"
                    and cents(seen["total_cost"])
                    == action[field] * cents(item["baseline"]["unit_cost"])
                ):
                    return
                break
            deadline = time.monotonic() + 3
            while True:
                seen = self.call("product", sku=sku)
                item["observed"] = seen[field]
                if seen["id"] == sku and seen[field] == action[field]:
                    return
                if field != "status" or time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
        raise ValueError("read-back mismatch")
