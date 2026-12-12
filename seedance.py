"""Ark-compatible video generation backed by the Hub's existing node queue."""
import asyncio
import hashlib
import hmac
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
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

import result_storage
import gateway
import model_catalog
import input_media
import billing
from db import db, digest, event, home, insert_job
from media import MAX_IMAGE
from seedance_http import parse_url, request_url

TASKS = "/api/v3/contents/generations/tasks"
MAX_VIDEO = 512 * 1024 * 1024
ACTIVE = ("queued", "running")
NETWORK_ERRORS = (HTTPException, OSError, http.client.HTTPException, UnicodeError)
log = logging.getLogger(__name__)


def error_response(status, message):
    codes = {401: "AuthenticationError", 402: "InsufficientBalance", 404: "ResourceNotFound", 409: "OperationDenied",
             403: "AccessDenied", 429: "RateLimitExceeded", 503: "ServiceUnavailable",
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


def caller(request: Request, auth: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if auth:
        return gateway.authenticate(request, auth.credentials)
    raise HTTPException(401, "请使用 Hub 签发的调用方密钥")


@router.get("/api/v3/models")
def models(owner: int = Depends(caller)):
    with db() as c:
        policy = gateway.active_policy(c, owner)
        ids = sorted({p["id"] for p in model_catalog.available(c) if gateway.allowed(policy, p["id"])})
    return {"object":"list", "data":[{"id": model, "object":"model", "owned_by":"doubao-hub"} for model in ids]}


@router.get("/platform/v1/callback-signing-key")
def signing_key(owner: int = Depends(caller)):
    with db() as c:
        return JSONResponse({"secret":gateway.callback_secret(c, owner)}, headers={"Cache-Control":"no-store"})


@router.post("/platform/v1/assets")
async def upload_asset(request: Request, owner: int = Depends(caller)):
    async with request.form(max_files=1, max_fields=0) as form:
        item = form.get("file")
        if not isinstance(item, UploadFile):
            raise HTTPException(400, "需要 multipart 文件字段 file")
        kind = (item.content_type or "").split("/")[0]
        if kind not in ("audio", "image", "video"):
            raise HTTPException(400, "请声明音频、图片或视频 MIME")
        data = await item.read((MAX_IMAGE if kind == "image" else input_media.MAX_AV) + 1)
    mime = await run_in_threadpool(input_media.inspect_media, data, kind)
    asset = secrets.token_urlsafe(24)
    with db(True) as c:
        gateway.active_policy(c, owner)
        c.execute("INSERT INTO uploaded_assets VALUES(?,?,?,?,?)", (asset, owner, mime, data, int(time.time())))
    return {"id":asset,"url": public_base()+"/platform/v1/assets/"+asset, "mime_type":mime, "bytes":len(data)}


@router.get("/platform/v1/assets/{asset}")
def get_asset(asset: str, owner: int = Depends(caller)):
    with db() as c:
        row = c.execute("SELECT mime,body FROM uploaded_assets WHERE id=? AND account=?", (asset,owner)).fetchone()
        if not row:
            raise HTTPException(404, "素材不存在")
        return Response(row["body"], media_type=row["mime"], headers={"Cache-Control":"private, no-store"})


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


class MediaURL(Input):
    url: str = Field(min_length=1, max_length=4 * ((input_media.MAX_AV + 2) // 3) + 64)


class VideoInput(Input):
    type: Literal["video_url"]
    video_url: MediaURL
    role: Literal["reference_video"]


class AudioInput(Input):
    type: Literal["audio_url"]
    audio_url: MediaURL
    role: Literal["reference_audio"]


class Creation(Input):
    model: gateway.ModelID
    content: list[Annotated[Text | ImageInput | VideoInput | AudioInput, Field(discriminator="type")]] = Field(min_length=1, max_length=20)
    callback_url: str | None = Field(None, max_length=2048)
    ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "adaptive"] = "16:9"
    duration: int = Field(5, ge=1, le=60)
    execution_expires_after: int = Field(172800, ge=3600, le=259200)
    resolution: model_catalog.Resolution | None = None
    generate_audio: bool | None = Field(None, strict=True)
    watermark: bool | None = Field(None, strict=True)
    service_tier: Literal["default"] = "default"
    return_last_frame: Literal[False] = False
    draft: Literal[False] = False
    output_format: Literal["mp4"] = "mp4"
    safety_identifier: str | None = Field(None, max_length=64)
    seed: Literal[-1] = -1
    omni_reference_task_type: Literal["auto", "reference"] = "auto"


def inputs(body, prompt_parameters=None):
    prompt = "\n".join(item.text for item in body.content if isinstance(item, Text)).strip()
    media = [item for item in body.content if not isinstance(item, Text)]
    roles = sorted(item.role for item in media)
    if not roles:
        mode = "text2video"
    elif roles == ["first_frame"]:
        mode = "image2video"
    elif roles == ["first_frame", "last_frame"]:
        mode = "first_last_frame"
    elif len(roles) <= 9 and set(roles) == {"reference_image"}:
        mode = "reference_images"
    elif (set(roles) <= {"reference_image","reference_video","reference_audio"}
          and roles.count("reference_image") <= 9 and roles.count("reference_video") <= 3
          and roles.count("reference_audio") <= 3 and len(roles) <= 12
          and any(role != "reference_audio" for role in roles)):
        mode = "omni_reference"
    else:
        raise HTTPException(400, "素材角色组合或数量无效")
    if body.omni_reference_task_type == "reference" and mode not in ("reference_images", "omni_reference"):
        raise HTTPException(400, "reference 任务需要参考素材")
    if len(prompt) > 10000 or (not prompt and not media):
        raise HTTPException(400, "请输入有效的提示词或素材")
    # Older Ark clients append parameters to the prompt instead of using JSON fields.
    overrides = {}
    suffix = re.compile(r"(?:^|\s)--(ratio|rt|duration|dur|resolution|rs|watermark|wm|seed|camera_fixed|cf)\s+(\S+)\s*$")
    while match := suffix.search(prompt):
        name = {"rt": "ratio", "dur": "duration", "rs": "resolution", "wm": "watermark",
                "cf": "camera_fixed"}.get(match[1], match[1])
        if name not in body.model_fields_set:
            if name == "seed" and match[2] == "-1":
                pass
            elif name in ("ratio", "duration", "resolution"):
                overrides.setdefault(name, match[2])
            elif name == "watermark" and match[2] in ("true","false"):
                overrides.setdefault(name, match[2] == "true")
            else:
                raise HTTPException(400, f"执行节点不支持提示词参数 --{name}")
        prompt = prompt[:match.start()].rstrip()
    if prompt_parameters is not None:
        prompt_parameters.update(overrides)
    if overrides:
        try:
            body = Creation.model_validate({**body.model_dump(), **overrides})
        except ValidationError:
            raise HTTPException(400, "提示词中的时长或宽高比无效")
    if not media and not prompt:
        raise HTTPException(400, "缺少提示词")
    needs = dict(model=body.model, mode=mode, duration=body.duration, ratio=body.ratio)
    needs.update(body.model_dump(include={"resolution", "generate_audio", "watermark"}, exclude_none=True))
    return prompt or "根据输入素材生成视频", needs


def media_sources(body):
    for item in body.content:
        if not isinstance(item, Text):
            kind = item.type.split("_")[0]
            yield item.role, kind, getattr(item, item.type).url


def materialize(body, owner, base):
    files, size = [], 0
    for role, kind, source in media_sources(body):
        mime, data = input_media.read(source, kind, owner, base)
        size += len(data)
        if size > input_media.MAX_TOTAL:
            raise HTTPException(413, "素材总量超出限制")
        files.append(("reference" if role == "reference_image" else role, mime, data))
    return files


def input_signature(secret, seq):
    return hmac.new(secret.encode(), f"input/{seq}".encode(), hashlib.sha256).hexdigest()


@router.get("/platform/v1/inputs/{task_id}/{seq}/{signature}")
def worker_input(task_id: str, seq: int, signature: str):
    with db() as c:
        row = c.execute("""SELECT t.job,t.download_key FROM seedance_tasks t JOIN jobs j ON t.job=j.id
                           WHERE t.id=? AND j.phase='bound'
                           AND t.status='running' AND t.created+t.expires_after>?""", (task_id,time.time())).fetchone()
        if not row or not secrets.compare_digest(signature.encode(),input_signature(row["download_key"],seq).encode()):
            raise HTTPException(404, "素材链接无效")
        asset = c.execute("SELECT mime,body FROM assets WHERE job=? AND seq=?", (row["job"],seq)).fetchone()
        if not asset:
            raise HTTPException(404, "素材不存在")
        return Response(asset["body"],media_type=asset["mime"], headers={"Cache-Control":"private, no-store"})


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


def task_number():
    return str(secrets.randbits(100) + 1)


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
    prompt_parameters = {}
    prompt, needs = inputs(body, prompt_parameters)
    with db() as c:
        model_catalog.validate(c, needs)
        if not gateway.allowed(gateway.active_policy(c, owner), body.model):
            raise HTTPException(403, "密钥没有此模型的使用权限")
    base = public_base()
    sources = list(media_sources(body))
    for _, kind, source in sources:
        asset = input_media.asset_id(source, base)
        if asset is not None:
            with db() as c:
                stored = c.execute("SELECT mime FROM uploaded_assets WHERE id=? AND account=?", (asset,owner)).fetchone()
            if not stored:
                raise HTTPException(404, "素材不存在")
            if not stored["mime"].startswith(kind + "/"):
                raise HTTPException(400, "素材类型不匹配")
        elif not source.startswith("data:"):
            parse_url(source)
    number = task_number()
    jid, task_id = "job_" + number, "cgt-" + number
    node_base = os.getenv("HUB_SEEDANCE_UPLOAD_BASE_URL", base).rstrip("/")
    fields = dict(**needs, prompt=prompt, task_name=prompt[:160], submit_mode="auto", auto_start=True,
                  result_push_url=node_base + "/worker/results/" + number,
                  result_push_token=secrets.token_urlsafe(32))
    now = int(time.time())
    with db(True) as c:
        if idempotency_key:
            replay = replay_submission(c, owner, idempotency_key, fingerprint)
            if replay:
                return {"id": replay}
        gateway.admit(c, owner, needs["duration"], body.model)
        model_catalog.validate(c, needs)
        insert_job(c, jid, "seedance-" + number, digest(task_id), fields, [])
        defaults = body.model_dump(exclude=body.model_fields_set | prompt_parameters.keys(), exclude_none=True)
        sources_record = {"defaults": defaults, "prompt_parameters": prompt_parameters}
        c.execute("INSERT INTO generation_requests(job,request,requirements,parameter_sources,reference_count) VALUES(?,?,?,?,?)",
                  (jid, body.model_dump_json(exclude_unset=True), json.dumps(needs), json.dumps(sources_record),len(sources)))
        if sources:
            c.execute("UPDATE jobs SET phase='preparing' WHERE id=?", (jid,))
        billing.charge(c, owner, jid, needs["duration"], "Seedance")
        c.execute("""INSERT INTO seedance_tasks(id,job,owner,model,callback,base,download_key,status,
                     created,updated,expires_after,safety_identifier) VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?)""",
                  (task_id, jid, f"account:{owner}", body.model, body.callback_url, base, secrets.token_urlsafe(32),
                   now, now, body.execution_expires_after, body.safety_identifier))
        if idempotency_key:
            c.execute("UPDATE billing_jobs SET request_key=?,request_hash=? WHERE job=?",
                      (idempotency_key, fingerprint, jid))
        c.execute("INSERT INTO execution_records(job,at,status) VALUES(?,?,?)", (jid,time.time(),"queued"))
        enqueue(c, task_id)
    return {"id": task_id}


TASK_SELECT = """SELECT t.*, v.metadata AS video_metadata, j.duration, json_extract(j.fields,'$.ratio') AS ratio
                 FROM seedance_tasks t JOIN jobs j ON j.id=t.job LEFT JOIN video_results v ON v.task=t.id"""


def snapshot(row):
    result = dict(id=row["id"], model=row["model"], status=row["status"], created_at=row["created"],
                  updated_at=row["updated"], error=json.loads(row["error"]) if row["error"] else None,
                  execution_expires_after=row["expires_after"], service_tier="default")
    if row["safety_identifier"] is not None:
        result["safety_identifier"] = row["safety_identifier"]
    if row["status"] == "succeeded":
        result["output_format"] = "mp4"
        result.update(duration=row["duration"], ratio=row["ratio"], content={"video_url":
                      f"{row['base']}/platform/v1/media/{row['id']}/{row['download_key']}.mp4"})
        if row["video_metadata"]:
            result.update({k: v for k, v in json.loads(row["video_metadata"]).items()
                           if k not in ("width", "height", "duration_seconds")})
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
        c.execute("INSERT INTO execution_records(job,at,status) VALUES(?,?,?)", (jid,time.time(),status))
        if status == "cancelled":
            billing.confirm_cancel(c, jid)
        enqueue(c, changed["id"])


def record_failure(c, jid, code, message):
    if code == "TaskExpired":
        transition(c, jid, "expired", {"code":code, "message":message})
    elif code == "USER_CANCELED":
        transition(c, jid, "cancelled")
    else:
        transition(c, jid, "failed", {"code": code or "GenerationFailed", "message": message or "生成失败"})


def owned(c, task_id, owner):
    row = c.execute(TASK_SELECT + " WHERE t.id=? AND t.owner=? AND NOT hidden", (task_id, f"account:{owner}")).fetchone()
    if not row:
        raise HTTPException(404, "任务不存在")
    return row


@router.get("/platform/v1/usage")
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
               page_size: int = Query(20, ge=1, le=500), status: Literal["queued","running","succeeded","failed","cancelled","expired"] | None = Query(None, alias="filter.status"),
               model: str | None = Query(None, alias="filter.model"), tier: Literal["default","flex"] | None = Query(None, alias="filter.service_tier"),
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


@router.get("/platform/v1/media/{task_id}/{key}.mp4")
def download(task_id: str, key: str):
    with db() as c:
        row = c.execute("""SELECT t.download_key,v.backend,v.object_key FROM seedance_tasks t LEFT JOIN video_results v ON v.task=t.id WHERE t.id=? AND status='succeeded'
                           AND NOT hidden AND updated>?""", (task_id, int(time.time()) - 86400)).fetchone()
    if not row or not secrets.compare_digest(key.encode(), row["download_key"].encode()):
        raise HTTPException(404, "下载链接无效或已到期")
    return stored_video(task_id, row)


@router.get("/platform/v1/tasks/{task_id}/video")
def authenticated_video(task_id: str, owner: int = Depends(caller)):
    with db() as c:
        row = owned(c, task_id, owner)
        if row["status"] != "succeeded" or row["media_removed"]:
            raise HTTPException(404, "视频尚未归档或已删除")
        result = c.execute("SELECT backend,object_key FROM video_results WHERE task=?", (task_id,)).fetchone()
    return stored_video(task_id, result)


def stored_video(task_id, row):
    headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
    if row and row["backend"] == "s3":
        return result_storage.download(row["object_key"], headers)
    path = video_path(task_id)
    if not path.is_file():
        raise HTTPException(404, "归档视频不存在")
    return FileResponse(path, media_type="video/mp4", headers=headers)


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
    tmp = None
    try:
        with db(True) as c:
            event(c, "回传", "job_" + number, "收到视频文件，开始校验")
        path.parent.mkdir(exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as dest:
            tmp = Path(dest.name)
            size = 0
            checksum = hashlib.sha256()
            while chunk := source.read(1024 * 1024):
                if size == 0 and chunk[4:8] != b"ftyp":
                    raise HTTPException(400, "需要 MP4 视频")
                size += len(chunk)
                if size > MAX_VIDEO:
                    raise HTTPException(413, "视频超出大小限制")
                checksum.update(chunk)
                dest.write(chunk)
            if size == 0:
                raise HTTPException(400, "空视频")
            dest.flush()
            os.fsync(dest.fileno())
        metadata = result_storage.probe(tmp)
        with db(True) as c:
            row = upload_task(c, number, token)
            if row["status"] == "succeeded":
                return
            if row["status"] not in ACTIVE:
                raise HTTPException(409, "任务已结束")
            jid = "job_" + number
            needs = model_catalog.requirements(c, jid) or {}
            mismatch = [k for k in ("generate_audio", "resolution", "duration")
                        if k in needs and metadata.get(k) != needs[k]]
            if needs.get("ratio") not in (None, "adaptive"):
                w, h = map(int, metadata["ratio"].split(":"))
                rw, rh = map(int, needs["ratio"].split(":"))
                if abs((w/h)/(rw/rh)-1) > 0.04:
                    mismatch.append("ratio")
            if mismatch:
                message = "回传视频与任务参数不一致 " + ", ".join(mismatch)
                record_failure(c, jid, "OutputParameterMismatch", message)
                c.execute("UPDATE jobs SET settled=1,status='failed' WHERE id=?", (jid,))
        if mismatch:
            raise HTTPException(400, message)
        backend = os.getenv("HUB_VIDEO_STORAGE", "local")
        key = None
        if backend == "s3":
            key = f"seedance/{task_id}/{secrets.token_hex(16)}.mp4"
            with db(True) as c:
                c.execute("INSERT INTO pending_objects VALUES(?,?)", (key, int(time.time())))
            result_storage.put(tmp, key)
            thumbnail = result_storage.thumbnail(tmp)
        elif backend != "local":
            raise HTTPException(503, "未知的视频存储配置")
        with db(True) as c:
            row = upload_task(c, number, token)
            if row["status"] == "succeeded":
                return
            if row["status"] not in ACTIVE:
                raise HTTPException(409, "任务已结束")
            if backend == "local":
                tmp.replace(path)
            c.execute("INSERT INTO video_results VALUES(?,?,?,?,?,?)",
                      (task_id, backend, key, json.dumps(metadata), size, checksum.hexdigest()))
            if backend == "s3" and thumbnail:
                c.execute("INSERT OR REPLACE INTO video_thumbnails VALUES(?,?)", (task_id, thumbnail))
            c.execute("DELETE FROM pending_objects WHERE object_key=?", (key,))
            jid = "job_" + number
            transition(c, jid, "succeeded")
            c.execute("""UPDATE jobs SET status='downloaded',delivery='delivered',settled=1,
                         video_delivered=1,video_delivered_at=? WHERE id=?""",(int(time.time()),jid))
            event(c, "归档", jid, "已保存并校验视频（" + backend + "）")
            event(c,"状态",jid,"downloaded / delivered")
    except Exception as exc:
        reason = exc.detail if isinstance(exc, HTTPException) else "归档存储写入失败"
        with db(True) as c:
            c.execute("INSERT INTO execution_records(job,at,status,snapshot) VALUES(?,?,?,?)",
                      ("job_" + number, time.time(), "archive_failed",
                       json.dumps({"error_code": "ArchiveFailed", "error_message": reason})))
        raise
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


@router.post("/worker/results/{number}")
async def receive(number: str, request: Request):
    token = request.headers.get("X-Hub-Result-Token") or request.headers.get("X-Doubao-Push-Token", "")
    with db() as c:
        row = upload_task(c, number, token)
    if row["status"] == "succeeded":
        return {"code":200, "message":"success", "data":{"id":number}}
    async with request.form(max_files=1, max_fields=32, max_part_size=65536) as form:
        if form.get("status") in ("failed", "canceled", "cancelled"):
            code = "USER_CANCELED" if form["status"] != "failed" else str(form.get("error_code", ""))[:100]
            with db(True) as c:
                record_failure(c, "job_" + number, code,
                               str(form.get("error_message", ""))[:500])
                c.execute("""UPDATE jobs SET settled=1,status='failed' WHERE id=? AND EXISTS
                             (SELECT 1 FROM seedance_tasks WHERE job=jobs.id AND status IN ('failed','cancelled','expired'))""",
                          ("job_" + number,))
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
        retention = int(os.getenv("HUB_VIDEO_RETENTION_DAYS", "0"))
        obsolete = list(c.execute("""SELECT t.id,v.backend,v.object_key FROM seedance_tasks t
                                     LEFT JOIN video_results v ON v.task=t.id WHERE status='succeeded' AND media_removed=0
                                     AND (hidden OR (? > 0 AND updated<=?)) LIMIT 100""",
                                  (retention, now-retention*86400)))
        pending = list(c.execute("SELECT object_key FROM pending_objects WHERE created<? LIMIT 10", (now-86400,)))
    if not expired and not obsolete and not pending:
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
    for item in pending:
        result_storage.remove(item[0])
        with db(True) as c:
            c.execute("DELETE FROM pending_objects WHERE object_key=?", (item[0],))
    for row in obsolete:
        if row["backend"] == "s3":
            result_storage.remove(row["object_key"])
        else:
            video_path(row["id"]).unlink(missing_ok=True)
        with db(True) as c:
            c.execute("DELETE FROM video_thumbnails WHERE task=?", (row["id"],))
            c.execute("UPDATE seedance_tasks SET media_removed=1 WHERE id=?", (row["id"],))


def deliver_one():
    # A lease recovers an interrupted POST; receivers may see the same snapshot again.
    now = time.time()
    with db(True) as c:
        row = c.execute("""SELECT n.*, t.callback,t.owner FROM seedance_notifications n JOIN seedance_tasks t ON t.id=n.task
                           WHERE n.due<=? AND NOT EXISTS (SELECT 1 FROM seedance_notifications p
                           WHERE p.task=n.task AND p.id<n.id) ORDER BY n.id LIMIT 1""", (now,)).fetchone()
        if not row:
            return False
        lease = now + 60
        c.execute("UPDATE seedance_notifications SET due=? WHERE id=?", (lease, row["id"]))
        secret = gateway.callback_secret(c, row["owner"].removeprefix("account:"))
    body = row["body"].encode()
    stamp = str(int(now))
    event_id = row["task"] + "." + json.loads(body)["status"]
    signed = (stamp + "." + event_id + ".").encode() + body
    signature = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    delivered = False
    try:
        request_url(row["callback"], body, headers={"X-Hub-Timestamp":stamp,
                    "X-Hub-Event-Id":event_id, "X-Hub-Signature":"sha256=" + signature})
        delivered = True
    except NETWORK_ERRORS:
        pass
    with db(True) as c:
        c.execute("INSERT INTO callback_log(event_id,task,at,attempt,delivered) VALUES(?,?,?,?,?)",
                  (event_id, row["task"], int(now), row["attempts"]+1, delivered))
        if not delivered and row["attempts"] < 3:
            c.execute("""UPDATE seedance_notifications SET attempts=attempts+1,due=? WHERE id=? AND due=?""",
                      (time.time()+2**row["attempts"], row["id"], lease))
        else:
            c.execute("DELETE FROM seedance_notifications WHERE id=? AND due=?", (row["id"], lease))
    return True


def prepare_one():
    now = time.time()
    with db(True) as c:
        row = c.execute("""SELECT g.job,g.request,g.attempts,t.base,b.account FROM generation_requests g
                           JOIN jobs j ON j.id=g.job JOIN seedance_tasks t ON t.job=g.job
                           JOIN billing_jobs b ON b.job=g.job WHERE j.phase='preparing' AND t.status='queued'
                           AND g.prepare_after<=? ORDER BY j.created LIMIT 1""", (now,)).fetchone()
        if not row:
            return False
        event(c, "素材", row["job"], "开始准备参考素材")
        lease = now + 600
        c.execute("UPDATE generation_requests SET prepare_after=? WHERE job=?", (lease,row["job"]))
    failure = None
    try:
        files = materialize(Creation.model_validate_json(row["request"]), row["account"], row["base"])
    except NETWORK_ERRORS as exc:
        failure = exc
    with db(True) as c:
        live = c.execute("""SELECT 1 FROM jobs j JOIN generation_requests g ON g.job=j.id WHERE j.id=?
                            AND j.phase='preparing' AND g.prepare_after=?""", (row["job"],lease)).fetchone()
        if not live:
            return True
        if failure is None:
            event(c, "素材", row["job"], "参考素材已持久化")
            c.executemany("INSERT INTO assets VALUES(?,?,?,?,?)",
                          [(row["job"],i,field,mime,data) for i,(field,mime,data) in enumerate(files)])
            c.execute("UPDATE jobs SET phase='waiting' WHERE id=?", (row["job"],))
        elif row["attempts"] < 3 and (not isinstance(failure, HTTPException) or failure.status_code >= 500):
            event(c, "素材", row["job"], "素材准备失败，等待重试")
            c.execute("UPDATE generation_requests SET prepare_after=?,attempts=attempts+1 WHERE job=?",
                      (time.time()+2**row["attempts"], row["job"]))
        else:
            message = failure.detail if isinstance(failure, HTTPException) else "读取远程素材失败"
            record_failure(c, row["job"], "InvalidAsset", message)
            c.execute("UPDATE jobs SET phase='closed',status='failed',settled=1 WHERE id=?", (row["job"],))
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

    async def prepare():
        while not stop.is_set():
            try:
                if await asyncio.to_thread(prepare_one):
                    continue
            except Exception:
                log.exception("素材准备失败")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)

    worker = asyncio.create_task(run())
    importer = asyncio.create_task(prepare())
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(worker, importer)
