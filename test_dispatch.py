from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from db import db
from hub import app
from test_hub import beat, fields


def test_empty_inventory_exception_uses_capacity_until_accounts_are_reported(api, monkeypatch):
    http, admin, client, (a, b) = api
    monkeypatch.setenv("HUB_ALLOW_EMPTY_ACCOUNTS", "a")
    def heartbeat(node, key, accounts):
        http.post("/agent/heartbeat", headers=key, json=dict(
            instance=node * 16, name=node, capacity=1, busy=0, accepting=True,
            accounts=accounts)).raise_for_status()
    heartbeat("a", a, [])
    heartbeat("b", b, [])
    for i in (1, 2):
        http.post("/api/v1/videos", headers=client, data=fields(i)).raise_for_status()
    assert http.post("/agent/claim", headers=a).json()["job_id"] == "job_1"
    http.post("/agent/begin/job_1", headers=a).raise_for_status()
    dispatch = dict(jobs=["job_2"])
    assert not http.post("/admin/dispatch", headers=admin, json=dispatch).json()["dispatched"]
    http.post("/agent/jobs/job_1/report", headers=a, json={
        "status":"downloaded", "delivery_state":"delivered"}).raise_for_status()
    heartbeat("a", a, [dict(id="1", name="账号", paused=False, remaining=0, limit=30)])
    assert not http.post("/admin/dispatch", headers=admin, json=dispatch).json()["dispatched"]
    heartbeat("a", a, [])
    assert http.post("/admin/dispatch", headers=admin, json=dispatch).json()["dispatched"] == {"job_2":"a"}


def test_switch_preserves_offers_work_and_reports_across_restart(api):
    http,admin,client,(a,b) = api
    beat(http,a,"a")
    beat(http,b,"b")
    switch = "/admin/auto-dispatch?enabled=false"
    assert http.put(switch,headers=client).status_code == 401
    assert http.get("/admin/state",headers=admin).json()["auto_dispatch"] is True
    http.post("/api/v1/videos",headers=client,data=fields()).raise_for_status()
    assert http.post("/agent/claim",headers=a).json()["job_id"] == "job_1"
    http.put(switch,headers=admin).raise_for_status()
    http.post("/api/v1/videos",headers=client,data=fields(2)).raise_for_status()
    with TestClient(app) as restarted:
        assert restarted.get("/admin/state",headers=admin).json()["auto_dispatch"] is False
        assert restarted.post("/agent/claim",headers=b).json()["job_id"] is None
        assert restarted.post("/agent/claim",headers=a).json()["job_id"] == "job_1"
        restarted.post("/agent/begin/job_1",headers=a).raise_for_status()
        beat(restarted,a,"a")
        assert restarted.get("/agent/work",headers=a).json()[0]["id"] == "job_1"
        restarted.post("/agent/jobs/job_1/report",headers=a,json={
            "status":"downloaded","delivery_state":"delivered"}).raise_for_status()
        assert restarted.get("/api/v1/videos/job_1",headers=client).json()["delivery_state"] == "delivered"
        restarted.put("/admin/auto-dispatch?enabled=true",headers=admin).raise_for_status()
        assert restarted.post("/agent/claim",headers=b).json()["job_id"] == "job_2"


def test_pinned_and_targeted_jobs_share_priority_and_batch_capacity(api):
    http,admin,client,(a,b) = api
    beat(http,a,"a")
    beat(http,b,"b")
    http.put("/admin/nodes/b/priority",headers=admin,json={"priority":90}).raise_for_status()
    for i in range(1,5):
        http.post("/api/v1/videos",headers=client,data=fields(i)).raise_for_status()
    assert http.post("/agent/claim",headers=a).json()["job_id"] is None
    http.put("/admin/jobs/job_1/target",headers=admin,json={"node":"a"}).raise_for_status()
    http.put("/admin/jobs/job_3/pin",headers=admin).raise_for_status()
    assert http.post("/agent/claim",headers=b).json()["job_id"] == "job_3"
    http.put("/admin/jobs/job_4/pin",headers=admin).raise_for_status()
    state = http.get("/admin/state?queue=true",headers=admin).json()
    assert [j["id"] for j in state["jobs"]][:2] == ["job_4","job_1"]
    assert http.post("/admin/dispatch",headers=b,json={"jobs":["job_4"]}).status_code == 401
    result = http.post("/admin/dispatch",headers=admin,json={"jobs":["job_1","job_4","job_4"]}).json()
    assert result["dispatched"] == {"job_4":"a"} and set(result["skipped"]) == {"job_1"}
    assert http.put("/admin/jobs/job_4/target",headers=admin,json={"node":"b"}).status_code == 409
    http.put("/admin/nodes/a/pause?paused=true",headers=admin).raise_for_status()
    assert http.post("/agent/begin/job_4",headers=a).status_code == 409
    result = http.post("/admin/dispatch",headers=admin,json={"jobs":["job_1"]}).json()
    assert not result["dispatched"]
    with TestClient(app) as restarted:
        settings = next(n for n in restarted.get("/admin/state",headers=admin).json()["nodes"] if n["id"]=="b")
        assert settings["priority"] == 90
        restarted.put("/admin/nodes/a/pause?paused=false",headers=admin).raise_for_status()
        restarted.put("/admin/auto-dispatch?enabled=false",headers=admin).raise_for_status()
        assert restarted.post("/admin/dispatch",headers=admin,json={"jobs":["job_1"]}).json()["dispatched"] == {"job_1":"a"}
        assert restarted.post("/agent/claim",headers=a).json()["job_id"] == "job_1"
        restarted.post("/agent/begin/job_1",headers=a).raise_for_status()


def test_manual_reservations_account_for_external_load_and_concurrent_retries(api):
    http,admin,client,(a,_) = api
    http.put("/admin/auto-dispatch?enabled=false",headers=admin).raise_for_status()
    body = dict(instance="a"*16,name="a",capacity=3,busy=1,accepting=True,
                accounts=[dict(id=str(i),name="账号",remaining=20,limit=20,paused=False) for i in range(8)])
    http.post("/agent/heartbeat",headers=a,json=body).raise_for_status()
    ids = [f"job_{i}" for i in range(1,5)]
    for i in range(1,5):
        http.post("/api/v1/videos",headers=client,data=fields(i)).raise_for_status()
    def dispatch(_):
        return http.post("/admin/dispatch",headers=admin,json={"jobs":ids}).json()["dispatched"]
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(dispatch,range(4)))
    assert sum(map(len,results)) == 2
    for jid in ids[:2]:
        assert http.post("/agent/claim",headers=a).json()["job_id"] == jid
        http.post("/agent/begin/"+jid,headers=a).raise_for_status()
        http.post("/agent/begin/"+jid,headers=a).raise_for_status()
        assert not dispatch(None)
    assert {item["id"] for item in http.get("/agent/work",headers=a).json()} == set(ids[:2])


def test_manual_dispatch_rechecks_availability_before_binding(api):
    http,admin,client,(a,_) = api
    beat(http,a,"a")
    http.post("/api/v1/videos",headers=client,data=fields()).raise_for_status()
    http.put("/admin/auto-dispatch?enabled=false",headers=admin).raise_for_status()
    def dispatch():
        return http.post("/admin/dispatch",headers=admin,json={"jobs":["job_1"]}).json()["dispatched"]
    assert dispatch() == {"job_1":"a"}
    assert http.post("/agent/claim",headers=a).json()["job_id"] == "job_1"
    with db(True) as c:
        c.execute("UPDATE nodes SET accounts='[]' WHERE id='a'")
    assert http.post("/agent/begin/job_1",headers=a).status_code == 409
    assert not dispatch()
    beat(http,a,"a")
    with db(True) as c:
        c.execute("UPDATE nodes SET seen=0 WHERE id='a'")
    assert not dispatch()
    beat(http,a,"a")
    assert dispatch() == {"job_1":"a"}
    assert http.post("/agent/claim",headers=a).json()["job_id"] == "job_1"
    with db(True) as c:
        c.execute("UPDATE jobs SET lease=0 WHERE id='job_1'")
    assert http.post("/agent/claim",headers=a).json()["job_id"] is None
    assert dispatch() == {"job_1":"a"}
