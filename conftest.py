from itertools import count

import seedance
import pytest
from fastapi.testclient import TestClient

from db import db, issue
from hub import app


@pytest.fixture
def fresh_api(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DATA",str(tmp_path))
    numbers = count(1)
    monkeypatch.setattr(seedance,"task_number",lambda:str(next(numbers)))
    with TestClient(app) as http:
        with db(True) as c:
            token = issue(c, "admin", "standalone")
            # Model keys retained by installations upgraded from the legacy node protocol.
            legacy = [{"X-API-Key": issue(c, "agent", name)} for name in ("a", "b")]
        admin = {"Authorization": "Bearer " + token}
        response = http.post("/admin/keys", headers=admin, json={"name": "studio-test", "role": "client"})
        response.raise_for_status()
        account = next(k["account_id"] for k in http.get("/admin/state", headers=admin).json()["keys"] if k["name"] == "studio-test")
        http.post(f"/admin/billing/{account}/adjustments", headers=admin,
                  json={"delta_seconds":1000, "request_id":"fixture-credit"}).raise_for_status()
        yield http, admin, {"Authorization":"Bearer "+response.json()["key"]}, legacy


@pytest.fixture
def api(fresh_api):
    http,admin,_,keys = fresh_api
    for name, key in zip(("a","b"), keys):
        instance = name * 16
        key["X-Node-Instance"] = instance
        response = http.post("/agent/heartbeat", headers=key, json=dict(
            name=name,instance=instance,capacity=0,busy=0,accepting=False,accounts=[]))
        assert response.status_code == 423
        pending, = http.get("/admin/state",headers=admin).json()["node_requests"]
        http.put(f"/admin/node-requests/{pending['id']}/approve",headers=admin).raise_for_status()
    return fresh_api
