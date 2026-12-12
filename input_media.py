"""Ingest caller-owned assets without forwarding arbitrary URLs to workers."""
import base64
import binascii
import json
import re
import subprocess

from fastapi import HTTPException

from db import db
from media import MAX_IMAGE, image_mime
from seedance_http import parse_url, request_url

MAX_AV = 50 * 1024 * 1024
MAX_TOTAL = 150 * 1024 * 1024


def inspect_media(data, kind):
    if kind == "image":
        return image_mime(data)
    if not data or len(data) > MAX_AV:
        raise HTTPException(413, "音视频素材大小须在 1B 至 50 MiB 之间")
    try:
        proc = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "pipe",
            "-format_whitelist", "mov,mp3,wav", "-show_entries", "stream=codec_type:format=format_name",
            "-of", "json", "-i", "pipe:0"], input=data, capture_output=True, timeout=15)
    except FileNotFoundError:
        raise HTTPException(503, "音视频素材校验需要安装 ffprobe")
    except subprocess.TimeoutExpired:
        raise HTTPException(400, "音视频素材解析超时")
    if proc.returncode:
        raise HTTPException(400, "音视频素材损坏或格式不受支持")
    metadata = json.loads(proc.stdout)
    streams = {stream.get("codec_type") for stream in metadata.get("streams", [])}
    if kind not in streams or (kind == "audio" and "video" in streams):
        raise HTTPException(400, "素材内容与声明的类型不匹配")
    formats = metadata["format"]["format_name"].split(",")
    if "mov" in formats:
        if kind == "audio":
            return "audio/mp4"
        return "video/quicktime" if data[8:12] == b"qt  " else "video/mp4"
    return {"mp3":"audio/mpeg", "wav":"audio/wav"}[formats[0]]


def asset_id(source, base):
    if source.startswith("asset://"):
        return source[8:]
    prefix = base + "/platform/v1/assets/"
    if source.startswith(prefix):
        return source[len(prefix):]
    return None


def read(source, kind, owner, base):
    key = asset_id(source, base)
    if key is not None:
        with db() as c:
            row = c.execute("SELECT mime,body FROM uploaded_assets WHERE id=? AND account=?", (key, owner)).fetchone()
        if not row:
            raise HTTPException(404, "素材不存在")
        if row["mime"].split("/")[0] != kind:
            raise HTTPException(400, "素材类型不匹配")
        return row["mime"], row["body"]
    limit = MAX_IMAGE if kind == "image" else MAX_AV
    declared = None
    if source.startswith("data:"):
        prefix, _, encoded = source.partition(",")
        match = re.fullmatch(r"data:([\w.+-]+/[\w.+-]+);base64", prefix)
        if not match or not match[1].startswith(kind + "/"):
            raise HTTPException(400, "素材 data URL 类型无效")
        if len(encoded) > 4 * ((limit + 2) // 3):
            raise HTTPException(413, "素材超出大小限制")
        declared = {"audio/mp3":"audio/mpeg","audio/x-wav":"audio/wav","video/mov":"video/quicktime"}.get(match[1],match[1])
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(400, "素材 Base64 编码无效")
    else:
        parse_url(source)
        data = request_url(source, limit=limit)
    mime = inspect_media(data, kind)
    if declared and declared != mime:
        raise HTTPException(400, "素材 MIME 与文件内容不一致")
    return mime, data
