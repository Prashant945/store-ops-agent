import pytest
from fastapi.testclient import TestClient

from my_agent.app import create_app
from my_agent.tools import Tools
from store_api.app import create_app as mock_store


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("PLANNER_MODE", "offline")
    client = TestClient(mock_store())
    client.post("/admin/reset").raise_for_status()
    client.post(
        "/admin/faults",
        json={"rate_limit_every": 0, "status_lag_seconds": 0, "silent_price_fail_mode": "off"},
    ).raise_for_status()
    return client


def start(store, tmp_path, request="Revenue down. Find out why and fix it"):
    api = TestClient(create_app(tmp_path / "runs.db", store))
    run = api.post("/runs", json={"request": request}).json()
    return api, "/runs/" + run["run_id"]


def approve(api, path):
    changes = api.get(path).json()["changes"]
    return api.post(
        path + "/review",
        json={"decisions": [{"id": c["id"], "decision": "approve"} for c in changes]},
    ).json()


def test_diagnosis(store, tmp_path):
    api, path = start(store, tmp_path)
    assert api.get(path + "/report").status_code == 409
    data = api.get(path).json()
    facts = {f["sku"]: f["evidence"] for f in data["findings"]}
    assert facts["SKU-001"]["change"]["old_value"] == "99.00"
    assert facts["SKU-001"]["metrics"]["recent"]["conversion_pct"] == 1.66
    assert facts["SKU-014"]["change"]["new_value"] == "hidden"
    assert facts["SKU-008"]["days_cover"] == 3.01
    assert facts["SKU-019"]["open_orders"][0]["id"] == "RO-002"
    assert {c["id"] for c in data["changes"]} == {"SKU-001", "SKU-008", "SKU-014"}
    assert store.get("/products/SKU-001").json()["price"] == 139


def test_grounding(store, tmp_path):
    api, path = start(store, tmp_path, "Analyze revenue only")
    report = api.get(path + "/report").json()
    assert report["status"] == "analysis_only"
    rows = store.get("/metrics").json()
    for sku, pair in [("store", report["summary"])] + [
        (f["sku"], f["evidence"]["metrics"]) for f in report["findings"]
    ]:
        for period, lo, hi in [("prior", 11, 20), ("recent", 21, 30)]:
            batch = [
                r
                for r in rows
                if lo <= int(r["date"][-2:]) <= hi and (sku == "store" or r["product_id"] == sku)
            ]
            for key in ("orders", "views", "revenue"):
                assert pair[period][key] == sum(
                    r["page_views" if key == "views" else key] for r in batch
                )
            assert pair[period]["conversion_pct"] == round(
                100 * pair[period]["orders"] / pair[period]["views"], 2
            )
        for key in ("views", "revenue"):
            assert pair[key + "_change_pct"] == round(
                100 * (pair["recent"][key] / pair["prior"][key] - 1), 2
            )


@pytest.mark.parametrize(
    "sku,tool,value,reason",
    [
        ("SKU-001", "price", 1, "below cost"),
        ("SKU-001", "price", 181, "over 30"),
        ("SKU-008", "quantity", 179, "over budget"),
        ("SKU-019", "price", 17, "out of stock"),
    ],
)
def test_policy(store, sku, tool, value, reason):
    with pytest.raises(ValueError, match=reason):
        Tools(store, lambda *a, **kw: None).call(tool, sku=sku, **{tool: value})


def test_resilience(store, tmp_path):
    store.post(
        "/admin/faults",
        json={
            "rate_limit_every": 7,
            "status_lag_seconds": 0.4,
            "silent_price_fail_mode": "first_write",
        },
    ).raise_for_status()
    api, path = start(store, tmp_path)
    result = approve(api, path)
    events = api.get(path + "/events").json()
    http = [e for e in events if e["kind"] == "http"]
    assert any(e["status"] == 429 for e in http)
    assert sum(e["path"].endswith("/price") and e["status"] == 200 for e in http) == 2
    assert result["status"] == "success"
    assert [
        c["observed"] if c["id"] != "SKU-008" else c["observed"]["quantity"]
        for c in result["changes"]
    ] == [99, 174, "active"]


def test_partial(store, tmp_path):
    store.post("/admin/faults", json={"silent_price_fail_mode": "always"}).raise_for_status()
    api, path = start(store, tmp_path)
    approve(api, path)
    report = api.get(path + "/report").json()
    assert report["status"] == "partial"
    assert [c["state"] for c in report["changes"]] == ["failed", "verified", "verified"]
    assert report["changes"][0]["observed"] == 139


def test_restart_edit_reject(store, tmp_path):
    _, path = start(store, tmp_path)
    api = TestClient(create_app(tmp_path / "runs.db", store))
    edit = {"id": "SKU-001", "decision": "edit", "value": 1}
    assert api.post(path + "/review", json={"decisions": [edit]}).status_code == 422
    edit["value"] = 105
    data = api.post(
        path + "/review",
        json={
            "decisions": [
                edit,
                {"id": "SKU-008", "decision": "reject", "comment": "hold for count"},
            ]
        },
    ).json()
    assert data["status"] == "awaiting_review" and data["changes"][0]["observed"] == 105
    assert data["revisions"][0]["omit"] == "SKU-008"
    assert api.post(path + "/review", json={"decisions": [edit]}).status_code == 409
    assert len(store.get("/restock-orders").json()) == 2


def test_stale(store, tmp_path):
    api, path = start(store, tmp_path, "Fix SKU-001")
    store.patch("/products/SKU-001/price", json={"price": 140}).raise_for_status()
    assert approve(api, path)["changes"][0]["error"] == "stale proposal"
    assert store.get("/products/SKU-001").json()["price"] == 140


@pytest.mark.parametrize("selection", ["SKU-001", "SKU-999"])
def test_model_boundary(store, tmp_path, monkeypatch, selection):
    import json

    from my_agent import llm

    monkeypatch.setenv("PLANNER_MODE", "gemini")

    def reply(prompt, schema):
        assert "SKU-001" in prompt and "actions" in schema["required"]
        plan = {
            "actions": [{"product_id": selection, "action": "update_price", "reason": "Restore"}]
        }
        return json.dumps(plan), {"total_tokens": 123}

    monkeypatch.setattr(llm, "ask_gemini_structured", reply)
    api, path = start(store, tmp_path)
    data = api.get(path).json()
    assert data["status"] == ("awaiting_review" if selection == "SKU-001" else "failed")
    assert any(
        e["kind"] == "model" and e["usage"]["total_tokens"] == 123
        for e in api.get(path + "/events").json()
    )
    assert store.get("/products/SKU-001").json()["price"] == 139


def test_status_timeout(store, tmp_path):
    store.post("/admin/faults", json={"status_lag_seconds": 20}).raise_for_status()
    api, path = start(store, tmp_path, "Restore SKU-014")
    data = approve(api, path)
    assert data["status"] == "incomplete"
    assert data["changes"][0]["observed"] == "hidden"


def test_order_arrives_during_review(store, tmp_path):
    api, path = start(store, tmp_path, "Restock SKU-008")
    store.post("/restock-orders", json={"product_id": "SKU-008", "quantity": 10}).raise_for_status()
    data = approve(api, path)
    assert data["status"] == "incomplete"
    assert data["changes"][0]["error"] == "open order exists"
    assert len(store.get("/restock-orders").json()) == 3


def test_invalid_batch_cannot_partially_execute(store, tmp_path):
    api, path = start(store, tmp_path)
    result = api.post(
        path + "/review",
        json={
            "decisions": [
                {"id": "SKU-001", "decision": "approve"},
                {"id": "SKU-008", "decision": "edit", "value": 179},
            ]
        },
    )
    assert result.status_code == 422
    assert store.get("/products/SKU-001").json()["price"] == 139
    assert api.get(path + "/report").status_code == 409
    assert any(e.get("decision") == "block" for e in api.get(path + "/events").json())


def test_rejection_revises_plan(store, tmp_path):
    api, path = start(store, tmp_path, "Fix SKU-001")
    reject = {"id": "SKU-001", "decision": "reject"}
    assert api.post(path + "/review", json={"decisions": [reject]}).status_code == 422
    reject["comment"] = "Keep campaign pricing"
    data = api.post(path + "/review", json={"decisions": [reject]}).json()
    assert data["selected"] == [] and data["status"] == "incomplete"
    assert data["outcomes"] == {"rejected": ["SKU-001"]}
    assert any(e["kind"] == "replan" for e in api.get(path + "/events").json())
    assert store.get("/products/SKU-001").json()["price"] == 139


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        '{"actions":[{"product_id":"SKU-001","action":"restock","reason":"Buy"}]}',
        '{"actions":[{"product_id":"SKU-001","action":"update_price","price":109,"reason":"test"}]}',
    ],
)
def test_unsupported_gemini_output(store, tmp_path, monkeypatch, raw):
    from my_agent import llm

    monkeypatch.setenv("PLANNER_MODE", "gemini")
    monkeypatch.setattr(llm, "ask_gemini_structured", lambda *_: (raw, None))
    api, path = start(store, tmp_path)
    data = api.get(path + "/report").json()
    assert data["status"] == "failed" and data["changes"] == []
    assert store.get("/products/SKU-001").json()["price"] == 139


def test_all_reads_then_review_and_verified_order(store, tmp_path):
    api, path = start(store, tmp_path, "Fix inventory issues")
    assert all(
        e["method"] == "GET" for e in api.get(path + "/events").json() if e["kind"] == "http"
    )
    data = approve(api, path)
    assert data["outcomes"] == {"verified": ["SKU-008"]}
    order = data["changes"][0]["observed"]
    assert order["quantity"] == 174 and order["total_cost"] == 4872
    assert order in store.get("/restock-orders").json()
    assert (
        api.post(
            path + "/review", json={"decisions": [{"id": "SKU-008", "decision": "approve"}]}
        ).status_code
        == 409
    )


def test_gemini_adapter(store, tmp_path, monkeypatch):
    from unittest.mock import patch

    from my_agent import llm

    monkeypatch.setenv("PLANNER_MODE", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")
    with patch.object(llm.genai, "Client") as factory:
        generate = factory.return_value.__enter__.return_value.interactions.create
        response = generate.return_value
        response.output_text = (
            '{"actions":[{"product_id":"SKU-001","action":"update_price","reason":"Try $109"}]}'
        )
        response.usage = {"total_tokens": 42}
        api, path = start(store, tmp_path)
        args = generate.call_args.kwargs
        assert args["response_format"]["schema"]["required"] == ["actions"]
        assert "SKU-001" in args["input"] and "131734" in args["input"]
        data = api.get(path).json()
        assert data["changes"][0]["action"]["price"] == 99
        assert "$109" not in str(data)
        assert any(e.get("usage") == {"total_tokens": 42} for e in api.get(path + "/events").json())
