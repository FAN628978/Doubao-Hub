import asyncio
import csv
from datetime import date, datetime, timedelta, timezone
import io
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
import unicodedata
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field
from starlette.datastructures import Headers

import task_queue
import admin_media
from task_inspection import sanitize
import platform_admin
import model_catalog
import gateway
import billing
import seedance
from db import db, digest, event, init, issue

ROOT = Path(__file__).resolve().parent
TTL = 45


@asynccontextmanager
async def lifespan(app):
    init()
    async with seedance.notification_worker():
        yield


app = FastAPI(title="豆包调度中心", version="1.0", lifespan=lifespan, docs_url=None, redoc_url=None)


app.include_router(seedance.router)


class SubmissionSizeLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        path = scope["path"].rstrip("/")
        if path == "/platform/v1/assets":
            limit = seedance.input_media.MAX_AV + 1024 * 1024
        elif path == seedance.TASKS:
            limit = seedance.input_media.MAX_TOTAL * 4 // 3 + 1024 * 1024
        elif path.startswith("/worker/results/"):
            limit = seedance.MAX_VIDEO + 1024 * 1024
        else:
            return await self.app(scope, receive, send)
        length = Headers(scope=scope).get("content-length","0")
        if not length.isdecimal() or len(length)>12 or int(length)>limit:
            response = seedance.error_response(413, "请求体过大") if path.startswith("/api/v3/") else Response(status_code=413)
            return await response(scope,receive,send)
        total = 0

        async def bounded():
            nonlocal total
            packet = await receive()
            total += len(packet.get("body",b""))
            if total > limit:
                raise HTTPException(413,"请求体过大")
            return packet
        await self.app(scope,bounded,send)


app.add_middleware(SubmissionSizeLimit)
app.add_middleware(gateway.CallLog)


key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def node_peer(request):
    # Only trust the direct transport peer, never a forwarded address or browser request.
    if not request.client or any(k in request.headers for k in
            ("origin","sec-fetch-site","forwarded","via","cf-connecting-ip","x-real-ip")) or any(
            k.startswith("x-forwarded-") for k in request.headers):
        return False
    try:
        peer = ipaddress.ip_address(request.client.host)
        return any(peer in ipaddress.ip_network(net.strip(),strict=False) for net in
                   os.getenv("HUB_NODE_NETWORKS","127.0.0.1/32,::1/128").split(",") if net.strip())
    except ValueError:
        return False


class PublicNodeIngress:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/public-node/v1/agent/"):
            path = scope["path"].removeprefix("/public-node/v1")
            scope = {**scope, "path": path, "raw_path": path.encode("utf-8"), "public_node": True}
        await self.app(scope, receive, send)


app.add_middleware(PublicNodeIngress)


def node_instance(request):
    instance = request.headers.get("X-Node-Instance", "")
    if not request.scope.get("public_node"):
        return instance
    if not node_peer(request):
        raise HTTPException(403, "公网节点请求必须来自专用入口")
    credential = request.headers.get("X-Node-Credential", "")
    if not re.fullmatch(r"[0-9a-f]{64}", credential):
        raise HTTPException(401, "请更新管理器后申请公网接入")
    if not re.fullmatch(r"[0-9a-f]{32}", instance):
        raise HTTPException(422, "节点实例编号无效")
    # Keep public enrollment separate from every existing private node.
    return "public-" + digest(instance + ":" + credential)


def agent(request: Request, x_api_key: str | None = Depends(key_header)):
    if request.scope.get("public_node") and (x_api_key
            or "authorization" in request.headers or not node_peer(request)):
        raise HTTPException(403, "此入口仅允许节点接入")
    x_api_key = x_api_key or ""
    if not x_api_key and node_peer(request):
        instance = request.headers.get("X-Node-Instance","")
        if not re.fullmatch(r"[0-9a-f]{32}", instance):
            raise HTTPException(422, "缺少节点实例编号")
        instance = node_instance(request)
        with db() as c:
            n = c.execute("SELECT id,deleted FROM nodes WHERE instance=? ORDER BY deleted LIMIT 1", (instance,)).fetchone()
            if n and n["deleted"]:
                pending = c.execute("SELECT rejected FROM node_requests WHERE instance=?", (instance,)).fetchone()
                if pending and not pending["rejected"]:
                    raise HTTPException(423, "重新接入申请等待管理员审批")
        if n:
            if n["deleted"]:
                raise HTTPException(410, "该电脑节点已删除")
            return n["id"]
        if request.url.path == "/agent/heartbeat":
            return "pc-" + digest(instance)[:32]
        raise HTTPException(409, "请先发送节点注册心跳")
    with db() as c:
        key = c.execute("SELECT name FROM keys WHERE hash=? AND role=?",
                        (digest(x_api_key), "agent")).fetchone()
    if not key:
        raise HTTPException(401, "密钥无效")
    if request.url.path != "/agent/heartbeat":
        with db() as c:
            bound = c.execute("SELECT instance FROM nodes WHERE id=? AND deleted=0", (key["name"],)).fetchone()
        if not bound or not bound["instance"] or bound["instance"] != request.headers.get("X-Node-Instance"):
            raise HTTPException(403, "请使用已审批的安装实例连接")
    return key["name"]


def admin(request: Request):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token:
        with db() as c:
            if c.execute("SELECT 1 FROM keys WHERE hash=? AND role='admin' AND name='standalone'",
                         (digest(token),)).fetchone():
                return
    raise HTTPException(401, "请输入有效的调度中心管理员密钥")


app.include_router(platform_admin.router, dependencies=[Depends(admin)])


@app.get("/admin/platform/tasks/{task_id}/video")
def admin_video(task_id: str, request: Request, purpose: Literal["play", "download"] = "play",
                expires: int = 0, signature: str | None = None):
    admin_media.authorize(request, admin, task_id, "video", purpose, expires, signature)
    return admin_media.video(task_id, purpose, request.headers.get("range"))


@app.get("/admin/platform/tasks/{task_id}/assets/{seq}")
def admin_asset(task_id: str, seq: int, request: Request, purpose: Literal["play", "download"] = "play",
                expires: int = 0, signature: str | None = None):
    admin_media.authorize(request, admin, task_id, f"assets/{seq}", purpose, expires, signature)
    return admin_media.asset(task_id, seq, purpose, request.headers.get("range"))


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(ROOT / "index.html")


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.get("/docs", include_in_schema=False)
def docs():
    return FileResponse(ROOT / "API.md", media_type="text/plain; charset=utf-8")


@app.get("/download/windows-agent.zip", include_in_schema=False)
def download_agent():
    package = io.BytesIO()
    with zipfile.ZipFile(package,"w",zipfile.ZIP_DEFLATED) as archive:
        for name in ("agent.py","requirements.txt","install.ps1","start.ps1","ark_worker.py","ark-worker.example.json"):
            archive.write(ROOT/"agent"/name,name)
        archive.write(ROOT/"README.md","README.md")
    return Response(package.getvalue(),media_type="application/zip",
                    headers={"Content-Disposition":"attachment; filename=Doubao-Hub-Agent-Windows.zip"})


@app.get("/deployment", include_in_schema=False)
def deployment():
    return FileResponse(ROOT/"README.md",media_type="text/plain; charset=utf-8")


@app.get("/agent/connection-test")
def connection_test(request: Request):
    if not node_peer(request):
        raise HTTPException(403, "节点来源不在允许的服务网络内")
    return {"ok":True}


@app.get("/health")
def health():
    with db() as c:
        c.execute("SELECT 1 FROM nodes LIMIT 1")
    return {"ok": True, "service": "doubao-hub"}


class ReapplyInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)


def checked_node_name(c, instance, name):
    name = name.strip()
    if not name:
        raise HTTPException(422, "请填写电脑名称")
    # Registration, review and heartbeats all hold the same SQLite write lock.
    other_names = c.execute("""SELECT name FROM nodes WHERE deleted=0 AND instance!='' AND instance!=?
                               UNION ALL SELECT name FROM node_requests WHERE rejected=0 AND instance!=?""",
                            (instance, instance))
    def folded(value):
        return unicodedata.normalize("NFKC", value).strip().casefold()
    wanted = folded(name)
    if any(folded(row["name"]) == wanted for row in other_names):
        raise HTTPException(409, "电脑名称已被使用，请在管理工具中更换名称后重新连接",
                            headers={"X-Hub-Error": "node-name-in-use"})
    return name


def queue_node_request(c, node, instance, name, message):
    # A new ID keeps a stale review action from deciding a renamed or renewed request.
    c.execute("DELETE FROM node_requests WHERE instance=?", (instance,))
    if instance.startswith("public-") and c.execute(
        "SELECT count(*) FROM node_requests WHERE instance LIKE 'public-%' AND rejected=0"
    ).fetchone()[0] >= 1000:
        raise HTTPException(429, "待审批申请已满")
    c.execute("INSERT INTO node_requests(node,instance,name,requested) VALUES(?,?,?,?)",
              (node, instance, name, int(time.time())))
    event(c, "节点", node, message)


@app.post("/agent/reapply")
def reapply(payload: ReapplyInput, request: Request):
    if not node_peer(request):
        raise HTTPException(403, "节点来源不在允许的服务网络内")
    instance = request.headers.get("X-Node-Instance", "")
    if not re.fullmatch(r"[0-9a-f]{32}", instance):
        raise HTTPException(422, "缺少节点实例编号")
    instance = node_instance(request)
    with db(True) as c:
        old = c.execute("SELECT id,deleted FROM nodes WHERE instance=? ORDER BY deleted LIMIT 1",
                        (instance,)).fetchone()
        if not old:
            raise HTTPException(409, "新安装实例请使用首次连接")
        if not old["deleted"]:
            return {"state": "approved"}
        name = checked_node_name(c, instance, payload.name)
        req = c.execute("SELECT node,name,rejected FROM node_requests WHERE instance=?", (instance,)).fetchone()
        if req is None or req["rejected"]:
            node = "pc-" + secrets.token_hex(16)
            queue_node_request(c, node, instance, name, "重新申请接入，原节点 " + old["id"])
        elif req["name"] != name:
            queue_node_request(c, req["node"], instance, name, "电脑已更名，等待审批")
        return {"state": "pending_approval"}


def job(c, jid, node=None):
    j = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if not j or (node is not None and (j["node"] != node or j["phase"] != "bound"
            or not c.execute("SELECT 1 FROM seedance_tasks WHERE job=?", (jid,)).fetchone())):
        raise HTTPException(404, "任务不存在")
    return j


class Account(BaseModel):
    identity: str = Field("", pattern=r"^(?:[a-f0-9]{64})?$")
    doubao_id: str = Field("", max_length=256)
    id: str = Field(max_length=100)
    name: str = Field(max_length=160)
    paused: bool
    remaining: int = Field(ge=0)
    limit: int = Field(ge=0)


class Heartbeat(BaseModel):
    instance: str = Field(min_length=16, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    capacity: int = Field(ge=0, le=10000)
    busy: int = Field(ge=0)
    accepting: bool
    accounts: list[Account] = Field(max_length=5000)
    models: list[model_catalog.ModelProfile] | None = Field(None, max_length=128)


@app.post("/agent/heartbeat")
def heartbeat(h: Heartbeat, request: Request, node: str = Depends(agent)):
    with db(True) as c:
        n = c.execute("SELECT * FROM nodes WHERE id=?", (node,)).fetchone()
        if n and n["deleted"]:
            raise HTTPException(410, "该电脑节点已删除")
        if not request.headers.get("X-Node-Instance"):
            raise HTTPException(422, "缺少节点实例编号，请更新 Agent")
        if h.instance != request.headers.get("X-Node-Instance"):
            raise HTTPException(409, "心跳和节点实例编号不一致")
        instance = node_instance(request)
        if n and n["instance"] and n["instance"] != instance:
            raise HTTPException(409, "节点编号已绑定其他安装实例")
        name = checked_node_name(c, instance, h.name)
        if not n or not n["instance"]:
            if c.execute("SELECT 1 FROM nodes WHERE instance=?", (instance,)).fetchone():
                raise HTTPException(409, "安装实例已有其他绑定")
            node_key = c.execute("SELECT hash FROM keys WHERE name=? AND role='agent'", (node,)).fetchone()
            presented = request.headers.get("X-API-Key")
            if presented and (not node_key or node_key["hash"] != digest(presented)):
                raise HTTPException(401, "节点密钥已撤销")
            if not presented and (n or node_key):
                raise HTTPException(409, "节点编号已预留")
            previous = c.execute("SELECT node,name,rejected FROM node_requests WHERE instance=?", (instance,)).fetchone()
            if previous and previous["node"] != node:
                raise HTTPException(409, "安装实例已有其他接入申请")
            if not previous or previous["rejected"]:
                message = "被拒后重新连接，等待审批" if previous else "首次连接，等待审批"
                queue_node_request(c, node, instance, name, message)
            elif previous["name"] != name:
                queue_node_request(c, node, instance, name, "电脑已更名，等待审批")
            return JSONResponse({"detail":"等待管理员审批接入申请"}, status_code=423)
        if n["seen"] < time.time()-TTL:
            event(c, "节点", node, "连接已建立")
        accounts = n["accounts"]
        if h.capacity:
            inventory = []
            for account in h.accounts:
                item = account.model_dump()
                item["doubao_id"] = account.doubao_id.strip()
                if item["doubao_id"]:
                    item["identity"] = digest(item["doubao_id"])
                inventory.append(item)
            accounts = json.dumps(inventory, ensure_ascii=False)
        c.execute("UPDATE nodes SET instance=?,name=?,seen=?,capacity=?,busy=?,accepting=?,accounts=? WHERE id=?",
                  (instance,name,time.time(),h.capacity,h.busy,h.accepting,
                   accounts,node))
        if h.models is not None:
            c.execute("INSERT OR REPLACE INTO node_models VALUES(?,?)",
                      (node,json.dumps([p.model_dump() for p in h.models])))
        elif h.capacity:
            c.execute("DELETE FROM node_models WHERE node=?", (node,))
        c.execute("UPDATE jobs SET lease=? WHERE node=? AND phase='bound' AND settled=0", (time.time()+TTL,node))
        return {"paused": bool(n["paused"])}


def auto_dispatch(c):
    return bool(c.execute("SELECT auto_dispatch FROM dispatch_settings WHERE id=1").fetchone()[0])


def expire_offers(c):
    # A manual reservation gets its 20-second lease when the Agent picks it up.
    now = time.time()
    c.execute("""UPDATE jobs SET phase='waiting',node=NULL,lease=0 WHERE phase='offered' AND
              ((lease>=0 AND lease<?) OR (lease=-1 AND node IN
               (SELECT id FROM nodes WHERE deleted OR paused OR NOT accepting OR seen<?)))""", (now,now-TTL))


def candidates(c, jid, duration, target=None, exclude_job=""):
    if not c.execute("SELECT 1 FROM seedance_tasks WHERE job=?", (jid,)).fetchone():
        return []
    rows = c.execute("""SELECT n.*,
        (SELECT count(*) FROM jobs j WHERE j.node=n.id AND j.phase='bound' AND j.settled=0
           AND j.status NOT IN ('downloaded','failed','needs_review')) AS bound,
        (SELECT count(*) FROM jobs j WHERE j.node=n.id AND j.phase='bound' AND j.settled=0
           AND j.status NOT IN ('downloaded','failed','needs_review')
           AND (j.snapshot='{}' OR j.first_report>n.seen)) AS unobserved,
        (SELECT count(*) FROM jobs j WHERE j.node=n.id AND j.phase='offered' AND j.id!=?) AS reserved
        FROM nodes n WHERE n.deleted=0 AND n.seen>=? AND n.paused=0 AND n.accepting=1
        AND (? IS NULL OR n.id=?)""", (exclude_job,time.time()-TTL,target,target))
    active = c.execute("""SELECT n.id,n.accounts FROM nodes n WHERE
        (n.seen>=? AND n.busy>0) OR EXISTS (SELECT 1 FROM jobs j WHERE j.node=n.id AND j.settled=0
        AND j.status NOT IN ('downloaded','failed'))""",(time.time()-TTL,)).fetchall()
    owners = {}
    for other in active:
        for account in json.loads(other["accounts"]):
            if account.get("identity"):
                owners.setdefault(account["identity"],set()).add(other["id"])
    maximum = platform_admin.max_inflight(c)
    if maximum and c.execute("""SELECT count(*) FROM jobs WHERE phase IN ('offered','bound')
        AND id!=? AND settled=0 AND status NOT IN ('downloaded','failed')""",(exclude_job,)).fetchone()[0] >= maximum:
        return []
    ranked = []
    local_account_nodes = {node.strip() for node in os.getenv("HUB_ALLOW_EMPTY_ACCOUNTS", "").split(",")}
    needs = model_catalog.requirements(c, jid)
    for n in rows:
        if needs and not model_catalog.worker_model(c, n["id"], needs):
            continue
        inventory = json.loads(n["accounts"])
        if any(owners.get(a.get("identity"),set()) - {n["id"]} for a in inventory):
            continue
        cap = n["capacity"]
        if inventory or n["id"] not in local_account_nodes:
            eligible = sum(1 for a in inventory if not a["paused"] and a["remaining"] >= duration)
            cap = min(cap, eligible)
        # Newly bound work cannot already be included in an older local load report.
        load = max(n["bound"], n["busy"] + n["unobserved"]) + n["reserved"]
        if load < cap:
            ranked.append((-n["priority"], load / cap, n["last_claim"], n["id"]))
    return [rank[-1] for rank in sorted(ranked)]


def reserve(c, jid, node, lease):
    c.execute("UPDATE jobs SET phase='offered',node=?,lease=? WHERE id=? AND phase='waiting'", (node,lease,jid))
    event(c, "派发", jid, "预留节点 " + node)
    c.execute("UPDATE nodes SET last_claim=? WHERE id=?", (time.time(),node))


@app.post("/agent/claim")
def claim(node: str = Depends(agent)):
    with db(True) as c:
        expire_offers(c)
        offered = c.execute("""SELECT id,lease FROM jobs WHERE phase='offered' AND node=? AND id IN (SELECT job FROM seedance_tasks)
            ORDER BY (lease>=0) DESC,pin_order DESC,created,id LIMIT 1""", (node,)).fetchone()
        if offered:
            if offered["lease"] == -1:
                c.execute("UPDATE jobs SET lease=? WHERE id=?", (time.time()+20,offered["id"]))
            event(c, "领取", offered["id"], "节点领取任务 " + node)
            return {"job_id": offered["id"]}
        if auto_dispatch(c):
            for row in c.execute("""SELECT id,duration,target_node FROM (
                    SELECT j.id,j.duration,j.target_node,j.pin_order,j.created,row_number() OVER (
                        PARTITION BY j.duration,j.target_node,g.requirements ORDER BY j.pin_order DESC,j.created,j.id
                    ) AS rank FROM jobs j JOIN seedance_tasks t ON t.job=j.id
                    LEFT JOIN generation_requests g ON g.job=j.id WHERE j.phase='waiting'
                    AND (j.target_node IS NULL OR j.target_node=?))
                    WHERE rank=1 ORDER BY pin_order DESC,created,id""", (node,)):
                pool = candidates(c, row["id"], row["duration"],row["target_node"])
                if pool and pool[0] == node:
                    reserve(c,row["id"],node,time.time()+20)
                    event(c, "领取", row["id"], "节点领取任务 " + node)
                    return {"job_id": row["id"]}
        return {"job_id": None}


@app.put("/agent/leases/{jid}")
def renew(jid: str, node: str = Depends(agent)):
    with db(True) as c:
        now = time.time()
        until = now + TTL
        changed = c.execute("""UPDATE jobs SET lease=? WHERE id=? AND node=? AND settled=0 AND
                               (phase='bound' OR (phase='offered' AND lease>=?))""", (until,jid,node,now))
        if not changed.rowcount:
            raise HTTPException(409, "任务租约不存在或已过期")
        return {"expires_at":until}


@app.delete("/agent/leases/{jid}")
def release(jid: str, node: str = Depends(agent)):
    with db(True) as c:
        if not c.execute("""UPDATE jobs SET phase='waiting',node=NULL,lease=0 WHERE id=? AND node=?
                            AND phase='offered'""", (jid,node)).rowcount:
            raise HTTPException(409, "只能释放执行前的预留")
        return {"ok":True}


@app.post("/agent/begin/{jid}")
def begin(jid: str, node: str = Depends(agent)):
    with db(True) as c:
        expire_offers(c)
        j = job(c, jid)
        if not c.execute("SELECT 1 FROM seedance_tasks WHERE job=?", (jid,)).fetchone():
            raise HTTPException(404,"任务不存在")
        if j["phase"] == "bound" and j["node"] == node:
            return {"ok": True}
        n = c.execute("SELECT * FROM nodes WHERE id=?", (node,)).fetchone()
        if (j["phase"] != "offered" or j["node"] != node or j["lease"] < time.time()
                or n["paused"] or not n["accepting"] or n["seen"] < time.time()-TTL):
            raise HTTPException(409, "领取已失效")
        if not candidates(c,jid,j["duration"],node,exclude_job=jid):
            c.execute("UPDATE jobs SET phase='waiting',node=NULL,lease=0 WHERE id=?", (jid,))
            return JSONResponse({"detail":"节点可用容量已变化，任务已返回队列"},status_code=409)
        fields = json.loads(j["fields"])
        needs = model_catalog.requirements(c, jid)
        if needs:
            fields["model"] = model_catalog.worker_model(c, node, needs)
        c.execute("UPDATE jobs SET phase='bound',fields=? WHERE id=?", (json.dumps(fields),jid))
        seedance.transition(c, jid, "running")
        event(c, "分配", jid, "执行节点 " + node)
        return {"ok": True}


@app.get("/agent/work")
def work(node: str = Depends(agent)):
    with db() as c:
        return [dict(r) for r in c.execute("""SELECT j.id,j.status,j.snapshot,EXISTS(SELECT 1 FROM commands x WHERE x.job=j.id
            AND x.state IN ('pending','running')) AS has_command,EXISTS(SELECT 1 FROM commands x WHERE x.job=j.id
            AND x.action='cancel' AND x.state IN ('pending','running')) AS cancel_requested FROM jobs j
            WHERE node=? AND phase='bound' AND j.id IN (SELECT job FROM seedance_tasks) AND (settled=0 OR EXISTS
            (SELECT 1 FROM commands x WHERE x.job=j.id AND x.state IN ('pending','running')))
            ORDER BY created""", (node,))]


@app.get("/agent/jobs/{jid}")
def payload(jid: str, node: str = Depends(agent)):
    with db() as c:
        j = job(c,jid,node)
        fields = json.loads(j["fields"])
        result = {"fields": {**fields, "job_id":jid, "idempotency_key":j["idem"]},
                  "assets":[dict(r) for r in c.execute("SELECT seq,field,mime FROM assets WHERE job=? ORDER BY seq",(jid,))]}
        task = c.execute("""SELECT t.id,t.base,t.download_key,g.request FROM seedance_tasks t
                            LEFT JOIN generation_requests g ON g.job=t.job WHERE t.job=?""", (jid,)).fetchone()
        if task:
            if task["request"]:
                request = json.loads(task["request"])
                request.pop("callback_url", None)
            else:
                request = {"content":[{"type":"text","text":fields["prompt"]}]}
            request.update({k:fields[k] for k in ("model","ratio","duration","resolution","generate_audio","watermark")
                            if k in fields})
            inputs = iter([item for item in request["content"] if item["type"] != "text"])
            for asset in result["assets"]:
                seq = asset["seq"]
                sig = seedance.input_signature(task["download_key"], seq)
                asset["url"] = f"{task['base']}/platform/v1/inputs/{task['id']}/{seq}/{sig}"
                kind = asset["mime"].split("/")[0] + "_url"
                item = next(inputs,None)
                if item is None:
                    item = {"type":kind,"role":"reference_image" if asset["field"]=="reference" else asset["field"]}
                    request["content"].append(item)
                item[kind] = {"url":asset["url"]}
            result["request"] = request
        return result


@app.get("/agent/jobs/{jid}/assets/{seq}")
def asset(jid: str, seq: int, node: str = Depends(agent)):
    with db() as c:
        job(c,jid,node)
        a = c.execute("SELECT mime,body FROM assets WHERE job=? AND seq=?", (jid,seq)).fetchone()
        if not a:
            raise HTTPException(404)
        return Response(a["body"], media_type=a["mime"])


class Report(BaseModel):
    status: str = Field(max_length=50)
    submit_mode: str = Field("", max_length=20)
    error_code: str = Field("", max_length=100)
    error_message: str = Field("", max_length=500)
    delivery_state: str = Field("",max_length=40)
    delivery_attempts: int = Field(0,ge=0)
    delivery_next_retry_at: str = Field("",max_length=64)
    account_id: str = Field("",max_length=100)
    accepted: bool = False
    progress: float | None = Field(None,ge=0,le=100)


@app.post("/agent/jobs/{jid}/report")
def report(jid: str, r: Report, node: str = Depends(agent)):
    with db(True) as c:
        j = job(c,jid,node)
        ark = c.execute("SELECT status FROM seedance_tasks WHERE job=?", (jid,)).fetchone()
        if ark["status"] not in seedance.ACTIVE:
            return {"ok": True}
        snap = r.model_dump(exclude_none=True)
        if json.loads(j["snapshot"]).get("accepted"):
            snap["accepted"] = True
        if snap == json.loads(j["snapshot"]):
            return {"ok":True}
        c.execute("INSERT INTO execution_records(job,at,node,status,snapshot) VALUES(?,?,?,?,?)",
                  (jid,time.time(),node,r.status,json.dumps(snap)))
        if r.status == "failed":
            seedance.record_failure(c, jid, r.error_code, r.error_message)
        settled = r.status == "failed"
        now = time.time()
        if j["status"] != r.status or j["delivery"] != r.delivery_state:
            event(c, "状态", jid, r.status + " / " + (r.delivery_state or "待回传"))
        c.execute("""UPDATE jobs SET status=?,snapshot=?,delivery=?,settled=?,
                     first_report=CASE WHEN first_report=0 THEN ? ELSE first_report END WHERE id=?""",
                  (r.status,json.dumps(snap),r.delivery_state,settled,now,jid))
        return {"ok": True}


@app.post("/admin/jobs/{jid}/cancel", dependencies=[Depends(admin)])
async def operator_cancel(jid: str):
    action = "cancel"
    with db(True) as c:
        j = job(c,jid)
        if j["settled"] or j["phase"] == "closed" or j["status"] in ("failed","downloaded"):
            raise HTTPException(409, "任务已结束")
        if j["phase"] != "bound":
            c.execute("""UPDATE jobs SET phase='closed',node=NULL,status='failed',settled=1,
                snapshot='{"error_code":"USER_CANCELED"}' WHERE id=?""",(jid,))
            billing.request_cancel(c, jid, "operator")
            seedance.transition(c, jid, "cancelled")
            billing.confirm_cancel(c, jid)
            event(c,"取消",jid,"执行前已取消")
            return {"id": jid, "status":"stopped"}
        current = c.execute("SELECT * FROM commands WHERE job=? AND state IN ('pending','running')",(jid,)).fetchone()
        if current and current["action"] != action:
            raise HTTPException(409, "该任务有指令正在执行")
        n = c.execute("SELECT seen,deleted FROM nodes WHERE id=?", (j["node"],)).fetchone()
        if n["deleted"]:
            raise HTTPException(409, "原执行节点已删除")
        if not current:
            billing.request_cancel(c, jid, "operator")
        cid = current["id"] if current else c.execute(
            "INSERT INTO commands(job,action,created) VALUES(?,?,?)",(jid,action,time.time())).lastrowid
    if n["seen"] < time.time()-TTL:
        raise HTTPException(503, "取消已登记，等待原节点确认")
    for _ in range(52):
        await asyncio.sleep(0.25)
        with db() as c:
            row = c.execute("SELECT * FROM commands WHERE id=?",(cid,)).fetchone()
            if row["state"] == "done":
                if row["code"] >= 400:
                    raise HTTPException(row["code"],row["detail"])
                return {"id":jid,"job_id":jid,"status":row["detail"]}
    raise HTTPException(504, "节点尚未确认执行结果，请查询原任务")


@app.post("/agent/jobs/{jid}/command")
def take_command(jid: str, node: str = Depends(agent)):
    with db(True) as c:
        job(c,jid,node)
        row = c.execute("SELECT id,action,state FROM commands WHERE job=? AND state IN ('pending','running')",(jid,)).fetchone()
        if row:
            c.execute("UPDATE commands SET state='running' WHERE id=?", (row["id"],))
        return dict(row) if row else {}


class CommandResult(BaseModel):
    code: int = Field(ge=200, le=599)
    detail: str = Field(max_length=300)


@app.post("/agent/commands/{cid}/result")
def finish_command(cid: int, r: CommandResult, node: str = Depends(agent)):
    with db(True) as c:
        row = c.execute("SELECT job,action,state FROM commands WHERE id=?", (cid,)).fetchone()
        if not row:
            raise HTTPException(404)
        j = job(c,row["job"])
        if j["node"] != node:
            raise HTTPException(404)
        if row["state"] == "running" and row["action"] == "cancel" and r.code == 200 and r.detail == "canceled_before_submit":
            c.execute("""UPDATE jobs SET phase='closed',settled=1,status='failed',
                snapshot='{"error_code":"USER_CANCELED"}' WHERE id=?""",(row["job"],))
            event(c,"取消",row["job"],"节点确认本机尚未提交")
        if row["state"] == "running" and row["action"] == "cancel":
            if r.code in (200, 202) and r.detail in ("canceled_before_submit", "stopped", "cancelled", "canceled"):
                ark = c.execute("SELECT status FROM seedance_tasks WHERE job=?", (row["job"],)).fetchone()
                if ark:
                    seedance.transition(c, row["job"], "cancelled")
                    c.execute("UPDATE jobs SET status='failed',settled=1 WHERE id=?", (row["job"],))
                elif not j["video_delivered"]:
                    billing.confirm_cancel(c, row["job"])
            elif 400 <= r.code < 500:
                c.execute("UPDATE billing_jobs SET cancel_origin=NULL WHERE job=? AND state='charged'", (row["job"],))
        c.execute("UPDATE commands SET state='done',code=?,detail=? WHERE id=? AND state='running'",(r.code,r.detail,cid))
        return {"ok":True}


class KeyInput(BaseModel):
    name: str = Field(min_length=1,max_length=64,pattern=r"^[\w.-]+$")
    role: Literal["client"] = "client"
    existing: str | None = Field(None,min_length=1,max_length=256)
    policy: gateway.KeyPolicy = Field(default_factory=gateway.KeyPolicy)


@app.post("/admin/keys", dependencies=[Depends(admin)])
def add_key(k: KeyInput):
    try:
        with db(True) as c:
            raw = issue(c,k.role,k.name,k.existing)
            account = c.execute("SELECT id FROM billing_accounts WHERE key_hash=?", (digest(raw),)).fetchone()[0]
            gateway.set_policy(c, account, k.policy)
            event(c,"密钥",k.name,"已签发 " + k.role)
            return {"key":raw}
    except sqlite3.IntegrityError:
        raise HTTPException(409,"名称或密钥已使用")


class BalanceAdjustment(BaseModel):
    delta_seconds: int = Field(ge=-1000000000, le=1000000000, strict=True)
    note: str = Field("", max_length=200)
    request_id: str = Field(min_length=1, max_length=100)


@app.post("/admin/billing/{account}/adjustments", dependencies=[Depends(admin)])
def adjust_balance(account: int, adjustment: BalanceAdjustment):
    if not adjustment.delta_seconds:
        raise HTTPException(422, "调整秒数须为非零整数")
    with db(True) as c:
        balance = billing.adjust(c, account, adjustment.delta_seconds, adjustment.note.strip(), adjustment.request_id)
        return {"balance_seconds": balance}


@app.get("/admin/billing/{account}", dependencies=[Depends(admin)])
def account_usage(account: int, offset: int = Query(0, ge=0)):
    with db() as c:
        c.execute("BEGIN")
        return billing.usage(c, account, offset)


@app.delete("/admin/keys/{kind}/{name}", dependencies=[Depends(admin)])
def revoke(kind: Literal["agent","client"], name: str):
    with db(True) as c:
        removed = c.execute("DELETE FROM keys WHERE role=? AND name=?", (kind,name)).rowcount
        if kind == "agent" and removed:
            c.execute("DELETE FROM node_requests WHERE node=? AND rejected=0", (name,))
            c.execute("UPDATE nodes SET paused=1,seen=0 WHERE id=?",(name,))
        event(c,"密钥",name,"已撤销 " + kind)
    return {"ok":True}


@app.put("/admin/node-requests/{request_id}/{decision}", dependencies=[Depends(admin)])
def review_node(request_id: int, decision: Literal["approve","reject"]):
    with db(True) as c:
        req = c.execute("SELECT * FROM node_requests WHERE id=? AND rejected=0", (request_id,)).fetchone()
        if not req:
            raise HTTPException(404, "申请已处理或不存在")
        node = req["node"]
        if decision == "reject":
            c.execute("UPDATE node_requests SET rejected=1 WHERE id=?", (request_id,))
            event(c, "节点", node, "已拒绝接入申请")
        else:
            bound = c.execute("SELECT instance,deleted FROM nodes WHERE id=?", (node,)).fetchone()
            if bound and (bound["deleted"] or bound["instance"]):
                raise HTTPException(409, "节点已绑定或删除")
            name = checked_node_name(c, req["instance"], req["name"])
            c.execute("""INSERT INTO nodes(id,instance,name) VALUES(?,?,?) ON CONFLICT(id)
                         DO UPDATE SET instance=excluded.instance,name=excluded.name""",
                      (node,req["instance"],name))
            c.execute("DELETE FROM node_requests WHERE node=? AND rejected=0", (node,))
            event(c, "节点", node, "已批准接入并建立电脑档案")
    return {"ok":True}


@app.put("/admin/auto-dispatch", dependencies=[Depends(admin)])
def set_auto_dispatch(enabled: bool):
    with db(True) as c:
        c.execute("UPDATE dispatch_settings SET auto_dispatch=? WHERE id=1", (enabled,))
        event(c,"调度","全局","已开启自动派发" if enabled else "已关闭自动派发")
    return {"auto_dispatch":enabled}


class NodePriority(BaseModel):
    priority: int = Field(ge=0,le=100)


@app.put("/admin/nodes/{node}/priority", dependencies=[Depends(admin)])
def node_priority(node: str, settings: NodePriority):
    with db(True) as c:
        changed = c.execute("""UPDATE nodes SET priority=? WHERE id=? AND deleted=0 AND instance!=''""",
                            (settings.priority,node))
        if not changed.rowcount:
            raise HTTPException(404, "电脑不存在")
        event(c,"调度",node,f"优先级已设为 {settings.priority}")
    return settings


class TargetNode(BaseModel):
    node: str | None


@app.put("/admin/jobs/{jid}/target", dependencies=[Depends(admin)])
def target_job(jid: str, target: TargetNode):
    with db(True) as c:
        expire_offers(c)
        if target.node is not None and not c.execute(
                "SELECT 1 FROM nodes WHERE id=? AND deleted=0 AND instance!=''", (target.node,)).fetchone():
            raise HTTPException(404, "电脑不存在")
        if not c.execute("UPDATE jobs SET target_node=? WHERE id=? AND phase='waiting'", (target.node,jid)).rowcount:
            raise HTTPException(409, "仅可指定等待派发任务的电脑")
    return {"ok":True}


@app.put("/admin/jobs/{jid}/pin", dependencies=[Depends(admin)])
def pin_job(jid: str):
    with db(True) as c:
        expire_offers(c)
        if not c.execute("""UPDATE jobs SET pin_order=(SELECT coalesce(max(pin_order),0)+1 FROM jobs)
                WHERE id=? AND phase='waiting'""",(jid,)).rowcount:
            raise HTTPException(409, "仅可置顶等待派发的任务")
    return {"ok":True}


class DispatchBatch(BaseModel):
    jobs: list[str] = Field(min_length=1,max_length=100)


@app.post("/admin/dispatch", dependencies=[Depends(admin)])
def dispatch(batch: DispatchBatch):
    with db(True) as c:
        expire_offers(c)
        ids = list(dict.fromkeys(batch.jobs))
        skipped = dict.fromkeys(ids, "任务不存在或已派发")
        dispatched = {}
        placeholders = ",".join("?" for _ in ids)
        rows = c.execute(f"""SELECT id,duration,target_node FROM jobs WHERE id IN ({placeholders})
            AND phase='waiting' ORDER BY pin_order DESC,created,id""", ids).fetchall()
        for row in rows:
            jid = row["id"]
            pool = candidates(c,jid,row["duration"],row["target_node"])
            if not pool:
                skipped[jid] = "暂无符合接单、账号、回传和容量条件的电脑"
                continue
            node = pool[0]
            reserve(c,jid,node,-1)
            event(c,"人工派发",jid,"预留节点 " + node)
            dispatched[jid] = node
            del skipped[jid]
    return {"dispatched":dispatched,"skipped":skipped}


@app.put("/admin/nodes/{node}/pause", dependencies=[Depends(admin)])
def pause(node: str, paused: bool):
    with db(True) as c:
        if not c.execute("UPDATE nodes SET paused=? WHERE id=? AND deleted=0",(paused,node)).rowcount:
            raise HTTPException(404)
        if paused:
            c.execute("UPDATE jobs SET phase='waiting',node=NULL WHERE phase='offered' AND node=?", (node,))
        event(c,"节点",node,"已暂停接单" if paused else "已恢复接单")
    return {"ok":True}


@app.delete("/admin/nodes/{node}", dependencies=[Depends(admin)])
def delete_node(node: str):
    with db(True) as c:
        if not c.execute("SELECT 1 FROM nodes WHERE id=? AND deleted=0", (node,)).fetchone():
            raise HTTPException(404, "节点不存在")
        if c.execute("""SELECT 1 FROM jobs j WHERE j.node=? AND
            ((j.phase='bound' AND j.settled=0) OR EXISTS (SELECT 1 FROM commands x
             WHERE x.job=j.id AND x.state IN ('pending','running'))) LIMIT 1""", (node,)).fetchone():
            raise HTTPException(409, "该电脑还有未结束的任务、回传或指令，处理完成后才能删除")
        c.execute("UPDATE jobs SET phase='waiting',node=NULL,lease=0 WHERE phase='offered' AND node=?", (node,))
        c.execute("""UPDATE nodes SET deleted=1,paused=1,seen=0,capacity=0,busy=0,
                     accepting=0,accounts='[]' WHERE id=?""", (node,))
        c.execute("UPDATE jobs SET target_node=NULL WHERE target_node=? AND phase='waiting'", (node,))
        c.execute("DELETE FROM node_requests WHERE node=? AND rejected=0", (node,))
        c.execute("DELETE FROM keys WHERE role='agent' AND name=?", (node,))
        event(c, "节点", node, "已删除电脑节点")
    return {"ok":True}


REPORT_TIMEZONE = timezone(timedelta(hours=8))
CONFIRMED_ON_DAY = "j.video_delivered=1 AND j.video_delivered_at>=? AND j.video_delivered_at<?"


def report_day_bounds(day: date):
    start = int(datetime(day.year, day.month, day.day, tzinfo=REPORT_TIMEZONE).timestamp())
    return start, start + 86400


@app.get("/admin/video-durations", dependencies=[Depends(admin)])
def video_durations(day: date, node: str = "", offset: int = Query(0, ge=0),
                    format: Literal["json", "csv"] = "json"):
    source = "FROM jobs j JOIN nodes n ON n.id=j.node WHERE " + CONFIRMED_ON_DAY
    params = list(report_day_bounds(day))
    if node:
        source += " AND j.node=?"
        params.append(node)
    details = """SELECT j.id,j.title,j.node,n.name AS node_name,j.duration,j.video_delivered_at """ + source
    details += " ORDER BY j.video_delivered_at DESC,j.id DESC"
    with db() as c:
        if format == "csv":
            output = io.StringIO(newline="")
            output.write("\ufeff")
            writer = csv.writer(output)
            writer.writerow(["回传确认时间（北京时间）","节点编号","节点名称","任务编号","任务名称","视频时长（秒）"])
            for row in c.execute(details, params):
                confirmed = datetime.fromtimestamp(row["video_delivered_at"], REPORT_TIMEZONE)
                writer.writerow([confirmed.strftime("%Y-%m-%d %H:%M:%S"),
                                 *[csv_text(row[key]) for key in ("node","node_name","id","title")], row["duration"]])
            return Response(output.getvalue(), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="video-durations-{day.isoformat()}.csv"'})
        c.execute("BEGIN")
        summary = c.execute("SELECT count(*) AS count, COALESCE(sum(j.duration),0) AS seconds " + source, params).fetchone()
        rows = c.execute(details + " LIMIT 100 OFFSET ?", [*params, offset])
        entries = admin_media.mark_playable(c, [dict(row) for row in rows])
        for entry in entries:
            entry["title"] = sanitize(entry["title"])
        return {**dict(summary), "rows": entries}


def csv_text(value):
    value = value or ""
    if value.startswith(("\t","\r","\n")) or value.lstrip().startswith(("=","+","-","@")):
        return "'" + value
    return value


@app.get("/admin/task-queue", dependencies=[Depends(admin)])
def task_queue_page(status: str = "", caller: str = "", node: str = "", q: str = Query("", max_length=256),
                    page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100)):
    with db(True) as c:
        expire_offers(c)
    with db() as c:
        c.execute("BEGIN")
        result = task_queue.listing(c, status, caller, node, q, page, page_size)
        result["auto_dispatch"] = auto_dispatch(c)
        result["nodes"] = [dict(r) for r in c.execute("""SELECT id,name,deleted,paused,capacity,accepting,
                           seen>=? AS online FROM nodes WHERE instance!='' AND
                           (deleted=0 OR id IN (SELECT COALESCE(node,target_node) FROM jobs))
                           ORDER BY name,deleted,id""", (time.time()-TTL,))]
        return result


@app.get("/admin/state", dependencies=[Depends(admin)])
def state(offset: int = 0, queue: bool = False):
    with db(True) as c:
        expire_offers(c)
    with db() as c:
        today = datetime.fromtimestamp(time.time(), REPORT_TIMEZONE).date()
        daily_seconds = dict(c.execute(
            f"SELECT j.node, SUM(j.duration) FROM jobs j WHERE {CONFIRMED_ON_DAY} GROUP BY j.node",
            report_day_bounds(today)))
        nodes = []
        accounts_by_identity = {}
        for row in c.execute("""SELECT n.*, (SELECT count(*) FROM jobs j WHERE j.node=n.id
            AND j.settled=0 AND j.status NOT IN ('downloaded','failed','needs_review')) AS assigned,
            (SELECT COALESCE(SUM(j.duration),0) FROM jobs j
             WHERE j.node=n.id AND j.video_delivered=1) AS delivered_video_seconds FROM nodes n
            WHERE n.deleted=0 AND n.instance!='' ORDER BY n.id"""):
            n = dict(row)
            n["today_delivered_video_seconds"] = daily_seconds.get(n["id"], 0)
            n.pop("instance")
            n.pop("deleted")
            n["accounts"] = json.loads(n["accounts"])
            for a in n["accounts"]:
                identity = a.pop("identity", None)
                a["duplicate"] = False
                if identity:
                    accounts_by_identity.setdefault(identity, []).append(a)
            n["online"] = n["seen"] >= time.time()-TTL
            nodes.append(n)
        for group in accounts_by_identity.values():
            if len(group) > 1:
                doubao_id = next((a["doubao_id"] for a in group if a.get("doubao_id")), "")
                for a in group:
                    a.update(duplicate=True, doubao_id=doubao_id)
        ordering = ("(phase='waiting') DESC, CASE WHEN phase='waiting' THEN pin_order END DESC, "
                    "CASE WHEN phase='waiting' THEN created END, created DESC,id") if queue else "created DESC,id"
        jobs = [dict(r) for r in c.execute(f"""SELECT id,title,node,target_node,pin_order,created,status,phase,duration,delivery,snapshot
                  FROM jobs ORDER BY {ordering} LIMIT 100 OFFSET ?""",(max(0,offset),))]
        admin_media.mark_playable(c, jobs)
        for j in jobs:
            j["snapshot"] = sanitize(json.loads(j["snapshot"]))
            j["title"] = sanitize(j["title"])
        requests = [dict(r) for r in c.execute("""SELECT r.id,r.node,r.name,r.requested,
            EXISTS(SELECT 1 FROM nodes n WHERE n.instance=r.instance AND n.deleted=1) AS reapply
            FROM node_requests r WHERE r.rejected=0 ORDER BY r.id""")]
        return {"auto_dispatch":auto_dispatch(c),"node_requests":requests,"nodes":nodes,"jobs":jobs,"counts":dict(c.execute("SELECT status,count(*) FROM jobs GROUP BY status")),
                "report_day":today.isoformat(),
                "past_node_names":dict(c.execute("""SELECT node,name FROM node_requests WHERE rejected=1
                    UNION ALL SELECT id,name FROM nodes WHERE deleted=1""")),
                "keys":billing.accounts(c) + [dict(r) for r in c.execute(
                    "SELECT name,role,created FROM keys WHERE role='agent' ORDER BY created DESC")],
                "logs":[sanitize(dict(r)) for r in c.execute("SELECT * FROM events ORDER BY id DESC LIMIT 200")]}
