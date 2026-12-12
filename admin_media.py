"""Task-scoped access to media already held by the Hub."""
import hashlib
import hmac
import json
import mimetypes
import os
import re
import sqlite3
import tempfile
from threading import BoundedSemaphore
import time
from functools import lru_cache
from typing import Literal
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from input_media import asset_id
import result_storage
from db import db, home
from seedance import video_path


class Playback(BaseModel):
    purpose: Literal["play", "download"] = "play"
    seq: int | None = Field(None, ge=0)


def find_job(c, task_id):
    row = c.execute("""SELECT id FROM jobs WHERE id=? UNION ALL
                       SELECT job FROM seedance_tasks WHERE id=? LIMIT 1""", (task_id, task_id)).fetchone()
    if not row:
        raise HTTPException(404, "任务不存在")
    return row[0]


def signature(c, job, resource, purpose, expires):
    key = c.execute("SELECT value FROM platform_settings WHERE name='callback_master'").fetchone()[0]
    message = json.dumps(["admin-playback-v1", job, resource, purpose, expires]).encode()
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()


def ticket(c, job, playback):
    resource = "video" if playback.seq is None else f"assets/{playback.seq}"
    expires = int(time.time()) + 600
    sig = signature(c, job, resource, playback.purpose, expires)
    return {"url": f"/admin/platform/tasks/{quote(job, safe='')}/{resource}"
                   f"?purpose={playback.purpose}&expires={expires}&signature={sig}", "expires_at": expires}


def authorize(request, admin, task_id, resource, purpose, expires, sig):
    if sig is None:
        admin(request)
    else:
        with db() as c:
            valid = expires > time.time() and hmac.compare_digest(
                signature(c, task_id, resource, purpose, expires).encode(), sig.encode())
        if not valid:
            raise HTTPException(403, "播放凭据无效或已过期")


def s3_size(key):
    try:
        return result_storage.s3().head_object(Bucket=result_storage.bucket(), Key=key)["ContentLength"]
    except Exception as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise HTTPException(503, "暂时无法读取对象存储") from exc


@lru_cache(maxsize=512)
def cached_size(bucket, endpoint, key, interval):
    return s3_size(key)


ARCHIVES = """SELECT t.job,t.id,t.status,t.media_removed,v.backend,v.size,v.object_key
              FROM seedance_tasks t LEFT JOIN video_results v ON v.task=t.id"""


def archive(row, cached=False):
    if not row:
        return {"state": "unrecorded", "bytes": None, "storage": None}
    backend = row["backend"]
    size = row["size"]
    if row["media_removed"]:
        state = "removed"
    elif row["status"] != "succeeded":
        state = "unarchived" if row["status"] in ("failed", "expired", "cancelled") else "pending"
    else:
        backend = backend or "local"
        try:
            if backend == "s3":
                key = row["object_key"]
                actual = (cached_size(result_storage.bucket(), os.getenv("HUB_S3_ENDPOINT"), key, int(time.time()/30))
                          if cached else s3_size(key))
            elif backend == "local" and re.fullmatch(r"[\w-]+", row["id"]):
                path = video_path(row["id"])
                actual = path.stat().st_size if path.is_file() else None
            else:
                actual = None
            state = "missing" if not actual else "incomplete" if size and size != actual else "available"
            if actual is not None:
                size = actual
        except (HTTPException, OSError, KeyError):
            state = "unavailable"
    return {"state": state, "bytes": size, "storage": backend}


def mark_playable(c, rows):
    ids = [r["id"] for r in rows]
    if ids:
        query = ARCHIVES + " WHERE t.status='succeeded' AND t.job IN (" + ",".join("?" for _ in ids) + ")"
        playable = {r["job"] for r in c.execute(query, ids) if archive(r, cached=True)["state"] == "available"}
        for row in rows:
            row["can_play"] = row["id"] in playable
    return rows


def byte_range(header, size):
    if header is None:
        return 0, size - 1
    m = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", header)
    if m and size and any(m.groups()):
        left, right = m.groups()
        start = int(left) if left else max(0, size - int(right))
        end = min(int(right), size - 1) if left and right else size - 1
        if start <= end:
            return start, end
    raise HTTPException(416, "无效的字节范围", headers={"Content-Range": f"bytes */{size}"})


class MediaResponse(StreamingResponse):
    """Release open files, SQLite blobs and S3 sockets on disconnect as well as EOF."""

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await run_in_threadpool(self.close_media)


def stream(reader, mime, name, purpose, size, bounds, partial, close):
    start, end = bounds
    length = end - start + 1
    disposition = "attachment" if purpose == "download" else "inline"
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(length),
               "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}",
               "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
               "Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff"}
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    def chunks():
        remaining = length
        while remaining:
            data = reader.read(min(256 * 1024, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data

    response = MediaResponse(chunks(), status_code=206 if partial else 200, headers=headers, media_type=mime)
    response.close_media = close
    return response


def video(task_id, purpose, range_header):
    with db() as c:
        job = find_job(c, task_id)
        row = c.execute(ARCHIVES + " WHERE t.job=?", (job,)).fetchone()
    info = archive(row)
    if info["state"] != "available":
        raise HTTPException(503 if info["state"] == "unavailable" else 404, "归档视频当前不可读取")
    size = info["bytes"]
    bounds = byte_range(range_header, size)
    if info["storage"] == "s3":
        args = {"Range": "bytes=%d-%d" % bounds} if range_header else {}
        try:
            obj = result_storage.s3().get_object(Bucket=result_storage.bucket(), Key=row["object_key"], **args)
        except Exception as exc:
            raise HTTPException(503, "读取归档对象失败") from exc
        reader = obj["Body"]
        if obj["ContentLength"] != bounds[1] - bounds[0] + 1:
            reader.close()
            raise HTTPException(503, "对象存储返回的范围长度不符")
    else:
        try:
            reader = video_path(row["id"]).open("rb")
        except FileNotFoundError:
            raise HTTPException(404, "归档文件已移除")
        reader.seek(bounds[0])
    return stream(reader, "video/mp4", job + ".mp4", purpose, size, bounds, range_header is not None, reader.close)


def owned_upload(c, job, item):
    kind = item.get("type")
    if kind not in ("image_url", "video_url", "audio_url"):
        return None
    owner = c.execute("""SELECT b.account,t.base FROM billing_jobs b JOIN seedance_tasks t ON t.job=b.job
                         WHERE b.job=?""", (job,)).fetchone()
    if not owner:
        return None
    key = asset_id(item[kind]["url"], owner[1])
    if key is None:
        return None
    return c.execute("""SELECT rowid,mime,length(body) AS bytes FROM uploaded_assets
                        WHERE id=? AND account=? AND length(body)>0""", (key, owner[0])).fetchone()


def asset(task_id, seq, purpose, range_header):
    # StreamingResponse may run successive reads on different pool threads.
    conn = sqlite3.connect(home() / "hub.sqlite3", check_same_thread=False)
    try:
        job = find_job(conn, task_id)
        row = conn.execute("SELECT rowid,mime FROM assets WHERE job=? AND seq=? AND length(body)>0",
                           (job, seq)).fetchone()
        table = "assets"
        if not row and seq >= 0:
            item = conn.execute("""SELECT e.value FROM generation_requests g, json_each(g.request,'$.content') e
                                   WHERE g.job=? AND json_extract(e.value,'$.type')!='text'
                                   ORDER BY e.key LIMIT 1 OFFSET ?""", (job, seq)).fetchone()
            if item:
                table = "uploaded_assets"
                row = owned_upload(conn, job, json.loads(item[0]))
        if not row:
            raise HTTPException(404, "参考素材尚未准备或文件已丢失")
        blob = conn.blobopen(table, "body", row[0], readonly=True)
        size = len(blob)
        bounds = byte_range(range_header, size)
        blob.seek(bounds[0])
        mime = row[1]
        if mime not in ("image/png", "image/jpeg", "image/webp", "audio/wav", "audio/mpeg", "audio/mp4",
                        "video/mp4", "video/quicktime"):
            mime, purpose = "application/octet-stream", "download"
        name = f"{job}-{seq}{mimetypes.guess_extension(mime) or '.bin'}"
        def close():
            blob.close()
            conn.close()
        return stream(blob, mime, name, purpose, size, bounds, range_header is not None, close)
    except BaseException:
        conn.close()
        raise

# Historical archives are populated on demand. Limit concurrent decoders and S3 transfers.
thumbnail_slots = BoundedSemaphore(2)


def thumbnail(task_id):
    with db() as c:
        job = find_job(c, task_id)
        row = c.execute(ARCHIVES + " WHERE t.job=?", (job,)).fetchone()
    if archive(row, cached=True)["state"] != "available":
        raise HTTPException(404, "视频尚未归档或文件不可用")
    with thumbnail_slots:
        with db() as c:
            stored = c.execute("SELECT jpeg FROM video_thumbnails WHERE task=?", (row["id"],)).fetchone()
        if stored:
            data = stored[0]
        else:
            if row["backend"] == "s3":
                with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
                    try:
                        result_storage.s3().download_fileobj(result_storage.bucket(), row["object_key"], f)
                    except Exception as exc:
                        raise HTTPException(503, "暂时无法读取归档") from exc
                    f.flush()
                    data = result_storage.thumbnail(f.name)
            else:
                data = result_storage.thumbnail(video_path(row["id"]))
            if not data:
                raise HTTPException(503, "暂时无法提取视频缩略图")
            with db(True) as c:
                c.execute("""INSERT OR REPLACE INTO video_thumbnails SELECT id,? FROM seedance_tasks
                             WHERE id=? AND media_removed=0""", (data, row["id"]))
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
