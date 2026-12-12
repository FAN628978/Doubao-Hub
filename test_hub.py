import base64
from pathlib import Path
from urllib.parse import urlsplit
import asyncio
import csv
from datetime import datetime
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from agent.agent import Agent
from db import db, digest, init
from hub import app
from seedance import TASKS


def submit_task(http, client, i=1, **options):
    body = {"model":"doubao-seedance-2-0-260128","duration":5,"content":[{"type":"text","text":"纸船"}],**options}
    return http.post(TASKS, headers={**client,"Idempotency-Key":f"test-{i}"}, json=body)


def upload_result(http, node, jid):
    fields = http.get("/agent/jobs/"+jid,headers=node).raise_for_status().json()["fields"]
    video = (Path(__file__).parent / "tests/fixtures/sample.mp4").read_bytes()
    return http.post(urlsplit(fields["result_push_url"]).path, headers={"X-Hub-Result-Token":fields["result_push_token"]},
                     files={"file":("result.mp4",video)}).raise_for_status()


def beat(http,key,n):
    r=http.post("/agent/heartbeat",headers=key,json={"instance":n*16,"name":n,"capacity":1,
        "busy":0,"accepting":True,"accounts":[dict(id="1",name="样例",paused=False,remaining=30,limit=30)]})
    assert r.is_success


def test_global_pool_marks_matching_doubao_ids_across_inventories(api):
    http, admin, _, (a, b) = api
    base = dict(name="同名", paused=False, remaining=30, limit=30)

    def report(key, node, accounts):
        http.post("/agent/heartbeat", headers=key, json=dict(instance=node*16, name=node,
            capacity=2, busy=0, accepting=True, accounts=accounts)).raise_for_status()

    def pool():
        nodes = http.get("/admin/state", headers=admin).json()["nodes"]
        return {a["id"]: a for n in nodes for a in n["accounts"]}

    report(a, "a", [dict(base, id="legacy", identity=digest("007")),
                    dict(base, id="unknown-a")])
    report(b, "b", [dict(base, id="new", doubao_id=" 007 ", paused=True),
                    dict(base, id="other", doubao_id="7"), dict(base, id="unknown-b")])
    rows = pool()
    assert {k for k, row in rows.items() if row["duplicate"]} == {"legacy", "new"}
    assert rows["legacy"]["doubao_id"] == rows["new"]["doubao_id"] == "007"
    assert all("identity" not in row for row in rows.values())
    report(b, "b", [dict(base, id="old-peer", identity=digest("007"))])
    assert all(pool()[k]["duplicate"] for k in ("legacy", "old-peer"))
    report(b, "b", [])
    assert not pool()["legacy"]["duplicate"]


def test_node_video_seconds_require_confirmed_video_delivery(api):
    http, admin, client, (a, b) = api
    beat(http, a, "a")
    beat(http, b, "b")

    def bind(i, duration, key, node):
        submit_task(http,client,i,duration=duration).raise_for_status()
        jid = f"job_{i}"
        http.put(f"/admin/jobs/{jid}/target", headers=admin, json={"node":node}).raise_for_status()
        assert http.post("/agent/claim", headers=key).json()["job_id"] == jid
        http.post(f"/agent/begin/{jid}", headers=key).raise_for_status()

    def report(i, key, status, delivery):
        http.post(f"/agent/jobs/job_{i}/report", headers=key, json={
            "status":status, "delivery_state":delivery}).raise_for_status()

    def seconds():
        nodes = http.get("/admin/state?offset=100", headers=admin).json()["nodes"]
        return {n["id"]: n["delivered_video_seconds"] for n in nodes}

    bind(1, 5, a, "a")
    bind(2, 5, b, "b")
    report(2, b, "failed", "delivered")
    for delivery in ("", "pending", "failed"):
        report(1, a, "downloaded", delivery)
        assert seconds() == {"a":0, "b":0}
    report(1, a, "downloaded", "delivered")
    assert seconds() == {"a":0,"b":0}
    upload_result(http,a,"job_1")
    upload_result(http,a,"job_1")
    bind(3, 5, a, "a")
    upload_result(http,a,"job_3")
    bind(4, 5, b, "b")
    upload_result(http,b,"job_4")
    report(1, a, "downloaded", "pending")
    assert seconds() == {"a":10, "b":5}

    # Recreate the pre-upgrade schema with a late pending report in its history.
    with db(True) as c:
        c.execute("DROP INDEX delivered_videos_by_node")
        c.execute("ALTER TABLE jobs DROP COLUMN video_delivered")
        c.execute("DROP INDEX delivered_video_dates")
        c.execute("ALTER TABLE jobs DROP COLUMN video_delivered_at")
        c.execute("UPDATE events SET t=100000 WHERE category='状态' AND message='downloaded / delivered'")
        c.execute("INSERT INTO events(t,category,subject,message) VALUES(200000,'状态','job_1','downloaded / delivered')")
    init()
    init()
    assert seconds() == {"a":10, "b":5}
    result = http.get("/admin/video-durations?day=1970-01-02", headers=admin).json()
    assert result["seconds"] == 15 and result["count"] == 3
    assert all(row["video_delivered_at"] == 100000 for row in result["rows"])


def test_daily_video_export_includes_all_pages_and_uses_beijing_midnight(api, monkeypatch):
    http, admin, client, _ = api
    midnight = int(datetime.fromisoformat("2026-12-11T00:00:00+08:00").timestamp())
    title = '=示例,"视频"\n第二行'
    with db(True) as c:
        c.executemany("""INSERT INTO jobs(id,idem,fp,fields,node,title,duration,video_delivered,video_delivered_at)
                         VALUES(?,?,'','{}',?,?,4,1,?)""",
                      [(f"job_{i}",str(i),"a" if i<102 else "b",title,midnight+i-1) for i in range(103)]
                      + [("tomorrow","next","a","",midnight+86400),("unknown","old","b","",None)])
        c.execute("""INSERT INTO jobs(id,idem,fp,fields,node,duration,video_delivered,video_delivered_at)
                     VALUES('pending','pending','','{}','b',8,0,?)""", (midnight,))
    url = "/admin/video-durations?day=2026-12-11"
    assert http.get(url+"&format=csv",headers=client).status_code == 401
    report = http.get(url,headers=admin).json()
    assert (report["count"],report["seconds"],len(report["rows"])) == (102,408,100)
    last = http.get(url+"&offset=100",headers=admin).json()["rows"]
    assert [r["id"] for r in last] == ["job_2","job_1"]
    response = http.get(url+"&format=csv&offset=100&node=a",headers=admin)
    assert "text/csv" in response.headers["content-type"]
    assert response.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert len(rows) == 102
    assert rows[-1] == ["2026-12-11 00:00:00","a","a","job_1","'"+title,"4"]
    assert sum(int(r[-1]) for r in rows[1:]) == 404
    assert http.get(url.replace("12-11","12-10"),headers=admin).json()["count"] == 1
    assert http.get(url.replace("12-11","12-12"),headers=admin).json()["count"] == 1

    for now, day, expected in [(midnight-1, "2026-12-10", {"a":4,"b":0}),
                               (midnight, "2026-12-11", {"a":404,"b":4}),
                               (midnight+86400, "2026-12-12", {"a":4,"b":0})]:
        monkeypatch.setattr(time, "time", lambda: now)
        state = http.get("/admin/state?offset=100", headers=admin).json()
        assert state["report_day"] == day
        assert {n["id"]: n["today_delivered_video_seconds"] for n in state["nodes"]} == expected
        for node, seconds in expected.items():
            report = http.get("/admin/video-durations", headers=admin, params={"day":day,"node":node}).json()
            assert report["seconds"] == seconds


def test_concurrent_idempotency_and_access(api):
    http,admin,client,agents=api
    with ThreadPoolExecutor(8) as ex:
        rows=list(ex.map(lambda _:submit_task(http,client), range(12)))
    ids = {r.raise_for_status().json()["id"] for r in rows}
    assert len(ids)==1
    tid, = ids
    assert submit_task(http,client,duration=6).status_code==409
    assert http.get("/admin/state",headers=agents[0]).status_code==401
    state=http.get("/admin/state",headers=admin).json()
    assert state["counts"]=={"queued":1} and "result_push_token" not in json.dumps(state)
    assert http.get("/agent/jobs/"+state["jobs"][0]["id"],headers=agents[0]).status_code==404
    http.delete(TASKS+"/"+tid,headers=client).raise_for_status()
    assert http.get(TASKS+"/"+tid,headers=client).json()["status"]=="cancelled"


def test_lease_pause_offline_and_restart(api):
    http,admin,client,(a,b)=api
    beat(http,a,"a"); beat(http,b,"b")
    submit_task(http,client)
    claim=lambda k:http.post("/agent/claim",headers=k).json()["job_id"]
    assert claim(a)=="job_1"
    http.put("/admin/nodes/a/pause?paused=true",headers=admin)
    assert http.post("/agent/begin/job_1",headers=a).status_code==409
    assert claim(b)=="job_1"
    with db(True) as c:
        c.execute("UPDATE jobs SET lease=0")
    assert http.post("/agent/begin/job_1",headers=b).status_code==409
    assert claim(b)=="job_1"
    assert http.post("/agent/begin/job_1",headers=b).is_success
    http.put("/admin/nodes/a/pause?paused=false",headers=admin)
    with db(True) as c:
        c.execute("UPDATE nodes SET seen=0 WHERE id='b'")
    assert claim(a) is None
    assert http.get("/agent/jobs/job_1",headers=a).status_code==404
    with TestClient(app) as restarted:
        beat(restarted,b,"b")
        assert restarted.get("/agent/work",headers=b).json()[0]["id"]=="job_1"
    assert http.post("/agent/jobs/job_1/report",headers=a,json={"status":"downloaded"}).status_code==404


class Manager:
    def __init__(self):
        self.jobs={}
        self.created=0
        self.images=0
        self.actions=[]
        self.pushes=0

    def __call__(self,r):
        path=r.url.path
        routes={"/api/accounts":[{"id":"acc_1","name":"本机账号","paused":False,
                "quota":{"remaining_seconds":30,"daily_limit_seconds":30}}],
                "/api/settings/processing-limit":{"processing_limit":1,"active_processing":0},
                "/api/settings/task-acceptance":{"accepting_tasks":True},
                "/api/stats":{"processing_running":0,"pending":0}}
        if path in routes:
            return httpx.Response(200,json=routes[path])
        if path=="/api/v1/videos":
            from email.parser import BytesParser
            body=BytesParser().parsebytes(("Content-Type: "+r.headers["content-type"]+"\r\n\r\n").encode()+r.content)
            if body.is_multipart():
                parts=body.get_payload()
                form={p.get_param("name",header="content-disposition"):p.get_payload(decode=True).decode()
                      for p in parts if not p.get_filename()}
                self.images+=sum(bool(p.get_filename()) for p in parts)
            else:
                from urllib.parse import parse_qsl
                form=dict(parse_qsl(r.content.decode()))
            assert "account_id" not in form and "X-Operator-Action" not in r.headers
            jid=form["job_id"]
            self.created+=1
            self.jobs[jid]={"id":jid,"status":"queued","web":{"idempotency_key":form["idempotency_key"],
                "result_push_url":form["result_push_url"],"submit_mode":"auto","delivery_state":"pending"}}
            return httpx.Response(202,json={"job_id":jid})
        jid=path.split("/")[5] if path.startswith("/api/v1/videos/generations/") else ""
        if jid not in self.jobs:
            return httpx.Response(404,json={})
        j=self.jobs[jid]
        if r.method=="POST":
            action=path.split("/")[-1]
            self.actions.append(action)
            if action=="push-result":
                self.pushes+=1
                j["web"].update(delivery_state="delivered",result_pushed_at="done",delivery_attempts=2)
            if action=="cancel":
                j["status"]="stopped"
        return httpx.Response(200,json=j)


async def connect_agent(http,admin,agent,key):
    key["X-Node-Instance"] = agent.instance
    try:
        await agent.heartbeat()
    except httpx.HTTPStatusError as exc:
        assert exc.response.status_code == 423
    else:
        raise AssertionError("Expected first connection to require approval")
    pending, = http.get("/admin/state",headers=admin).json()["node_requests"]
    http.put(f"/admin/node-requests/{pending['id']}/approve",headers=admin).raise_for_status()
    await agent.heartbeat()


def test_two_real_agent_loops_against_simulated_managers(fresh_api,tmp_path):
    http,admin,client,keys=fresh_api
    async def run():
        from contextlib import AsyncExitStack
        async with AsyncExitStack() as stack:
            managers,agents=[],[]
            for i,k in enumerate(keys):
                h=await stack.enter_async_context(httpx.AsyncClient(base_url="http://hub",transport=httpx.ASGITransport(app=app),headers=k))
                m=Manager(); managers.append(m)
                local=await stack.enter_async_context(httpx.AsyncClient(base_url="http://local",transport=httpx.MockTransport(m)))
                a=Agent(h,local,tmp_path/f"{i}.sqlite3",str(i)); agents.append(a)
                await connect_agent(http,admin,a,k)
            img=io.BytesIO(); Image.new("RGB",(128,128)).save(img,format="PNG")
            for i in (1,2):
                source = "data:image/png;base64,"+base64.b64encode(img.getvalue()).decode()
                submit_task(http,client,i,content=[{"type":"image_url","image_url":{"url":source},
                                                  "role":"reference_image"}]).raise_for_status()
            deadline = time.monotonic()+6
            while time.monotonic()<deadline:
                with db() as c:
                    if c.execute("SELECT count(*) FROM assets").fetchone()[0]==2:
                        break
                await asyncio.sleep(.05)
            async def tick():
                for a in agents:
                    await a.tick()
                    await asyncio.gather(*a.tasks.values())
            await tick()
            assert [m.created for m in managers]==[1,1]
            assert [m.images for m in managers]==[1,1]
            # Restart using the on-disk journal; recover the same local job after a lost acknowledgement.
            first=agents[0]
            first.put("submit:job_1","sending")
            agents[0]=Agent(first.hub,first.local,tmp_path/"0.sqlite3","0")
            await tick()
            assert managers[0].created==1
            del managers[1].jobs["job_2"]
            await tick()
            state=http.get("/admin/state",headers=admin).json()
            assert next(j for j in state["jobs"] if j["id"]=="job_2")["snapshot"]["error_code"]=="LOCAL_JOB_UNCONFIRMED"
            assert managers[1].created==1
            managers[1].jobs["job_2"]={"status":"queued","web":{"idempotency_key":agents[1].get("idem:job_2")}}
            async def cancel():
                return await asyncio.to_thread(http.post,"/admin/jobs/job_2/cancel",headers=admin)
            pending=asyncio.create_task(cancel())
            await asyncio.sleep(.12)
            await tick()
            assert (await pending).is_success and managers[1].actions==["cancel"]
            j=managers[0].jobs["job_1"]
            j["status"]="downloaded"
            j["web"].update(delivery_state="failed",delivery_attempts=1)
            await tick(); await tick()
            assert managers[0].created==1 and managers[0].pushes==1
            assert http.get(TASKS+"/cgt-1",headers=client).json()["status"]=="running"
            upload_result(http,keys[0],"job_1")
            assert http.get(TASKS+"/cgt-1",headers=client).json()["status"]=="succeeded"
            assert http.get("/agent/work",headers=keys[0]).json()==[]
    asyncio.run(run())

