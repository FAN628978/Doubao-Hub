import base64
import io
import json
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image

import seedance
from db import db
from test_hub import beat

TASKS = seedance.TASKS
MODEL = "doubao-seedance-2-0-260128"


def test_caller_key_format_and_import(fresh_api):
    http, admin, client, _ = fresh_api
    assert re.fullmatch(r"ark-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}-[A-Za-z0-9._-]+",
                        client["Authorization"].removeprefix("Bearer "))
    assert http.get(TASKS, headers=client).is_success
    imported = http.post("/admin/keys", headers=admin, json={"name":"legacy-client", "existing":"legacy-test-value"})
    assert imported.json()["key"] == "legacy-test-value"
    assert http.get(TASKS, headers={"Authorization": "Bearer legacy-test-value"}).is_success


def create(http, auth, **kwargs):
    body = {"model": MODEL, "content": [{"type": "text", "text": "纸船漂向海面"}], **kwargs}
    return http.post(TASKS, json=body, headers=auth).raise_for_status().json()["id"]


def claim_ready(http, node):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        jid = http.post("/agent/claim", headers=node).raise_for_status().json()["job_id"]
        if jid:
            return jid
        time.sleep(.05)
    raise AssertionError("等待可领取的任务超时")


def bind(http, node):
    beat(http, node, "a")
    jid = claim_ready(http, node)
    http.post("/agent/begin/" + jid, headers=node).raise_for_status()
    fields = http.get("/agent/jobs/" + jid, headers=node).json()["fields"]
    return jid, fields


def test_node_upload_download_and_persistent_callbacks(api, monkeypatch):
    http, _, client, (node, _) = api
    auth = client
    notifications = []
    monkeypatch.setattr(seedance, "request_url", lambda url, body, **kwargs: notifications.append((url, json.loads(body))))
    monkeypatch.setenv("HUB_SEEDANCE_BASE_URL", "https://videos.example")
    callback = "https://client.example/events?recipient=1"
    task_id = create(http, auth, callback_url=callback)
    path = TASKS + "/" + task_id
    queued = http.get(path, headers=auth).json()
    jid, fields = bind(http, node)
    assert fields["model"] == "Seedance 2.0"
    running = http.get(path, headers=auth).json()
    assert [queued["status"], running["status"]] == ["queued", "running"]
    upload = urlsplit(fields["result_push_url"]).path
    token = {"X-Doubao-Push-Token": fields["result_push_token"]}
    video = (Path(__file__).parent / "tests/fixtures/sample.mp4").read_bytes()
    assert http.post(upload, files={"file": ("v.mp4", video)}).status_code == 403
    assert http.post(upload, headers=token, files={"file": ("v.mp4", video)}).is_success
    http.post(upload, headers=token, files={"file": ("v.mp4", video + b"retry")}).raise_for_status()
    http.post("/agent/jobs/" + jid + "/report", headers=node, json={"status": "downloaded", "delivery_state": "delivered"}).raise_for_status()
    done = http.get(path, headers=auth).json()
    assert done["status"] == "succeeded"
    media = urlsplit(done["content"]["video_url"])
    assert media.netloc == "videos.example" and http.get(media.path).content == video
    assert http.get(media.path.rsplit("/", 1)[0] + "/wrong.mp4").status_code == 404
    deadline = time.monotonic() + 5
    while len(notifications) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert notifications == [(callback, state) for state in (queued, running, done)]
    with db(True) as c:
        c.execute("UPDATE seedance_tasks SET updated=updated-86401 WHERE id=?", (task_id,))
    monkeypatch.setenv("HUB_VIDEO_RETENTION_DAYS","1")
    seedance.maintain_tasks()
    assert http.get(media.path).status_code == 404
    assert not seedance.video_path(task_id).exists()


def test_images_errors_listing_and_cancel(api):
    http, admin, client, (node, _) = api
    auth = client
    assert http.get(TASKS, headers=admin).status_code == 401
    assert http.get(TASKS, headers={"X-API-Key":client["Authorization"].split()[1]}).status_code == 401
    data = io.BytesIO()
    Image.new("RGB", (128, 128)).save(data, format="PNG")
    url = "data:image/png;base64," + base64.b64encode(data.getvalue()).decode()
    content = [{"type": "image_url", "image_url": {"url": url}, "role": role} for role in ("first_frame", "last_frame")]
    task_id = create(http, auth, content=content)
    other_key = http.post("/admin/keys", headers=admin, json={"role":"client", "name":"another"}).json()["key"]
    other = {"Authorization": "Bearer " + other_key}
    assert http.get(TASKS, headers=other).json() == {"items": [], "total": 0}
    assert http.delete(TASKS + "/" + task_id, headers=other).status_code == 404
    invalid = http.post(TASKS, headers=auth, json={"model": MODEL, "content": content, "unknown": "field"})
    assert invalid.status_code == 400 and "unknown" in invalid.json()["error"]["message"]
    jid, fields = bind(http, node)
    assert fields["mode"] == "first_last_frame"
    assert http.get("/agent/jobs/" + jid + "/assets/0", headers=node).content == data.getvalue()
    assert http.get("/api/v1/videos/" + jid, headers=client).status_code == 404
    assert http.delete(TASKS + "/" + task_id, headers=auth).status_code == 409
    http.post("/agent/jobs/" + jid + "/report", headers=node, json={"status":"failed", "error_code":"RenderError",
              "error_message":"生成失败"}).raise_for_status()
    failure = http.get(TASKS + "/" + task_id, headers=auth).json()
    assert failure["error"]["code"] == "RenderError" and failure["status"] == "failed"
    queued = create(http, auth)
    filtered = http.get(TASKS, headers=auth, params={"filter.status":"queued","filter.task_ids":queued}).json()
    assert filtered["total"] == 1 and filtered["items"][0]["id"] == queued
    http.delete(TASKS + "/" + queued, headers=auth).raise_for_status()
    assert http.get(TASKS + "/" + queued, headers=auth).json()["status"] == "cancelled"
    http.delete(TASKS + "/" + queued, headers=auth).raise_for_status()
    assert http.get(TASKS + "/" + queued, headers=auth).status_code == 404


def test_expiry_stops_dispatch_and_json_survives_callback_retries(api, monkeypatch):
    http, _, client, (node, _) = api
    attempts = []

    def deliver(url, body, **kwargs):
        status = json.loads(body)["status"]
        attempts.append(status)
        if status == "expired" and attempts.count(status) == 1:
            raise TimeoutError()

    monkeypatch.setattr(seedance, "request_url", deliver)
    auth = client
    task_id = create(http, auth, callback_url="https://receiver.example/events")
    with db(True) as c:
        c.execute("UPDATE seedance_tasks SET created=created-expires_after-1 WHERE id=?", (task_id,))
    seedance.maintain_tasks()
    assert http.get(TASKS + "/" + task_id, headers=auth).json()["status"] == "expired"
    beat(http, node, "a")
    assert http.post("/agent/claim", headers=node).json()["job_id"] is None
    deadline = time.monotonic() + 6
    while len(attempts) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert attempts == ["queued", "expired", "expired"]
