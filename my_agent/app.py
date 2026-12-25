import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from typing import Literal
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .analysis import investigate_store
from .planner import select
from .tools import Tools


class Request(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    request: str = Field(min_length=1)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    id: str
    decision: Literal["approve", "edit", "reject"]
    value: int | float | str | None = None
    comment: str = ""


class Review(BaseModel):
    decisions: list[Decision] = Field(min_length=1)


def save(path, run):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,data TEXT)")
        db.execute("INSERT OR REPLACE INTO runs VALUES(?,?)", (run["run_id"], json.dumps(run)))


def load(path, rid):
    with closing(sqlite3.connect(path)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():
            row = db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()
            if row:
                return json.loads(row[0])
    raise HTTPException(404, "Unknown run")


class Run:
    def __init__(self, path, data, client):
        self.path, self.data = path, data
        self.tools = Tools(client, self.log)

    def log(self, kind, **fields):
        self.data["events"].append(dict(kind=kind, time=time.time(), **fields))

    def checkpoint(self, stage):
        self.data["stage"] = stage
        self.log("stage", stage=stage)
        save(self.path, self.data)

    def investigate(self):
        self.checkpoint("investigating")
        read = self.tools.call
        self.data.update(investigate_store(read))
        findings = self.data["findings"]
        candidates = {}
        for f in findings:
            key = f["sku"]
            if key in candidates:
                key += ":" + f["issue"]
            candidates[key] = f
        selected = select(self.data["request"], candidates, self.log, self.data["summary"])
        self.data["selected"] = selected
        for key in selected:
            f = candidates[key]
            if not f["action"]:
                continue
            item = {
                "id": key,
                "state": "pending",
                "action": f["action"].copy(),
                "reason": f["reason"],
                "baseline": f["evidence"]["product"],
            }
            self.data["changes"].append(item)
            try:
                read(**item["action"])
            except ValueError as exc:
                item.update(state="blocked", error=str(exc))

    def validate_batch(self, decisions):
        pending = {c["id"]: c for c in self.data["changes"] if c["state"] == "pending"}
        if self.data["stage"] != "awaiting_review":
            raise HTTPException(409, "Run is not pending")
        # Validate the whole batch before recording approvals or making writes.
        updates = []
        for d in decisions:
            item = pending.pop(d.id, None)
            if not item:
                raise HTTPException(409, "Unknown, duplicate or decided proposal")
            action = item["action"].copy()
            if (d.value is not None) != (d.decision == "edit"):
                raise HTTPException(422, "Only edits require a value")
            if d.decision == "reject" and not d.comment.strip():
                raise HTTPException(422, "Explain rejection")
            if d.decision == "edit":
                action[action["tool"]] = d.value
                try:
                    self.tools.call(**action)
                except (ValueError, httpx.HTTPError) as exc:
                    self.log("invalid_edit", decision=d.model_dump(), error=str(exc))
                    save(self.path, self.data)
                    raise HTTPException(422, str(exc)) from exc
            updates.append((item, d, action))
        return updates

    def review(self, decisions):
        updates = self.validate_batch(decisions)
        for item, d, action in updates:
            self.log("review", **d.model_dump())
            if d.decision == "reject":
                item.update(state="rejected", comment=d.comment)
                self.data["revisions"].append(
                    {
                        "omit": d.id,
                        "reason": d.comment,
                        "next_step": "Leave unchanged for manual follow-up",
                    }
                )
            else:
                item.update(state="approved", action=action)
                if d.decision == "edit":
                    item["reason"] = "Reviewer override: " + (d.comment or "edited target")
        if any(d.decision == "reject" for _, d, _ in updates):
            rejected = {c["id"] for c in self.data["changes"] if c["state"] == "rejected"}
            self.data["selected"] = [key for key in self.data["selected"] if key not in rejected]
            self.log(
                "replan", selected=self.data["selected"], revisions=self.data["revisions"].copy()
            )
        self.data["status"] = "running"
        self.checkpoint("executing")
        for item, _, _ in updates:
            if item["state"] != "approved":
                continue
            try:
                self.tools.execute(item)
                item["state"] = "verified"
            except (ValueError, KeyError, httpx.HTTPError) as exc:
                item.update(state="failed", error=str(exc))
            self.log("verification", **item)
            save(self.path, self.data)

    def finish(self):
        states = {c["state"] for c in self.data["changes"]}
        if "pending" in states:
            stage = "awaiting_review"
        elif "error" in self.data:
            stage = "failed"
        elif not states:
            stage = "analysis_only"
        elif states == {"verified"}:
            stage = "success"
        elif "verified" in states:
            stage = "partial"
        else:
            stage = "incomplete"
        self.data["outcomes"] = {
            state: [c["id"] for c in self.data["changes"] if c["state"] == state]
            for state in sorted(states)
        }
        self.data["status"] = stage
        self.checkpoint(stage)


def create_app(path="runs.db", client=None):
    load_dotenv()
    api = FastAPI(title="Store investigator")
    lock = threading.Lock()
    store = (
        client
        if client is not None
        else httpx.Client(base_url=os.getenv("STORE_URL", "http://127.0.0.1:8100"))
    )

    @api.post("/runs")
    def start(body: Request):
        data = {
            "run_id": uuid4().hex,
            "request": body.request,
            "status": "running",
            "events": [],
            "changes": [],
            "revisions": [],
        }
        with lock:
            run = Run(path, data, store)
            try:
                run.investigate()
            except (ValueError, KeyError, sqlite3.Error, httpx.HTTPError) as exc:
                data["error"] = str(exc)
            run.finish()
        return {"run_id": data["run_id"], "status": data["status"]}

    @api.get("/runs/{rid}")
    def get(rid: str):
        data = load(path, rid)
        data.pop("events")
        return data

    @api.get("/runs/{rid}/events")
    def events(rid: str):
        return load(path, rid)["events"]

    @api.post("/runs/{rid}/review")
    def review(rid: str, body: Review):
        with lock:
            run = Run(path, load(path, rid), store)
            run.review(body.decisions)
            run.finish()
            return get(rid)

    @api.get("/runs/{rid}/report")
    def report(rid: str):
        data = get(rid)
        if data["stage"] in ("investigating", "executing", "awaiting_review"):
            raise HTTPException(409, "Report pending")
        return data

    return api


app = create_app()
