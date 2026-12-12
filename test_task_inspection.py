import base64
import io
import os
from datetime import datetime
from urllib.parse import urlsplit

from PIL import Image

import admin_media
import result_storage
import seedance
from db import db, insert_job
from hub import REPORT_TIMEZONE
from test_platform import SAMPLE
from test_seedance import bind, create


def upload(http, fields, data=SAMPLE):
    return http.post(urlsplit(fields["result_push_url"]).path,
                     headers={"X-Hub-Result-Token": fields["result_push_token"]},
                     files={"file": ("output.mp4", data)})


def test_inspection_and_private_references(api):
    http, admin, client, (node, _) = api
    img = io.BytesIO()
    Image.frombytes("RGB", (160, 160), os.urandom(160*160*3)).save(img, format="PNG")
    data = img.getvalue()
    source = "data:image/png;base64," + base64.b64encode(data).decode()
    prompt = "穿过云层 --dur 5"
    content = [{"type": "text", "text": prompt}] + [
        {"type": "image_url", "image_url": {"url": source}, "role": role}
        for role in ("first_frame", "last_frame")]
    task = create(http, client, content=content, callback_url="https://hooks.example/secret-path?key=secret-query")
    job, fields = bind(http, node)
    http.post(f"/agent/jobs/{job}/report", headers=node, json={
        "status": "generating", "account_id": "studio-seat", "progress": 40}).raise_for_status()
    path = "/admin/platform/tasks/" + task
    detail = http.get(path, headers=admin).raise_for_status()
    assert detail.json() == http.get("/admin/platform/tasks/" + job, headers=admin).json()
    d = detail.json()
    assert (d["job_id"], d["task_id"], d["caller"], d["node_name"], d["account"]) == (job, task, "studio-test", "a", "studio-seat")
    assert d["prompt"] == "穿过云层" and d["prompt_parameters"] == {"duration": "5"}
    assert d["defaults"]["ratio"] == "16:9" and "duration" not in d["defaults"]
    assert d["requirements"]["model"] != d["worker_parameters"]["model"] and d["worker_bound"]
    assert any(e.get("snapshot", {}).get("progress") == 40 for e in d["execution"])
    assert "secret-path" not in detail.text and "secret-query" not in detail.text
    assert fields["result_push_token"] not in detail.text and source not in detail.text
    raw = http.get(path + "?raw=true", headers=admin).json()
    assert raw["content"] == content and "secret" not in raw["callback_url"]
    assert source not in http.get("/admin/state", headers=admin).text

    assert http.get(path + "/assets", headers=admin).json() == d["assets"]
    assert [(a["seq"], a["role"], a["state"]) for a in d["assets"]] == [
        (0, "first_frame", "available"), (1, "last_frame", "available")]
    for headers in ({}, client, node):
        for suffix in ("", "?raw=true", "/assets", "/assets/0", "/video"):
            assert http.get(path + suffix, headers=headers).status_code == 401
        assert http.post(path + "/playback-token", headers=headers).status_code == 401
    url = http.post(path + "/playback-token", headers=admin, json={"seq": 0}).json()["url"]
    for secret in (fields["result_push_token"], admin["Authorization"].split()[1], client["Authorization"].split()[1]):
        assert secret not in url
    assert http.get(url, headers={"Range": "bytes=5-38"}).content == data[5:39]
    assert http.get(path + "/assets/1", headers=admin).content == data
    for changed in (url.replace("/assets/0", "/assets/1"), url.replace("/assets/0", "/video"),
                    url.replace("purpose=play", "purpose=download"), url.replace(job, "different")):
        assert http.get(changed).status_code == 403
    with db(True) as c:
        c.execute("DELETE FROM assets WHERE job=? AND seq=1", (job,))
    assert http.get(path + "/assets", headers=admin).json()[1]["state"] == "missing"
    assert http.get(path + "/assets/1", headers=admin).status_code == 404


def test_local_playback_lifecycle(api, monkeypatch):
    http, admin, client, (node, _) = api
    task = create(http, client)
    path = "/admin/platform/tasks/" + task
    assert http.get(path, headers=admin).json()["archive"]["state"] == "pending"
    assert http.get(path + "/video", headers=admin).status_code == 404
    job, fields = bind(http, node)
    assert upload(http, fields, b"bad").status_code == 400
    assert http.get(path, headers=admin).json()["archive"]["state"] == "archive_failed"
    upload(http, fields).raise_for_status()
    detail = http.get(path, headers=admin).json()
    assert detail["archive"] == {"state":"available", "bytes":len(SAMPLE), "storage":"local"}
    assert detail["completed_at"] and detail["delivered_at"] and detail["result"]["width"] > 0
    assert http.get("/admin/state", headers=admin).json()["jobs"][0]["can_play"]
    day = datetime.fromtimestamp(detail["delivered_at"], REPORT_TIMEZONE).date()
    assert http.get("/admin/video-durations", params={"day":day}, headers=admin).json()["rows"][0]["can_play"]
    token = http.post(path + "/playback-token", headers=admin, json={"purpose":"download"}).json()
    url = token["url"]
    assert http.get(url).content == SAMPLE
    for header, start, end in [("bytes=1-20",1,20), ("bytes=-8",len(SAMPLE)-8,len(SAMPLE)-1),
                               ("bytes=128-",128,len(SAMPLE)-1)]:
        res = http.get(url, headers={"Range":header})
        assert res.status_code == 206 and res.content == SAMPLE[start:end+1]
        assert int(res.headers["content-length"]) == end-start+1
        assert res.headers["content-range"] == f"bytes {start}-{end}/{len(SAMPLE)}"
        assert "attachment" in res.headers["content-disposition"]
    res = http.get(url, headers={"Range":"bytes=9999999-"})
    assert res.status_code == 416 and res.headers["content-range"] == f"bytes */{len(SAMPLE)}"
    with monkeypatch.context() as m:
        m.setattr(admin_media.time, "time", lambda: token["expires_at"])
        assert http.get(url).status_code == 403
    seedance.video_path(task).unlink()
    assert http.get(path, headers=admin).json()["archive"]["state"] == "missing"
    assert not http.get("/admin/state", headers=admin).json()["jobs"][0]["can_play"]
    assert http.get(url).status_code == 404
    with db(True) as c:
        c.execute("UPDATE seedance_tasks SET media_removed=1 WHERE id=?", (task,))
    assert http.get(path, headers=admin).json()["archive"]["state"] == "removed"


def test_legacy_task(fresh_api):
    http, admin, *_ = fresh_api
    with db(True) as c:
        insert_job(c, "old-job", "legacy", "", {"task_name":"旧任务", "duration":3, "prompt":"纸船",
                   "result_push_token":"private-worker-secret"}, [])
    path = "/admin/platform/tasks/old-job"
    res = http.get(path, headers=admin)
    assert "private-worker-secret" not in res.text
    d = res.json()
    assert d["request"] is None and d["defaults"] is None and d["task_id"] is None
    assert d["worker_parameters"]["duration"] == 3 and d["prompt"] == "纸船"
    assert d["archive"]["state"] == "unrecorded" and d["completed_at"] is None
    assert http.get(path + "?raw=true", headers=admin).status_code == 404
    assert http.get(path + "/video", headers=admin).status_code == 404


def test_s3_range_is_forwarded(api, monkeypatch):
    http, admin, client, (node, _) = api
    task = create(http, client)
    _, fields = bind(http, node)
    upload(http, fields).raise_for_status()
    with db(True) as c:
        c.execute("UPDATE video_results SET backend='s3',object_key='object.mp4' WHERE task=?", (task,))
    calls = []
    class Storage:
        def head_object(self, **kwargs):
            return {"ContentLength":len(SAMPLE)}
        def get_object(self, **kwargs):
            calls.append(kwargs)
            return {"Body":io.BytesIO(SAMPLE[16:32]), "ContentLength":16}
    monkeypatch.setenv("HUB_S3_BUCKET", "archive")
    monkeypatch.setattr(result_storage, "s3", Storage)
    url = http.post(f"/admin/platform/tasks/{task}/playback-token", headers=admin).json()["url"]
    res = http.get(url, headers={"Range":"bytes=16-31"})
    assert res.status_code == 206 and res.content == SAMPLE[16:32]
    assert res.headers["content-length"] == "16" and res.headers["content-range"] == f"bytes 16-31/{len(SAMPLE)}"
    assert calls == [{"Bucket":"archive", "Key":"object.mp4", "Range":"bytes=16-31"}]


def test_uploaded_original_is_scoped_to_task_owner(api, monkeypatch):
    http, admin, client, _ = api
    # Keep the task in its real pre-materialization phase.
    monkeypatch.setattr(seedance, "prepare_one", lambda: False)
    from test_platform import image_bytes
    png = image_bytes()
    stored = http.post("/platform/v1/assets", files={"file":("image.png", png)}, headers=client).json()
    tid = create(http, client, content=[
        {"type":"image_url", "image_url":{"url":"asset://" + stored["id"]}},
        {"type":"image_url", "role":"last_frame", "image_url":{"url":"https://images.example/frame.png"}}])
    path = "/admin/platform/tasks/" + tid
    assets = http.get(path + "/assets", headers=admin).json()
    assert assets[0]["origin"] == "upload" and assets[1]["state"] == "pending"
    assert http.get(path + "/assets/0", headers=admin).content == png
    assert http.get(path + "/assets/1", headers=admin).status_code == 404
    http.post("/admin/keys", headers=admin, json={"name":"other-upload-owner"}).raise_for_status()
    with db(True) as c:
        c.execute("""UPDATE uploaded_assets SET account=(SELECT id FROM billing_accounts
                     WHERE name='other-upload-owner') WHERE id=?""", (stored["id"],))
    assert http.get(path + "/assets/0", headers=admin).status_code == 404
