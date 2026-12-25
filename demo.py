"""Run an isolated mock store. Scripted approvals are for this demo only."""

import os
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from my_agent.app import create_app
from store_api.app import create_app as create_store

if __name__ == "__main__":
    os.environ["PLANNER_MODE"] = "offline"
    with tempfile.TemporaryDirectory() as folder:
        store = TestClient(create_store())
        api = TestClient(create_app(Path(folder) / "demo.db", store))
        start = api.post("/runs", json={"request": "Revenue down. Diagnose and fix it."}).json()
        path = "/runs/" + start["run_id"]
        print(start)
        data = api.get(path).json()
        print(data["summary"])
        for f in data["findings"]:
            print(
                f["sku"],
                f["reason"],
                f["evidence"]["metrics"]["prior"]["revenue"],
                f["evidence"]["metrics"]["recent"]["revenue"],
            )
        decisions = [{"id": c["id"], "decision": "approve"} for c in data["changes"]]
        api.post(path + "/review", json={"decisions": decisions}).raise_for_status()
        for i, event in enumerate(api.get(path + "/events").json(), 1):
            if event["kind"] == "http":
                print(i, event["method"], event["path"], event["status"])
            elif event["kind"] in ("stage", "verification", "model"):
                print(
                    i,
                    event["kind"],
                    event.get("stage", event.get("observed", event.get("selected"))),
                )
        print(api.get(path + "/report").json()["status"])
