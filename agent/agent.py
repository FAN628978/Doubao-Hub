"""Outbound Doubao Hub agent. The manager and its browser stay on loopback."""
import argparse
import hashlib
import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import secrets
import socket
import ssl
import sqlite3
import time
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

def service_tls():
    return ssl.create_default_context(cafile=os.getenv("DOUBAO_CA_FILE") or None)


def manager_url():
    host = os.getenv("DOUBAO_HOST", "127.0.0.1")
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    authority = f"[{host}]" if ":" in host else host
    return os.getenv("DOUBAO_MANAGER_URL") or f"http://{authority}:{int(os.getenv('DOUBAO_PORT', '8765'))}"


def config_hub_url(config):
    return config.get("hub_url", config.get("hub", ""))


def callback_digest(url, token):
    return hashlib.sha256((url + "\0" + (token or "")).encode("utf-8")).hexdigest()


def callback_headers(token):
    return {"X-Doubao-Push-Token":token} if token else {}


def validate_callback(url):
    address, sep, query = url.partition("?")
    if sep and not re.fullmatch(r"h3_execution=[0-9]+", query):
        raise ValueError("回传执行版本无效")
    hub_url(address)

LOG = logging.getLogger("hub-agent")

NODE_ACCESS_ERRORS = {
    401: "调度中心未授权此节点，请管理员检查接入配置（HTTP 401）",
    403: "调度中心拒绝此节点接入，请管理员检查接入申请和允许的网络（HTTP 403）",
    409: "节点实例绑定冲突，请管理员核对本机的接入记录（HTTP 409）",
    410: "该电脑节点已删除，可点击“重新申请接入”提交新申请（HTTP 410）",
    423: "接入申请正在等待调度中心管理员审批（HTTP 423）",
}


def read_json(path):
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(value, f, ensure_ascii=False)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def hub_url(value):
    url = urlsplit(value.strip())
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or not (0 < (url.port if url.port is not None else 80) < 65536)):
        raise ValueError("请输入完整的调度中心 HTTP(S) 地址")
    if "\\" in value or any(ch.isspace() for ch in value.strip()):
        raise ValueError("请输入有效的 HTTP(S) 地址")
    return value.strip().rstrip("/")


def journal_path(config, directory):
    hub = config.get("journal_scope",config_hub_url(config)).rstrip("/")
    if hub == config.get("journal_hub", hub):
        return directory / "agent.sqlite3"
    suffix = hashlib.sha256(hub.encode()).hexdigest()[:20]
    return directory / ("agent-" + suffix + ".sqlite3")


@contextmanager
def single_instance(path):
    with open(path, "a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def retry_time(value):
    if not value:
        return 0
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class Agent:
    def __init__(self, hub, local, state, name):
        self.hub, self.local, self.name = hub, local, name
        self.store = sqlite3.connect(state, isolation_level=None)
        self.store.execute("PRAGMA journal_mode=WAL")
        self.store.execute("CREATE TABLE IF NOT EXISTS journal(k TEXT PRIMARY KEY,v TEXT)")
        self.instance = self.get("instance") or secrets.token_hex(16)
        self.put("instance", self.instance)
        self.hub.headers["X-Node-Instance"] = self.instance
        if self.hub.base_url.scheme == "https":
            credential = self.get("public_credential") or secrets.token_hex(32)
            self.put("public_credential", credential)
            self.hub.headers["X-Node-Credential"] = credential
        self.tasks = {}
        self.auto_accept = True
        self.auto_return = True
        self.last_heartbeat = 0
        self.observe_only = False
        self.upload_slots = asyncio.Semaphore(2)
        self.job_slots = asyncio.Semaphore(8)

    def get(self, k, default=None):
        row = self.store.execute("SELECT v FROM journal WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, k, value):
        self.store.execute("INSERT OR REPLACE INTO journal VALUES(?,?)", (k,json.dumps(value)))

    async def request(self, client, method, path, **kwargs):
        response = await client.request(method,path,**kwargs)
        response.raise_for_status()
        return response.json()

    async def heartbeat(self):
        accounts, limit, busy, accepting = [], 0, 0, False
        try:
            raw, caps, settings, stats = await asyncio.gather(*(
                self.request(self.local,"GET",path) for path in
                ("/api/accounts","/api/settings/processing-limit","/api/settings/task-acceptance","/api/stats")))
            for a in raw:
                q = a["quota"]
                identity = str(a.get("doubao_id") or "").strip()
                accounts.append(dict(identity=hashlib.sha256(identity.encode()).hexdigest() if identity else "",
                                     doubao_id=identity, id=a["id"], name=a["name"], paused=bool(a["paused"] or q.get("manually_exhausted")),
                                     remaining=q["remaining_seconds"], limit=q["daily_limit_seconds"]))
            limit = caps["processing_limit"]
            busy = max(caps["active_processing"],stats["processing_running"]) + stats["pending"]
            accepting = settings["accepting_tasks"] and self.auto_accept and not self.observe_only
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            LOG.warning("本机管理工具暂不可用 (%s)", type(exc).__name__)
        response = await self.request(self.hub,"POST","/agent/heartbeat",json=dict(instance=self.instance,
            name=self.name,capacity=limit,busy=busy,accepting=accepting,accounts=accounts))
        self.last_heartbeat = time.time()
        self.center_paused = bool(response["paused"])
        return accepting and not self.center_paused

    async def command(self, jid, path, missing=False):
        cmd = await self.request(self.hub,"POST",f"/agent/jobs/{jid}/command")
        if not cmd:
            return
        k = "command:" + str(cmd["id"])
        result = self.get(k)
        if result is None:
            # Write ahead. On ambiguous interruption the operator inspects the same job.
            result = dict(code=503,detail="本机指令结果待核实，请查询原任务")
            self.put(k,result)
            route = path + "/" + cmd["action"]
            if cmd["action"] == "cancel":
                route += "?confirm_cancel=true"
            try:
                if missing and cmd["action"] == "cancel":
                    if self.get("submit:"+jid):
                        result = dict(code=409,detail="提交结果待核实，本机记录缺失")
                    else:
                        result = dict(code=200,detail="canceled_before_submit")
                else:
                    res = await self.local.post(route,timeout=620)
                    text = res.json()
                    result = dict(code=res.status_code, detail=str(text.get("detail") if res.is_error else text.get("status","queued"))[:300])
            except (httpx.HTTPError, ValueError):
                pass
            self.put(k,result)
        await self.request(self.hub,"POST",f"/agent/commands/{cmd['id']}/result",json=result)

    async def create(self, jid, payload):
        form = payload["fields"]
        self.put("callback:"+jid,callback_digest(form["result_push_url"],form.get("result_push_token")))
        files = []
        for asset in payload["assets"]:
            res = await self.hub.get(f"/agent/jobs/{jid}/assets/{asset['seq']}")
            res.raise_for_status()
            ext = asset["mime"].split("/")[-1]
            files.append((asset["field"],(f"image-{asset['seq']}.{ext}",res.content,asset["mime"])))
        self.put("submit:"+jid,"sending")
        try:
            res = await self.local.post("/api/v1/videos",data=form,files=files or None,timeout=180)
        except httpx.ConnectError:
            self.put("submit:"+jid,None)
            raise
        if res.status_code == 503:
            # Local task-acceptance rejection occurs before persistence.
            self.put("submit:"+jid,None)
        res.raise_for_status()
        if res.json()["job_id"] != jid:
            raise ValueError("执行端返回的任务标识不匹配")
        self.put("submit:"+jid,"accepted")

    async def delivery(self,jid,path,web,status):
        if not self.auto_return or status != "downloaded" or not web.get("result_push_url") or web.get("result_pushed_at"):
            return
        state = web.get("delivery_state","")
        guard = "upload:"+jid
        tries = web.get("delivery_attempts",0)
        stamp = self.get(guard,{})
        now = time.time()
        # The manager can spend 600 seconds pushing by itself. Recover a stale pending attempt.
        if state == "pending" and stamp.get("pending") != tries:
            self.put(guard,{"pending":tries,"after":now+660})
            return
        if state not in ("failed","pending","held","","not_requested") or now < max(stamp.get("after",0),retry_time(web.get("delivery_next_retry_at"))):
            return
        async with self.upload_slots:
            if not self.auto_return:
                return
            self.put(guard,{"pending":tries,"after":time.time()+660})
            res = await self.local.post(path+"/push-result",timeout=625)
            # A definite failure is durable in the manager, with its own backoff.
            self.put(guard,{"pending":tries,"after":time.time()+30})
            res.raise_for_status()

    async def terminal_notice(self,jid,path,web):
        code = web.get("error_code")
        if code not in ("USER_CANCELED","MANUAL_CONFIRMED_FAILED") or web.get("delivery_state") == "delivered":
            return
        k = "notice:"+jid
        old = self.get(k,{})
        if old.get("done"):
            return "delivered"
        if old.get("after",0) > time.time():
            return "failed"
        attempt = old.get("attempt",0)+1
        self.put(k,{"attempt":attempt,"after":time.time()+min(900,30*2**min(attempt-1,5))})
        if code == "USER_CANCELED":
            # The local cancel endpoint retries its stored H3 notification on repeated calls.
            reply = await self.request(self.local,"POST",path+"/cancel?confirm_cancel=true")
            if reply["web"].get("delivery_state") != "delivered":
                return "failed"
        else:
            p = await self.request(self.hub,"GET",f"/agent/jobs/{jid}")
            f = p["fields"]
            validate_callback(f["result_push_url"])
            # Use a separate client so the manager's API key never goes to the callback.
            target = f["result_push_url"]
            async with httpx.AsyncClient(trust_env=False, timeout=20, verify=service_tls()) as callback:
                resp = await callback.post(target,headers=callback_headers(f.get("result_push_token")),
                    data={"status":"failed","error_code":code,"error_message":"操作者已确认任务失败"})
                resp.raise_for_status()
        self.put(k,{"done":True})
        return "delivered"

    async def report(self,jid,**values):
        await self.request(self.hub,"POST",f"/agent/jobs/{jid}/report",json=values)

    async def process(self,item):
        jid = item["id"]
        path = "/api/v1/videos/generations/" + jid
        async with self.job_slots:
            res = await self.local.get(path)
            marker = self.get("submit:"+jid)
            previous = json.loads(item["snapshot"])
            if res.status_code == 404:
                if item.get("cancel_requested"):
                    if previous.get("accepted") and not marker:
                        self.put("submit:"+jid,"accepted")
                    await self.command(jid,path,missing=True)
                    return
                if marker or previous.get("accepted"):
                    await self.report(jid,status="needs_review",error_code="LOCAL_JOB_UNCONFIRMED",
                                      error_message="原节点缺少任务记录，需核对原生成记录")
                    return
                payload = await self.request(self.hub,"GET",f"/agent/jobs/{jid}")
                self.put("idem:"+jid,payload["fields"]["idempotency_key"])
                await self.create(jid,payload)
                res = await self.local.get(path)
            res.raise_for_status()
            local = res.json()
            web = local["web"]
            idem = self.get("idem:"+jid)
            if not idem or not self.get("callback:"+jid):
                payload = await self.request(self.hub,"GET",f"/agent/jobs/{jid}")
                idem = payload["fields"]["idempotency_key"]
                if web.get("idempotency_key") == idem:
                    f = payload["fields"]
                    self.put("callback:"+jid,callback_digest(f["result_push_url"],f.get("result_push_token")))
                    self.put("idem:"+jid,idem)
            if web.get("idempotency_key") != idem:
                await self.report(jid,status="needs_review",error_code="LOCAL_ID_CONFLICT",
                                  error_message="本机已有同名任务，幂等键不符")
                return
            if marker != "accepted":
                self.put("submit:"+jid,"accepted")
            status = "failed" if local["status"] == "stopped" else local["status"]
            delivery_state = web.get("delivery_state") or ""
            if status == "failed":
                delivery_state = await self.terminal_notice(jid,path,web) or delivery_state
            await self.report(jid,status=status,accepted=True,submit_mode=web.get("submit_mode") or "",
                error_code=web.get("error_code") or "", error_message=(local.get("error_message") or "")[:500],
                account_id=local.get("account_id") or "", delivery_state=delivery_state,
                delivery_attempts=web.get("delivery_attempts") or 0,
                delivery_next_retry_at=web.get("delivery_next_retry_at") or "")
        if item.get("has_command"):
            await self.command(jid,path)
        await self.delivery(jid,path,web,status)

    async def tick(self):
        accepting = await self.heartbeat()
        if self.observe_only:
            return
        if accepting:
            offer = await self.request(self.hub,"POST","/agent/claim")
            if offer["job_id"]:
                await self.request(self.hub,"POST","/agent/begin/"+offer["job_id"])
        for jid, task in list(self.tasks.items()):
            if task.done():
                try:
                    task.result()
                except Exception as exc:
                    LOG.warning("任务 %s 等待恢复 (%s)",jid,type(exc).__name__)
                del self.tasks[jid]
        work = await self.request(self.hub,"GET","/agent/work")
        for item in work:
            if item["id"] not in self.tasks:
                self.tasks[item["id"]] = asyncio.create_task(self.process(item))

    async def run(self,once=False):
        delay = 2
        while True:
            try:
                await self.tick()
                if once:
                    await asyncio.gather(*self.tasks.values())
                    return
                delay = 2
            except (httpx.HTTPError,ValueError,KeyError) as exc:
                if once:
                    raise
                LOG.warning("连接暂不可用，%s 秒后重试 (%s)",delay,type(exc).__name__)
                delay = min(30, delay*2)
            await asyncio.sleep(delay)


async def controlled_run(path, once=False, observe_only=False):
    status_path = path.with_name("agent-runtime.json")
    config = read_json(path)
    active = bool(config.get("auto_connect", True))
    removed = False
    last_heartbeat = read_json(status_path).get("last_heartbeat", 0)
    agent = None
    identity = None
    cmd = None
    retry_at = 0
    delay = 2

    def publish(state, error=""):
        write_json(status_path, dict(state=state, updated=time.time(), last_heartbeat=last_heartbeat,
                                     command=cmd, error=error, center_paused=getattr(agent,"center_paused",False)))

    async def close_clients():
        if agent:
            for task in agent.tasks.values():
                task.cancel()
            await asyncio.gather(*agent.tasks.values(),return_exceptions=True)
            await agent.hub.aclose()
            await agent.local.aclose()
            agent.store.close()

    try:
        while True:
            config = read_json(path)
            current = (hub_url(config_hub_url(config)),config.get("local_key") or os.getenv("DOUBAO_LOCAL_API_KEY",""))
            if identity != current:
                await close_clients()
                hub = httpx.AsyncClient(base_url=current[0],trust_env=False,timeout=12,verify=service_tls())
                local = httpx.AsyncClient(base_url=manager_url(),headers={"X-API-Key":current[1]} if current[1] else {},trust_env=False,timeout=15)
                agent = Agent(hub,local,journal_path(config,path.parent),config.get("name") or socket.gethostname())
                if identity is not None:
                    last_heartbeat = 0
                identity = current
                removed = False
                retry_at = 0
            cmd = config.get("command_id")
            if cmd and cmd != agent.get("control_command"):
                active = config["command"] == "connect"
                removed = False
                retry_at = 0
                delay = 2
                agent.put("control_command",cmd)
                if not active and agent.last_heartbeat:
                    agent.auto_accept = False
                    try:
                        await asyncio.wait_for(agent.heartbeat(),timeout=3)
                        last_heartbeat = agent.last_heartbeat
                    except (httpx.HTTPError, TimeoutError, ValueError, KeyError):
                        pass
            agent.name = config.get("name") or socket.gethostname()
            agent.observe_only = observe_only or bool(config.get("observe_only",False))
            agent.auto_accept = config.get("auto_accept",True)
            agent.auto_return = config.get("auto_return",True)
            if not active or removed:
                if agent.tasks:
                    for task in agent.tasks.values():
                        task.cancel()
                    await asyncio.gather(*agent.tasks.values(),return_exceptions=True)
                    agent.tasks.clear()
                if removed:
                    publish("removed", NODE_ACCESS_ERRORS[410])
                else:
                    publish("disconnected")
            elif time.monotonic() >= retry_at:
                try:
                    await agent.tick()
                    last_heartbeat = agent.last_heartbeat
                    publish("connected")
                    delay = 2
                except (httpx.HTTPError,ValueError,KeyError) as exc:
                    last_heartbeat = agent.last_heartbeat or last_heartbeat
                    code = exc.response.status_code if isinstance(exc,httpx.HTTPStatusError) else None
                    heartbeat_error = code is not None and exc.request.url.path.endswith("/agent/heartbeat")
                    removed = heartbeat_error and code == 410
                    state = "reconnecting"
                    if removed:
                        state = "removed"
                    elif heartbeat_error and code == 423:
                        state = "pending_approval"
                    message = NODE_ACCESS_ERRORS.get(code) if heartbeat_error else None
                    if heartbeat_error and code == 409 and exc.response.headers.get("X-Hub-Error") == "node-name-in-use":
                        message = "电脑名称已被使用，请在管理工具中更换名称后重新连接"
                    if message is None:
                        message = f"调度中心请求失败（HTTP {code}）" if code else "调度中心暂不可用"
                    publish(state, message)
                    retry_at = time.monotonic()+delay
                    delay = min(delay*2,30)
                    if once:
                        raise
            if once:
                await asyncio.gather(*agent.tasks.values())
                return
            await asyncio.sleep(2)
    finally:
        await close_clients()
        publish("disconnected")


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config",type=Path,required=True)
    parser.add_argument("--once",action="store_true")
    parser.add_argument("--observe-only",action="store_true")
    args = parser.parse_args()
    state = args.config.resolve().parent
    log = RotatingFileHandler(state/"agent.log",maxBytes=2_000_000,backupCount=3,encoding="utf-8")
    log.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(log)
    LOG.propagate = False
    with single_instance(state/"agent.lock"):
        await controlled_run(args.config.resolve(),args.once,args.observe_only)


if __name__ == "__main__":
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s",level=logging.INFO)
    asyncio.run(main())
