"""Read-only projections of the Hub's submission, dispatch and archive records."""
import json
import re
from urllib.parse import urlsplit

from fastapi import HTTPException

import admin_media
from db import db

SECRET_FIELD = re.compile(r"token|secret|password|credential|authorization|cookie|node[_-]instance|api[_-]?key|private[_-]?key|node[_-]?key|signature|download_key|result_push_url", re.I)
URL = re.compile(r"https?://[^\s<>\"']+", re.I)
CREDENTIAL = re.compile(r"(?i)\b(?:bearer\s+[^\s,;]+|ark-[\da-f-]{36}-[\da-f]{16}|"
                        r"(?:x-node-instance|x-api-key|api[_-]?key|[\w-]*token|password|authorization)\s*[:=]\s*(?:bearer\s+)?[^\s,;]+)")
EXEC_FIELDS = ("model", "duration", "ratio", "resolution", "mode", "generate_audio", "watermark",
               "submit_mode", "auto_start", "seed", "output_format")


def safe_url(match):
    try:
        u = urlsplit(match.group())
        host = u.netloc.rsplit("@", 1)[-1]
        # Uploaded asset IDs are identifiers. Other paths can themselves be credentials.
        path = u.path if re.fullmatch(r"/platform/v1/assets/[\w-]+", u.path) else "/[路径已脱敏]"
        return f"{u.scheme}://{host}{path}"
    except ValueError:
        return "[地址已脱敏]"


def sanitize(value, full=False, secrets=()):
    if isinstance(value, dict):
        return {k: "[已脱敏]" if SECRET_FIELD.search(k) else sanitize(v, full, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(item, full, secrets) for item in value]
    if not isinstance(value, str):
        return value
    if value.startswith("data:") and ";base64," in value[:128]:
        if full or len(value) <= 32768:
            return value
        return f"[Base64 已折叠，共 {len(value)} 个字符]"
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[已脱敏]")
    return CREDENTIAL.sub("[已脱敏]", URL.sub(safe_url, value))


def manifest(c, job, request, phase):
    rows = {r["seq"]: dict(r) for r in c.execute(
        "SELECT seq,field,mime,length(body) AS bytes FROM assets WHERE job=? ORDER BY seq", (job,))}
    media = [i for i in (request or {}).get("content", []) if i.get("type") != "text"]
    result = []
    for seq in sorted(set(rows) | set(range(len(media)))):
        row = rows.get(seq, {})
        item = media[seq] if seq < len(media) else {}
        kind = item.get("type", "").removesuffix("_url") or (row.get("mime") or "").partition("/")[0]
        role = item.get("role") or row.get("field") or ("first_frame" if kind == "image" else None)
        if role == "reference":
            role = "reference_image"
        origin = "job" if row.get("bytes") else None
        if not origin and item:
            stored = admin_media.owned_upload(c, job, item)
            if stored:
                row = dict(stored)
                origin = "upload"
        state = "available" if row.get("bytes") else "pending" if phase == "preparing" else "missing"
        result.append(dict(seq=seq, kind=kind, role=role, mime=row.get("mime"), bytes=row.get("bytes"), state=state, origin=origin))
    return result


def assets(task_id):
    with db() as c:
        job = admin_media.find_job(c, task_id)
        r = c.execute("""SELECT g.request,j.phase FROM jobs j LEFT JOIN generation_requests g ON g.job=j.id
                         WHERE j.id=?""", (job,)).fetchone()
        return manifest(c, job, json.loads(r["request"]) if r["request"] else None, r["phase"])


def task_detail(task_id, raw=False):
    with db() as c:
        job = admin_media.find_job(c, task_id)
        r = c.execute("""SELECT j.*,t.id AS task_id,t.status AS task_status,t.updated,t.error,t.owner,
                         t.model,t.expires_after,t.download_key,g.request,g.requirements,g.parameter_sources,
                         n.name AS node_name,a.name AS caller,v.metadata,v.sha256
                         FROM jobs j LEFT JOIN seedance_tasks t ON t.job=j.id
                         LEFT JOIN generation_requests g ON g.job=j.id LEFT JOIN nodes n ON n.id=j.node
                         LEFT JOIN billing_jobs b ON b.job=j.id LEFT JOIN billing_accounts a ON a.id=b.account
                         LEFT JOIN video_results v ON v.task=t.id WHERE j.id=?""", (job,)).fetchone()
        fields = json.loads(r["fields"])
        secrets = [r["download_key"], fields.get("result_push_token")]
        original = json.loads(r["request"]) if r["request"] else None
        if raw:
            if original is None:
                raise HTTPException(404, "未保存原始请求")
            return sanitize(original, full=True, secrets=secrets)
        source = json.loads(r["parameter_sources"] or "{}")
        files = manifest(c, job, original, r["phase"])
        ar = admin_media.archive(c.execute(admin_media.ARCHIVES + " WHERE t.job=?", (job,)).fetchone())
        history = []
        account = None
        archive_failed = False
        for rec in c.execute("SELECT at,node,status,snapshot FROM execution_records WHERE job=? ORDER BY id", (job,)):
            snap = json.loads(rec["snapshot"] or "{}")
            history.append(dict(at=rec["at"], node=rec["node"], status=rec["status"], snapshot=snap))
            if snap.get("account_id"):
                account = snap["account_id"]
            archive_failed |= rec["status"] == "archive_failed"
        for e in c.execute("SELECT t,category,message FROM events WHERE subject=? ORDER BY t,id", (job,)):
            history.append(dict(at=e["t"], status=e["category"], message=e["message"]))
        history.sort(key=lambda e: e["at"])
        previous = None
        for rec in history:
            rec["since_previous_seconds"] = round(rec["at"] - previous, 2) if previous is not None else None
            previous = rec["at"]
            rec["elapsed_seconds"] = max(0, round(rec["at"] - r["created"], 2)) if r["created"] else None
        error = json.loads(r["error"] or "null")
        snapshot = json.loads(r["snapshot"] or "{}")
        if ar["state"] in ("pending", "unarchived") and (archive_failed or (error or {}).get("code") == "OutputParameterMismatch"):
            ar["state"] = "archive_failed"
        completed = r["updated"] if r["task_status"] in ("succeeded", "failed", "expired", "cancelled") else None
        params = {k: fields[k] for k in EXEC_FIELDS if k in fields}
        if r["duration"] is not None:
            params.setdefault("duration", r["duration"])
        submitted_prompt = "\n".join(
            item["text"] for item in (original or {}).get("content", []) if item.get("type") == "text")
        detail = {
            "job_id": job, "task_id": r["task_id"], "title": r["title"],
            "status": r["task_status"] or r["status"], "hub_status": r["status"], "phase": r["phase"],
            "caller": r["caller"] or r["owner"], "node": r["node"], "node_name": r["node_name"],
            "account": snapshot.get("account_id") or account, "created_at": r["created"],
            "completed_at": completed, "delivered_at": r["video_delivered_at"],
            "prompt": fields.get("prompt") or submitted_prompt or None, "submitted_prompt": submitted_prompt or None,
            "request": original, "defaults": source.get("defaults"), "prompt_parameters": source.get("prompt_parameters"),
            "requirements": json.loads(r["requirements"] or "{}"), "worker_parameters": params,
            "worker_bound": r["phase"] == "bound" or bool(r["first_report"]),
            "recorded_task_parameters": {k: r[k] for k in ("model", "expires_after") if r[k] is not None},
            "assets": files, "execution": history, "error": error, "snapshot": snapshot,
            "storage": ar["storage"], "bytes": ar["bytes"], "archive": ar,
            "sha256": r["sha256"], "result": json.loads(r["metadata"] or "null"),
        }
        return sanitize(detail, secrets=secrets)
