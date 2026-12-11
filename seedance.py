"""Ark-compatible video generation backed by the Hub's existing node queue."""
import asyncio
import base64
import binascii
import http.client
import json
import logging
import os
import re
import secrets
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

import billing
from db import db, digest, home, insert_job
from media import MAX_IMAGE, image_mime
from seedance_http import parse_url, request_url

TASKS = "/api/v3/contents/generations/tasks"
MAX_VIDEO = 512 * 1024 * 1024
ACTIVE = ("queued", "running")
NETWORK_ERRORS = (HTTPException, OSError, http.client.HTTPException, UnicodeError)
log = logging.getLogger(__name__)


def error_response(status, message):
    codes = {401: "AuthenticationError", 402: "InsufficientBalance", 404: "ResourceNotFound", 409: "OperationDenied",
             413: "RequestTooLarge"}
    return JSONResponse({"error": {"code": codes.get(status, "InvalidParameter"), "message": str(message)}},
                        status_code=status)


class ArkRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def route(request):
            try:
                return await handle(request)
            except RequestValidationError as exc:
                first = exc.errors()[0]
                return error_response(400, ".".join(map(str, first["loc"])) + " " + first["msg"])
            except HTTPException as exc:
                return error_response(400 if exc.status_code == 422 else exc.status_code, exc.detail)
        return route


router = APIRouter(route_class=ArkRoute)
bearer = HTTPBearer(auto_error=False)


def caller(auth: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if auth:
        with db() as c:
            row = c.execute("SELECT id FROM billing_accounts WHERE key_hash=?", (digest(auth.credentials),)).fetchone()
            if row:
                return row["id"]
    raise HTTPException(401, "请使用 Hub 签发的调用方密钥")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def omit_null_options(cls, value):
        # Ark's SDK serializes omitted optional parameters as JSON null.
        if isinstance(value, dict):
            return {key: item for key, item in value.items() if item is not None}
        return value


class Text(Input):
    type: Literal["text"]
    text: str = Field(max_length=10000)


class ImageURL(Input):
    url: str = Field(min_length=1, max_length=4 * MAX_IMAGE // 3 + 64)


class ImageInput(Input):
    type: Literal["image_url"]
    image_url: ImageURL
    role: Literal["first_frame", "last_frame", "reference_image"] = "first_frame"


class Creation(Input):
    model: str = Field(min_length=1, max_length=64)
    content: list[Annotated[Text | ImageInput, Field(discriminator="type")]] = Field(min_length=1, max_length=20)
    callback_url: str | None = Field(None, max_length=2048)
    ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "adaptive"] = "16:9"
    duration: int = Field(5, ge=1, le=60)
    execution_expires_after: int = Field(172800, ge=3600, le=259200)
    service_tier: Literal["default"] = "default"
    return_last_frame: Literal[False] = False
    draft: Literal[False] = False
    output_format: Literal["mp4"] = "mp4"
    safety_identifier: str | None = Field(None, max_length=64)
    seed: Literal[-1] = -1
    omni_reference_task_type: Literal["auto", "reference"] = "auto"


def read_image(source):
    if source.startswith("data:"):
        prefix, _, encoded = source.partition(",")
        if prefix.lower() not in ("data:image/png;base64", "data:image/jpeg;base64", "data:image/webp;base64"):
            raise HTTPException(400, "不支持此图片 data URL")
        try:
            return base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(400, "无效的 Base64 图片")
    try:
        return request_url(source)
    except (OSError, http.client.HTTPException, UnicodeError):
        raise HTTPException(400, "读取图片 URL 失败")


def inputs(body):
    prompt = "\n".join(item.text for item in body.content if isinstance(item, Text)).strip()
    images = [item for item in body.content if isinstance(item, ImageInput)]
    roles = sorted(item.role for item in images)
    if not roles:
        mode = "text2video"
    elif roles == ["first_frame"]:
        mode = "image2video"
    elif roles == ["first_frame", "last_frame"]:
        mode = "first_last_frame"
    elif len(roles) <= 9 and set(roles) == {"reference_image"}:
        mode = "reference_images"
    else:
        raise HTTPException(400, "图片角色组合无效")
    if len(prompt) > 10000 or (not prompt and not images):
        raise HTTPException(400, "请输入有效的提示词或图片")
    # Older Ark clients append parameters to the prompt instead of using JSON fields.
    overrides = {}
    suffix = re.compile(r"(?:^|\s)--(ratio|rt|duration|dur|resolution|rs|watermark|wm|seed|camera_fixed|cf)\s+(\S+)\s*$")
    while match := suffix.search(prompt):
        name = {"rt": "ratio", "dur": "duration", "rs": "resolution", "wm": "watermark",
                "cf": "camera_fixed"}.get(match[1], match[1])
        if name not in body.model_fields_set:
            if name == "seed" and match[2] == "-1":
                pass
            elif name in ("ratio", "duration"):
                overrides.setdefault(name, match[2])
            else:
                raise HTTPException(400, f"执行节点不支持提示词参数 --{name}")
        prompt = prompt[:match.start()].rstrip()
    if overrides:
        try:
            body = Creation.model_validate({**body.model_dump(), **overrides})
        except ValidationError:
            raise HTTPException(400, "提示词中的时长或宽高比无效")
    if not images and not prompt:
        raise HTTPException(400, "缺少提示词")
    files = []
    for item in images:
        data = read_image(item.image_url.url)
        field = "reference" if item.role == "reference_image" else item.role
        files.append((field, image_mime(data), data))
    # The local execution API requires a non-empty prompt even for image-only input.
    return prompt or "根据输入图像生成视频", mode, files, body.ratio, body.duration


def public_base():
    base = os.getenv("HUB_SEEDANCE_BASE_URL")
    if base:
        return base.rstrip("/")
    host = os.getenv("HUB_HOST", "127.0.0.1")
    host = {"*": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    authority = f"[{host}]" if ":" in host else host
    return f"http://{authority}:{os.getenv('HUB_PORT', '8771')}"


def replay_submission(c, owner, key, fingerprint):
    row = c.execute("""SELECT t.id,b.request_hash FROM billing_jobs b JOIN seedance_tasks t ON t.job=b.job
                       WHERE b.account=? AND b.request_key=?""", (owner, key)).fetchone()
    if row and row["request_hash"] != fingerprint:
        raise HTTPException(409, "同一 Idempotency-Key 已用于另一份请求")
    return row["id"] if row else None


@router.post(TASKS)
def create(body: Creation, owner: int = Depends(caller),
           idempotency_key: str | None = Header(None, min_length=1, max_length=128)):
    fingerprint = None
    if idempotency_key:
        fingerprint = digest(body.model_dump_json())
        with db() as c:
            replay = replay_submission(c, owner, idempotency_key, fingerprint)
        if replay:
            return {"id": replay}
    if body.callback_url:
        parse_url(body.callback_url)
    prompt, mode, files, ratio, duration = inputs(body)
    number = str(secrets.randbits(100) + 1)
    jid, task_id = "job_" + number, "cgt-" + number
    base = public_base()
    node_base = os.getenv("HUB_SEEDANCE_UPLOAD_BASE_URL", base).rstrip("/")
    # Node managers use display names for built-in models.
    model = body.model
    known = re.fullmatch(r"doubao-seedance-(2-[05])(?:-(fast|mini|flash))?(?:-[0-9]{6})?", model)
    if known:
        model = "Seedance " + known[1].replace("-", ".")
        if known[2]:
            model += " " + known[2].title()
    fields = dict(model=model, prompt=prompt, task_name=prompt[:160], mode=mode,
                  ratio=ratio, duration=duration, submit_mode="auto", auto_start=True,
                  result_push_url=node_base + "/api/v1/doubao-results/" + number,
                  result_push_token=secrets.token_urlsafe(32))
    now = int(time.time())
    with db(True) as c:
        if idempotency_key:
            replay = replay_submission(c, owner, idempotency_key, fingerprint)
            if replay:
                return {"id": replay}
        insert_job(c, jid, "seedance-" + number, digest(task_id), fields, files)
        billing.charge(c, owner, jid, duration, "Seedance")
        c.execute("""INSERT INTO seedance_tasks(id,job,owner,model,callback,base,download_key,status,
                     created,updated,expires_after,safety_identifier) VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?)""",
                  (task_id, jid, f"account:{owner}", body.model, body.callback_url, base, secrets.token_urlsafe(32),
                   now, now, body.execution_expires_after, body.safety_identifier))
        if idempotency_key:
            c.execute("UPDATE billing_jobs SET request_key=?,request_hash=? WHERE job=?",
                      (idempotency_key, fingerprint, jid))
        enqueue(c, task_id)
    return {"id": task_id}


TASK_SELECT = """SELECT t.*, j.duration, json_extract(j.fields,'$.ratio') AS ratio
                 FROM seedance_tasks t JOIN jobs j ON j.id=t.job"""


def snapshot(row):
    result = dict(id=row["id"], model=row["model"], status=row["status"], created_at=row["created"],
                  updated_at=row["updated"], error=json.loads(row["error"]) if row["error"] else None,
                  execution_expires_after=row["expires_after"], service_tier="default")
    if row["safety_identifier"] is not None:
        result["safety_identifier"] = row["safety_identifier"]
    if row["status"] == "succeeded":
        result["output_format"] = "mp4"
        result.update(duration=row["duration"], ratio=row["ratio"], content={"video_url":
                      f"{row['base']}/api/v3/media/{row['id']}/{row['download_key']}.mp4"})
    return result


def enqueue(c, task_id):
    row = c.execute(TASK_SELECT + " WHERE t.id=?", (task_id,)).fetchone()
    if row["callback"] and row["status"] != "cancelled":
        c.execute("INSERT INTO seedance_notifications(task,body) VALUES(?,?)",
                  (task_id, json.dumps(snapshot(row))))


def transition(c, jid, status, error=None):
    changed = c.execute("""UPDATE seedance_tasks SET status=?,updated=?,error=? WHERE job=?
                           AND status IN ('queued','running') AND status!=? RETURNING id""",
                        (status, int(time.time()), json.dumps(error) if error else None, jid, status)).fetchone()
    if changed:
        if status == "cancelled":
            billing.confirm_cancel(c, jid)
        enqueue(c, changed["id"])


def record_failure(c, jid, code, message):
    if code == "USER_CANCELED":
        transition(c, jid, "cancelled")
    else:
        transition(c, jid, "failed", {"code": code or "GenerationFailed", "message": message or "生成失败"})


def require_legacy_job(c, jid):
    if c.execute("SELECT 1 FROM seedance_tasks WHERE job=?", (jid,)).fetchone():
        raise HTTPException(404, "任务不存在")


def owned(c, task_id, owner):
    row = c.execute(TASK_SELECT + " WHERE t.id=? AND t.owner=? AND NOT hidden", (task_id, f"account:{owner}")).fetchone()
    if not row:
        raise HTTPException(404, "任务不存在")
    return row


@router.get("/api/v3/usage")
def caller_usage(offset: int = Query(0, ge=0), owner: int = Depends(caller)):
    with db() as c:
        c.execute("BEGIN")
        return billing.usage(c, owner, offset)


@router.get(TASKS + "/{task_id}")
def get_task(task_id: str, owner: int = Depends(caller)):
    with db() as c:
        return snapshot(owned(c, task_id, owner))


@router.get(TASKS)
def list_tasks(owner: int = Depends(caller), page_num: int = Query(1, ge=1, le=2147483647),
               page_size: int = Query(20, ge=1, le=500), status: str | None = Query(None, alias="filter.status"),
               model: str | None = Query(None, alias="filter.model"), tier: str | None = Query(None, alias="filter.service_tier"),
               ids: list[str] = Query(default=[], alias="filter.task_ids", max_length=500)):
    where, params = ["t.owner=?", "NOT t.hidden"], [f"account:{owner}"]
    for column, value in (("t.status", status), ("t.model", model), ("'default'", tier)):
        if value is not None:
            where.append(column + "=?")
            params.append(value)
    if ids:
        where.append("t.id IN (" + ",".join("?" for _ in ids) + ")")
        params.extend(ids)
    clause = " WHERE " + " AND ".join(where)
    with db() as c:
        c.execute("BEGIN")
        total = c.execute("SELECT count(*) FROM seedance_tasks t" + clause, params).fetchone()[0]
        rows = c.execute(TASK_SELECT + clause + " ORDER BY t.created DESC,t.rowid DESC LIMIT ? OFFSET ?",
                         [*params, page_size, (page_num - 1) * page_size])
        return {"total": total, "items": [snapshot(row) for row in rows]}


@router.delete(TASKS + "/{task_id}")
def delete_task(task_id: str, owner: int = Depends(caller)):
    with db(True) as c:
        row = owned(c, task_id, owner)
        if row["status"] == "running":
            raise HTTPException(409, "运行中的任务无法取消")
        if row["status"] == "queued":
            c.execute("""UPDATE jobs SET phase='closed',status='failed',settled=1,node=NULL,
                         snapshot='{"error_code":"USER_CANCELED"}' WHERE id=?""", (row["job"],))
            billing.request_cancel(c, row["job"], "client")
            transition(c, row["job"], "cancelled")
        else:
            c.execute("UPDATE seedance_tasks SET hidden=1 WHERE id=?", (task_id,))
    return {}


def video_path(task_id):
    return home() / "seedance-videos" / (task_id + ".mp4")


@router.get("/api/v3/media/{task_id}/{key}.mp4")
def download(task_id: str, key: str):
    with db() as c:
        row = c.execute("""SELECT download_key FROM seedance_tasks WHERE id=? AND status='succeeded'
                           AND NOT hidden AND updated>?""", (task_id, int(time.time()) - 86400)).fetchone()
    if not row or not secrets.compare_digest(key.encode(), row["download_key"].encode()):
        raise HTTPException(404, "下载链接无效或已到期")
    return FileResponse(video_path(task_id), media_type="video/mp4",
                        headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


def upload_task(c, number, token):
    row = c.execute("""SELECT t.id,t.status,j.phase,json_extract(j.fields,'$.result_push_token') AS token
                       FROM seedance_tasks t JOIN jobs j ON j.id=t.job WHERE t.job=?""", ("job_" + number,)).fetchone()
    if not row or not secrets.compare_digest(token.encode(), row["token"].encode()):
        raise HTTPException(403, "回传凭据无效")
    if row["phase"] != "bound":
        raise HTTPException(409, "任务尚未绑定节点")
    return row


def save_video(source, task_id, number, token):
    path = video_path(task_id)
    path.parent.mkdir(exist_ok=True, mode=0o700)
    dest = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(dest.name)
    try:
        with dest:
            size = 0
            while chunk := source.read(1024 * 1024):
                if size == 0 and chunk[4:8] != b"ftyp":
                    raise HTTPException(400, "需要 MP4 视频")
                size += len(chunk)
                if size > MAX_VIDEO:
                    raise HTTPException(413, "视频超出大小限制")
                dest.write(chunk)
            if size == 0:
                raise HTTPException(400, "空视频")
        with db(True) as c:
            row = upload_task(c, number, token)
            if row["status"] == "succeeded":
                return
            if row["status"] not in ACTIVE:
                raise HTTPException(409, "任务已结束")
            tmp.replace(path)
            jid = "job_" + number
            transition(c, jid, "succeeded")
            c.execute("UPDATE jobs SET status='downloaded',delivery='delivered',settled=1 WHERE id=?", (jid,))
    finally:
        tmp.unlink(missing_ok=True)


@router.post("/api/v1/doubao-results/{number}")
async def receive(number: str, request: Request):
    token = request.headers.get("X-Doubao-Push-Token", "")
    with db() as c:
        row = upload_task(c, number, token)
    async with request.form(max_files=1, max_fields=32, max_part_size=65536) as form:
        if form.get("status") in ("failed", "canceled", "cancelled"):
            code = "USER_CANCELED" if form["status"] != "failed" else str(form.get("error_code", ""))[:100]
            with db(True) as c:
                record_failure(c, "job_" + number, code,
                               str(form.get("error_message", ""))[:500])
        else:
            video = form.get("file")
            if not isinstance(video, UploadFile):
                raise HTTPException(400, "缺少视频文件")
            await run_in_threadpool(save_video, video.file, row["id"], number, token)
    return {"code": 200, "message": "success", "data": {"id": number}}


def maintain_tasks():
    now = int(time.time())
    with db() as c:
        expired = list(c.execute("""SELECT job FROM seedance_tasks WHERE status IN ('queued','running')
                                    AND created+expires_after<=? LIMIT 100""", (now,)))
        obsolete = list(c.execute("""SELECT id FROM seedance_tasks WHERE status='succeeded' AND media_removed=0
                                     AND (hidden OR updated<=?) LIMIT 100""", (now-86400,)))
    if not expired and not obsolete:
        return
    with db(True) as c:
        for row in expired:
            jid = row["job"]
            task = c.execute("""SELECT j.phase FROM jobs j JOIN seedance_tasks t ON t.job=j.id
                                WHERE j.id=? AND t.status IN ('queued','running')""", (jid,)).fetchone()
            if not task:
                continue
            transition(c, jid, "expired", {"code": "TaskExpired", "message": "任务超过执行期限"})
            if task["phase"] == "bound":
                c.execute("""INSERT INTO commands(job,action,created) SELECT ?,'cancel',?
                             WHERE NOT EXISTS (SELECT 1 FROM commands WHERE job=? AND state IN ('pending','running'))""",
                          (jid, now, jid))
            else:
                c.execute("UPDATE jobs SET phase='closed',node=NULL WHERE id=?", (jid,))
            c.execute("UPDATE jobs SET status='failed',settled=1 WHERE id=?", (jid,))
        for row in obsolete:
            video_path(row["id"]).unlink(missing_ok=True)
            c.execute("UPDATE seedance_tasks SET media_removed=1 WHERE id=?", (row["id"],))


def deliver_one():
    # A lease recovers an interrupted POST; receivers may see the same snapshot again.
    now = time.time()
    with db(True) as c:
        row = c.execute("""SELECT n.*, t.callback FROM seedance_notifications n JOIN seedance_tasks t ON t.id=n.task
                           WHERE n.due<=? AND NOT EXISTS (SELECT 1 FROM seedance_notifications p
                           WHERE p.task=n.task AND p.id<n.id) ORDER BY n.id LIMIT 1""", (now,)).fetchone()
        if not row:
            return False
        lease = now + 60
        c.execute("UPDATE seedance_notifications SET due=? WHERE id=?", (lease, row["id"]))
    try:
        request_url(row["callback"], row["body"].encode())
    except NETWORK_ERRORS:
        terminal = json.loads(row["body"])["status"] in ("succeeded", "failed", "expired")
        if terminal and row["attempts"] < 3:
            with db(True) as c:
                c.execute("""UPDATE seedance_notifications SET attempts=attempts+1,due=? WHERE id=? AND due=?""",
                          (time.time() + 2 ** row["attempts"], row["id"], lease))
            return True
        log.warning("Seedance 回调投递失败 task=%s", row["task"])
    with db(True) as c:
        c.execute("DELETE FROM seedance_notifications WHERE id=? AND due=?", (row["id"], lease))
    return True


@asynccontextmanager
async def notification_worker():
    stop = asyncio.Event()

    async def run():
        next_maintenance = 0
        while not stop.is_set():
            try:
                if time.monotonic() >= next_maintenance:
                    await asyncio.to_thread(maintain_tasks)
                    next_maintenance = time.monotonic() + 5
                if await asyncio.to_thread(deliver_one):
                    continue
            except Exception:
                log.exception("Seedance 后台任务处理失败")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)

    worker = asyncio.create_task(run())
    try:
        yield
    finally:
        stop.set()
        await worker
