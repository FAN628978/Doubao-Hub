import asyncio
import httpx
import pytest
from test_hub import fields
from db import db
from hub import app


@pytest.mark.parametrize('token', [None, 'p' * 32])
def test_keyless_node_and_original_admin_boundary(api,monkeypatch,token):
    http,admin,client,_=api
    monkeypatch.setenv("HUB_NODE_NETWORKS","127.0.0.1/32")
    data=fields()
    if token:
        data["result_push_token"] = token
    else:
        data.pop("result_push_token")
    data["result_push_url"] += "?h3_execution=2"
    data["idempotency_key"] += "_r2"
    jid=http.post("/api/v1/videos",headers=client,data=data).raise_for_status().json()["job_id"]
    async def run():
        async with httpx.AsyncClient(base_url="http://hub",transport=httpx.ASGITransport(app=app,client=("127.0.0.1",42))) as h:
            assert (await h.get("/agent/connection-test")).is_success
            assert (await h.get("/admin/state")).status_code==401
            assert (await h.get("/agent/connection-test",headers={"X-Forwarded-For":"127.0.0.1"})).status_code==403
            body=dict(instance="a"*32,name="PC",capacity=1,busy=0,accepting=True,accounts=[dict(id="a",name="a",paused=False,remaining=30,limit=30)])
            h.headers["X-Node-Instance"]=body["instance"]
            assert (await h.post("/agent/heartbeat",json=body)).status_code == 423
            assert (await h.post("/agent/heartbeat",json=body)).status_code == 423
            state = http.get("/admin/state",headers=admin).json()
            pending, = state["node_requests"]
            assert all(k["name"] != pending["node"] for k in state["keys"])
            assert pending["name"] == "PC" and pending["node"] not in {n["id"] for n in state["nodes"]}
            assert not (await h.post("/agent/claim")).is_success
            path = f"/admin/node-requests/{pending['id']}/approve"
            assert http.put(path,headers=client).status_code == 401
            http.put(path,headers=admin).raise_for_status()
            assert http.put(path,headers=admin).status_code == 404
            assert http.post("/admin/keys", headers=admin, json={"role":"agent","name":pending["node"]}).status_code == 422
            (await h.post("/agent/heartbeat",json=body)).raise_for_status()
            assert (await h.post("/agent/claim")).json()["job_id"]==jid
            (await h.post("/agent/begin/"+jid)).raise_for_status()
            f=(await h.get("/agent/jobs/"+jid)).json()["fields"]
            assert f["result_push_url"].endswith("/1?h3_execution=2") and f.get("result_push_token") == token
            h.headers["X-Node-Instance"]="b"*32
            assert (await h.post("/agent/heartbeat",json=body)).status_code==409
            second = {**body,"instance":"b"*32,"name":"第二台电脑"}
            assert (await h.post("/agent/heartbeat",json=second)).status_code == 423
            pending, = http.get("/admin/state",headers=admin).json()["node_requests"]
            http.put(f"/admin/node-requests/{pending['id']}/reject",headers=admin).raise_for_status()
            assert not http.get("/admin/state",headers=admin).json()["node_requests"]
            assert (await h.post("/agent/heartbeat",json=second)).status_code == 423
            assert not (await h.get("/agent/jobs/"+jid)).is_success
            again, = http.get("/admin/state",headers=admin).json()["node_requests"]
            assert again["id"] != pending["id"] and again["node"] == pending["node"]
    asyncio.run(run())


def test_delete_node_keeps_history_and_releases_offer(api):
    from test_hub import beat

    http,admin,client,(a,b) = api
    beat(http,a,"a")
    beat(http,b,"b")
    path = "/admin/nodes/a"
    assert http.delete(path,headers=client).status_code == 401
    with db(True) as c:
        c.execute("INSERT INTO callback_routes VALUES (?,?)", ("a","https://legacy.example"))
    assert http.post("/api/v1/videos",headers=client,data=fields()).is_success
    assert http.post("/agent/claim",headers=a).json()["job_id"] == "job_1"
    assert http.post("/agent/begin/job_1",headers=a).is_success
    report = "/agent/jobs/job_1/report"
    assert http.post(report,headers=a,json={"status":"downloaded","delivery_state":"pending"}).is_success
    assert http.delete(path,headers=admin).status_code == 409
    assert http.post(report,headers=a,json={"status":"downloaded","delivery_state":"delivered"}).is_success
    with db(True) as c:
        cid = c.execute("INSERT INTO commands(job,action) VALUES('job_1','recall')").lastrowid
    assert http.delete(path,headers=admin).status_code == 409
    assert http.post("/agent/jobs/job_1/command",headers=a).json()["id"] == cid
    assert http.delete(path,headers=admin).status_code == 409
    assert http.post(f"/agent/commands/{cid}/result",headers=a,json={"code":200,"detail":"ok"}).is_success

    assert http.put("/admin/nodes/b/pause?paused=true",headers=admin).is_success
    assert http.post("/api/v1/videos",headers=client,data=fields(2)).is_success
    assert http.post("/agent/claim",headers=a).json()["job_id"] == "job_2"
    assert http.delete(path,headers=admin).is_success
    with db() as c:
        assert not c.execute("SELECT 1 FROM callback_routes WHERE node='a'").fetchone()
    state = http.get("/admin/state",headers=admin).json()
    assert [n["id"] for n in state["nodes"]] == ["b"]
    assert all(k["name"] != "a" for k in state["keys"])
    assert {j["id"]:j["node"] for j in state["jobs"]} == {"job_1":"a","job_2":None}
    assert http.get("/api/v1/videos/job_1",headers=client).json()["delivery_state"] == "delivered"
    assert http.post("/api/v1/videos/generations/job_1/recall",headers=client).status_code == 409
    assert http.post("/agent/claim",headers=a).status_code == 401
    assert http.delete(path,headers=admin).status_code == 404
    assert http.put("/admin/nodes/b/pause?paused=false",headers=admin).is_success
    assert http.post("/agent/claim",headers=b).json()["job_id"] == "job_2"


def test_deleted_keyless_instance_stays_deleted(api,monkeypatch):
    from fastapi.testclient import TestClient

    http,admin,_,_ = api
    monkeypatch.setenv("HUB_NODE_NETWORKS","127.0.0.1/32")
    instance = "c"*32
    body = dict(instance=instance,name="工作电脑",capacity=1,busy=0,accepting=True,accounts=[])
    headers = {"X-Node-Instance":instance}
    with TestClient(app,client=("127.0.0.1",42)) as node:
        assert node.post("/agent/heartbeat",headers=headers,json=body).status_code == 423
        pending, = http.get("/admin/state",headers=admin).json()["node_requests"]
        http.put(f"/admin/node-requests/{pending['id']}/approve",headers=admin).raise_for_status()
        assert node.post("/agent/heartbeat",headers=headers,json=body).is_success
        assert http.delete("/admin/nodes/"+pending["node"],headers=admin).is_success
    with TestClient(app,client=("127.0.0.1",42)) as restarted:
        assert restarted.post("/agent/heartbeat",headers=headers,json=body).status_code == 410
        assert restarted.get("/agent/work",headers=headers).status_code == 410
        assert all(n["id"] != pending["node"] for n in restarted.get("/admin/state",headers=admin).json()["nodes"])
        old_id = pending["node"]
        def reapply():
            return restarted.post("/agent/reapply",headers=headers,json={"name":"工作电脑"})
        assert reapply().json() == {"state":"pending_approval"}
        assert reapply().json() == {"state":"pending_approval"}
        assert restarted.post("/agent/heartbeat",headers=headers,json=body).status_code == 423
        assert restarted.post("/agent/claim",headers=headers).status_code == 423
        pending, = http.get("/admin/state",headers=admin).json()["node_requests"]
        assert pending["reapply"] and pending["node"] != old_id
        http.put(f"/admin/node-requests/{pending['id']}/approve",headers=admin).raise_for_status()
        assert reapply().json() == {"state":"approved"}
        assert restarted.post("/agent/heartbeat",headers=headers,json=body).is_success
        with db() as c:
            assert c.execute("SELECT deleted FROM nodes WHERE id=?", (old_id,)).fetchone()[0] == 1
        live_ids = {n["id"] for n in http.get("/admin/state",headers=admin).json()["nodes"]}
        assert pending["node"] in live_ids and old_id not in live_ids
        http.delete("/admin/nodes/"+pending["node"],headers=admin).raise_for_status()
        reapply().raise_for_status()
        pending, = http.get("/admin/state",headers=admin).json()["node_requests"]
        http.put(f"/admin/node-requests/{pending['id']}/reject",headers=admin).raise_for_status()
        assert restarted.post("/agent/heartbeat",headers=headers,json=body).status_code == 410
        assert reapply().json() == {"state":"pending_approval"}
        assert restarted.post("/agent/heartbeat",headers=headers,json=body).status_code == 423
        again, = http.get("/admin/state",headers=admin).json()["node_requests"]
        assert again["reapply"] and again["id"] != pending["id"]


def test_keyed_first_connection_requires_approval_after_restart(fresh_api):
    from fastapi.testclient import TestClient

    http,admin,_,(key,_) = fresh_api
    instance = "1"*32
    headers = {**key,"X-Node-Instance":instance}
    body = dict(instance=instance,name="新电脑",capacity=1,busy=0,accepting=True,accounts=[])
    assert http.post("/agent/heartbeat",headers=headers,json=body).status_code == 423
    assert http.get("/agent/work",headers=headers).status_code == 403
    with db() as c:
        assert not c.execute("SELECT 1 FROM nodes WHERE id='a'").fetchone()
    with TestClient(app) as restarted:
        pending, = restarted.get("/admin/state",headers=admin).json()["node_requests"]
        path = f"/admin/node-requests/{pending['id']}/approve"
        assert restarted.put(path,headers=headers).status_code == 401
        restarted.put(path,headers=admin).raise_for_status()
        assert restarted.get("/agent/work",headers=key).status_code == 403
        other = {**key,"X-Node-Instance":"2"*32}
        assert restarted.get("/agent/work",headers=other).status_code == 403
        assert restarted.post("/agent/heartbeat",headers=other,json={**body,"instance":"2"*32}).status_code == 409
        restarted.post("/agent/heartbeat",headers=headers,json=body).raise_for_status()
        state = restarted.get("/admin/state",headers=admin).json()
        assert not state["node_requests"]
        assert [(n["name"],n["online"]) for n in state["nodes"]] == [("新电脑",True)]

def test_public_nodes_require_the_approved_installation_credential(fresh_api):
    from fastapi.testclient import TestClient

    admin_http, admin, _, _ = fresh_api
    path = "/public-node/v1/agent"
    instance = "c" * 32
    headers = {"X-Node-Instance":instance,"X-Node-Credential":"f"*64}
    body = dict(instance=instance,name="public-test",capacity=1,busy=0,accepting=True,accounts=[])
    with TestClient(app,client=("127.0.0.1",443)) as h:
        assert h.get(path+"/connection-test").status_code == 200
        assert h.post(path+"/heartbeat",headers={"X-Node-Instance":instance},json=body).status_code == 401
        assert h.post(path+"/heartbeat",headers=headers,json=body).status_code == 423
        assert h.post(path+"/claim",headers=headers).status_code == 409
        pending, = admin_http.get("/admin/state",headers=admin).json()["node_requests"]
        old_path = f"/admin/node-requests/{pending['id']}"
        admin_http.put(old_path+"/reject",headers=admin).raise_for_status()
        for _ in range(2):
            assert h.post(path+"/heartbeat",headers=headers,json=body).status_code == 423
        again, = admin_http.get("/admin/state",headers=admin).json()["node_requests"]
        assert again["id"] != pending["id"] and again["node"] == pending["node"]
        assert admin_http.put(old_path+"/approve",headers=admin).status_code == 404
        assert h.post(path+"/claim",headers=headers).status_code == 409
        pending = again
        admin_http.put(f"/admin/node-requests/{pending['id']}/approve",headers=admin).raise_for_status()
        assert h.post(path+"/heartbeat",headers=headers,json=body).status_code == 200
        assert h.get(path+"/work",headers=headers).json() == []
        assert h.get(path+"/work",headers={**headers,"X-Node-Credential":"e"*64}).status_code == 409
        assert h.get("/agent/work",headers={"X-Node-Instance":instance}).status_code == 409
        assert h.get(path+"/work",headers={**headers,**admin}).status_code == 403
        admin_http.delete("/admin/nodes/"+pending["node"],headers=admin).raise_for_status()
        assert h.get(path+"/work",headers=headers).status_code == 410
        assert h.post(path+"/reapply",headers=headers,json={"name":"public-test"}).json()["state"] == "pending_approval"

def test_node_names_reserved_through_approval_and_rename(fresh_api):
    from concurrent.futures import ThreadPoolExecutor

    http, admin, _, keys = fresh_api
    def beat(index, name):
        instance = str(index + 1) * 32
        return http.post("/agent/heartbeat", headers={**keys[index], "X-Node-Instance": instance},
                         json=dict(instance=instance, name=name, capacity=0, busy=0, accepting=False, accounts=[]))

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(beat, (0, 1), (" LIHAN ", "ｌｉｈａｎ")))
    codes = [r.status_code for r in attempts]
    assert sorted(codes) == [409, 423]
    owner = codes.index(423)
    other = 1 - owner
    assert attempts[other].headers["X-Hub-Error"] == "node-name-in-use"
    def requests():
        return http.get("/admin/state", headers=admin).json()["node_requests"]
    first, = requests()
    assert first["name"] == first["name"].strip()
    assert beat(owner, "LIHAN").status_code == 423
    if first["name"] != "LIHAN":
        assert http.put(f"/admin/node-requests/{first['id']}/approve", headers=admin).status_code == 404
    first, = requests()
    assert beat(other, "HUAWEI").status_code == 423
    assert beat(other, "lihan").status_code == 409
    http.put(f"/admin/node-requests/{first['id']}/approve", headers=admin).raise_for_status()
    assert beat(owner, "lihan").is_success
    assert beat(owner, "HUAWEI").status_code == 409
    assert beat(owner, "工作电脑").is_success
    assert beat(other, "LIHAN").status_code == 423
    pending, = requests()
    assert pending["name"] == "LIHAN"
