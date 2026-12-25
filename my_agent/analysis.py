"""Fixed SQLite queries and evidence-backed repair candidates."""

import sqlite3
from contextlib import closing
from decimal import Decimal

MAX_ORDER_USD = 5000


def cents(value):
    return Decimal(str(value)) * 100


def get_periods(conn):
    result = conn.execute("""
        WITH latest AS
        (SELECT MAX(date) AS latest_date FROM metrics)

        SELECT date(latest_date, '-19 days') as previous_start,
        date(latest_date, '-10 days') as previous_end,
        date(latest_date, '-9 days') as recent_start,
        latest_date AS recent_end
        FROM latest
                """).fetchone()
    return dict(result)


def percentage_change(previous, recent):
    return round(100 * (recent - previous) / previous, 2) if previous else None


def analyze(rows):
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute(
            "CREATE TABLE metrics(date TEXT,sku TEXT,views INTEGER,orders INTEGER,cents INTEGER,PRIMARY KEY(date,sku))"
        )
        db.executemany(
            "INSERT INTO metrics VALUES(?,?,?,?,?)",
            [
                (
                    r["date"],
                    r["product_id"],
                    r["page_views"],
                    r["orders"],
                    round(cents(r["revenue"])),
                )
                for r in rows
            ],
        )
        db.execute("PRAGMA query_only=ON")
        periods = get_periods(db)
        query = """
        WITH scoped AS (
            SELECT * FROM metrics WHERE date >= :previous_start
            UNION ALL
            SELECT date,'store',views,orders,cents FROM metrics WHERE date >= :previous_start
        )
        SELECT sku, CASE WHEN date >= :recent_start THEN 'recent' ELSE 'prior' END AS period,
            MIN(date) AS start, MAX(date) AS end, COUNT(DISTINCT date) AS days,
            SUM(views) AS views, SUM(orders) AS orders, SUM(cents)/100.0 AS revenue,
            ROUND(100.0*SUM(orders)/NULLIF(SUM(views),0),2) AS conversion_pct
        FROM scoped GROUP BY sku,period
        """
        stats = {}
        for row in db.execute(query, periods):
            record = dict(row)
            if record.pop("days") != 10:
                raise ValueError("Incomplete ten-day window")
            sku = record.pop("sku")
            period = record.pop("period")
            stats.setdefault(sku, {})[period] = record
    if not stats:
        raise ValueError("Empty metrics")
    for pair in stats.values():
        previous, recent = pair["prior"], pair["recent"]
        for key in ("revenue", "views", "orders"):
            pair[key + "_change_pct"] = percentage_change(previous[key], recent[key])
        pair["revenue_difference"] = round(recent["revenue"] - previous["revenue"], 2)
        if None not in (previous["conversion_pct"], recent["conversion_pct"]):
            pair["conversion_change_pp"] = round(
                recent["conversion_pct"] - previous["conversion_pct"], 2
            )
    return stats


def average_daily_demand(recent_orders, days):
    if days <= 0:
        return None
    return round(recent_orders / days, 2)


def calculate_days_remaining(stock, daily_demand):
    if stock == 0:
        return 0
    if daily_demand in [0, None] and stock > 0:
        return None

    return round(stock / daily_demand, 2)


def classify_inventory(stock, days_remaining):
    if stock == 0:
        return "out_of_stock"
    if days_remaining is None:
        return "unknown"
    if days_remaining <= 5:
        return "low_stock"
    return "healthy"


def has_open_restock(product_id, restock_orders):
    for order in restock_orders:
        if order["product_id"] == product_id and order["status"] == "open":
            return True
    return False


def calculate_restock_quantity(
    daily_demand, unit_cost, supplier_max, target_days=5, budget=MAX_ORDER_USD
):
    if daily_demand is None or daily_demand <= 0:
        return 0
    if unit_cost <= 0:
        return 0
    desired_quantity = round(daily_demand * target_days)
    maximum_affordable = int(cents(budget) // cents(unit_cost))
    return min(desired_quantity, maximum_affordable, supplier_max)


def diagnose(stats, products, history, orders):
    findings = []
    for p in products:
        sku = p["id"]
        pair = stats[sku]
        recent = pair["recent"]
        evidence = {"product": p, "metrics": pair}

        def add(issue, reason, action=None, *, sku=sku, evidence=evidence, **details):
            findings.append(
                {
                    "issue": issue,
                    "sku": sku,
                    "reason": reason,
                    "action": action,
                    "evidence": {**evidence, **details},
                }
            )

        events = sorted(
            (
                e
                for e in history
                if e["product_id"] == sku
                and pair["prior"]["start"] <= e["timestamp"][:10] <= recent["end"]
            ),
            key=lambda e: e["timestamp"],
            reverse=True,
        )
        for field in ("price", "status"):
            event = next((e for e in events if e["field"] == field), None)
            if not event or recent["revenue"] >= pair["prior"]["revenue"]:
                continue
            old = event["old_value"]
            if (
                field == "price"
                and p["price"] == float(event["new_value"]) > float(old)
                and (recent["conversion_pct"] or 0) < (pair["prior"]["conversion_pct"] or 0)
            ):
                add(
                    "price",
                    "Conversion fell alongside a price increase. Restore the prior price.",
                    {"tool": "price", "sku": sku, "price": float(old)},
                    change=event,
                )
            if (
                field == "status"
                and old == "active"
                and p["status"] == event["new_value"] == "hidden"
            ):
                add(
                    "status",
                    "Listing was hidden during the decline. Restore visibility.",
                    {"tool": "status", "sku": sku, "status": old},
                    change=event,
                )
        rate = average_daily_demand(recent["orders"], 10)
        cover = calculate_days_remaining(p["stock"], rate)
        status = classify_inventory(p["stock"], cover)
        if status in ("healthy", "unknown"):
            continue
        pending = [o for o in orders if o["product_id"] == sku and o["status"] == "open"]
        evidence.update(daily_demand=rate, inventory_status=status)
        quantity = calculate_restock_quantity(rate, p["unit_cost"], p["supplier_max_restock"])
        if has_open_restock(sku, orders):
            add(
                "inbound",
                "Check delivery of the existing order. Avoid duplicate replenishment.",
                open_orders=pending,
                days_cover=cover,
            )
        elif quantity:
            add(
                "quantity",
                "Low stock. Buy up to five days of recent demand within limits.",
                {"tool": "quantity", "sku": sku, "quantity": quantity},
                days_cover=cover,
                estimated_cost=round(quantity * p["unit_cost"], 2),
            )
        else:
            add("stock", "No recent demand estimate. Check inventory manually.")
    return findings


def investigate_store(dispatch):
    stats = dispatch("analysis")
    findings = diagnose(stats, dispatch("products"), dispatch("history"), dispatch("orders"))
    return {"summary": stats["store"], "findings": findings}
