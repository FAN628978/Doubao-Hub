import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import io
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
import wave

import pytest
import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

import input_media
import model_catalog
import result_storage
import seedance
from agent.ark_worker import ArkWorker
from db import db, init
from hub import app
from test_hub import beat
from test_seedance import MODEL, TASKS, bind, claim_ready, create

SAMPLE = (Path(__file__).parent / "tests/fixtures/sample.mp4").read_bytes()
TEXT = {"model":MODEL, "content":[{"type":"text","text":"海浪"}]}


def image_bytes():
    buf = io.BytesIO()
    Image.new("RGB",(128,128),"blue").save(buf,"PNG")
    return buf.getvalue()


def audio_bytes():
    buf = io.BytesIO()
    with wave.open(buf,"wb") as wav:
        wav.setparams((1,2,8000,0,"NONE",""))
        wav.writeframes(bytes(16000))
    return buf.getvalue()


def platform(http,admin):
    return http.get("/admin/platform",headers=admin).raise_for_status().json()


def test_media_settings_apply_to_new_tasks_and_reset_to_environment(api, monkeypatch):
    http, admin, client, _ = api
    path = "/admin/platform/media-settings"
    monkeypatch.setenv("HUB_SEEDANCE_BASE_URL", "http://topnpu.cn:8771")
    monkeypatch.delenv("HUB_SEEDANCE_UPLOAD_BASE_URL", raising=False)
    first = create(http, client)
    changes = {"public_base_url":"https://video.example/", "upload_base_url":"http://node.example:8771",
               "video_retention_days":7}
    assert not http.put(path, headers=client, json=changes).is_success
    http.put(path, headers=admin, json=changes).raise_for_status()
    second = create(http, client)
    assert platform(http, admin)["media_settings"]["public_base_url"] == "https://video.example"
    assert http.put(path, headers=admin, json={"public_base_url":"https://video.example/api/v3"}).status_code == 422
    http.put(path, headers=admin, json={"upload_base_url":None}).raise_for_status()
    third = create(http, client)
    http.put(path, headers=admin, json={"public_base_url":None}).raise_for_status()
    fourth = create(http, client)
    with db() as c:
        for task, base, upload in [(first, "http://topnpu.cn:8771", "http://topnpu.cn:8771"),
                                   (second, "https://video.example", "http://node.example:8771"),
                                   (third, "https://video.example", "https://video.example"),
                                   (fourth, "http://topnpu.cn:8771", "http://topnpu.cn:8771")]:
            row = c.execute("""SELECT t.base,j.fields FROM seedance_tasks t JOIN jobs j ON t.job=j.id
                               WHERE t.id=?""", (task,)).fetchone()
            assert row["base"] == base
            assert json.loads(row["fields"])["result_push_url"].startswith(upload + "/worker/results/")
    assert platform(http, admin)["media_settings"] == {"video_retention_days":"7"}


def test_policy_atomic_limits_isolation_and_revocation(api):
    http,admin,client,_ = api
    auth = client
    account = platform(http,admin)["keys"][0]["id"]
    uid = http.post("/admin/platform/users",headers=admin,json={"name":"studio"}).json()["id"]
    path = f"/admin/platform/keys/{account}"
    policy = {"user_id":uid,"models":[MODEL],"concurrency":1,"daily_seconds":6}
    http.put(path,headers=admin,json=policy).raise_for_status()
    assert [m["id"] for m in http.get("/api/v3/models",headers=auth).json()["data"]] == [MODEL]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _:http.post(TASKS,headers=auth,json=TEXT),range(2)))
    assert sorted(r.status_code for r in results) == [200,429]
    task = next(r.json()["id"] for r in results if r.is_success)
    http.delete(TASKS+"/"+task,headers=auth).raise_for_status()
    assert http.post(TASKS,headers=auth,json=TEXT).status_code == 429
    http.put(path,headers=admin,json={**policy,"models":[],"daily_seconds":0}).raise_for_status()
    assert http.post(TASKS,headers=auth,json=TEXT).status_code == 403
    assert http.get("/api/v3/models",headers=auth).json()["data"] == []
    http.put(f"/admin/platform/users/{uid}",headers=admin,json={"name":"studio","enabled":False}).raise_for_status()
    assert http.get(TASKS,headers=auth).status_code == 401
    http.put(f"/admin/platform/users/{uid}",headers=admin,json={"name":"studio","enabled":True}).raise_for_status()
    http.put(path,headers=admin,json={"expires_at":1}).raise_for_status()
    assert http.get(TASKS,headers=auth).status_code == 401
    http.put(path,headers=admin,json={"rpm":1}).raise_for_status()
    with db(True) as c:
        c.execute("UPDATE api_calls SET at=0")
    http.get(TASKS,headers=auth).raise_for_status()
    assert http.get(TASKS,headers=auth).status_code == 429
    overview = platform(http,admin)
    assert auth["Authorization"].split()[-1] not in json.dumps(overview)
    assert overview["calls"][0]["route"] == TASKS


def test_multimodal_native_worker_end_to_end(api, tmp_path, monkeypatch):
    http,admin,client,(a,b) = api
    auth = client
    profile = {**model_catalog.LEGACY, "id":"studio-omni", "executor_model":"ep-video",
               "modes":["omni_reference"],"resolutions":["720p"],"watermark":[False],"generate_audio":[True]}
    beat(http,a,"a")
    http.post("/agent/heartbeat",headers=b,json={"name":"b","instance":"b"*16,"capacity":1,"busy":0,
        "accepting":True,"models":[profile],
        "accounts":[{"id":"1","name":"b","paused":False,"remaining":30,"limit":30}]}).raise_for_status()

    def upload(data,mime):
        return http.post("/platform/v1/assets",headers=auth,files={"file":("asset",data,mime)}).raise_for_status().json()

    img = upload(image_bytes(),"image/png")
    vid = upload(SAMPLE,"video/mp4")
    other = http.post("/admin/keys",headers=admin,json={"name":"other"}).json()["key"]
    assert http.get(urlsplit(img["url"]).path,headers={"Authorization":"Bearer "+other}).status_code == 404
    assert http.get(urlsplit(vid["url"]).path,headers=auth).content == SAMPLE
    assert http.post("/platform/v1/assets",headers=auth,files={"file":("bad",b"invalid","video/mp4")}).status_code == 400
    audio = "data:audio/wav;base64," + base64.b64encode(audio_bytes()).decode()
    content = [{"type":"image_url","role":"reference_image","image_url":{"url":img["url"]}},
               {"type":"text","text":"让图一的船沿着视频中的水流移动"},
               {"type":"image_url","role":"reference_image","image_url":{"url":"asset://"+img["id"]}},
               {"type":"video_url","role":"reference_video","video_url":{"url":vid["url"]}},
               {"type":"audio_url","role":"reference_audio","audio_url":{"url":audio}}]
    body = {"model":"studio-omni","content":content,"watermark":False,"generate_audio":True,"resolution":"720p"}
    assert http.post(TASKS,headers=auth,json={**body,"model":MODEL}).status_code == 400
    assert http.post(TASKS,headers=auth,json={**body,"duration":60}).status_code == 400
    tid = http.post(TASKS,headers=auth,json=body).raise_for_status().json()["id"]
    assert http.post("/agent/claim",headers=a).json()["job_id"] is None
    jid = claim_ready(http,b)
    http.put("/agent/leases/"+jid,headers=b).raise_for_status()
    http.delete("/agent/leases/"+jid,headers=b).raise_for_status()
    assert http.post("/agent/claim",headers=b).json()["job_id"] == jid
    http.post("/agent/begin/"+jid,headers=b).raise_for_status()
    assert http.get("/agent/jobs/"+jid,headers=a).status_code == 404
    sent = []

    def upstream(req):
        if req.method == "POST":
            sent.append(json.loads(req.content))
            for item in sent[-1]["content"]:
                if item["type"] != "text":
                    path = urlsplit(item[item["type"]]["url"]).path
                    assert http.get(path).content == {"image_url":image_bytes(),"video_url":SAMPLE,"audio_url":audio_bytes()}[item["type"]]
            return httpx.Response(200,json={"id":"cgt-render"})
        return httpx.Response(200,json={"status":"succeeded","content":{"video_url":"https://cdn.example/v.mp4"}})

    def download(req):
        assert "authorization" not in req.headers
        if req.method == "GET":
            return httpx.Response(200,content=SAMPLE)
        response = http.post(req.url.path,content=req.content,headers=dict(req.headers))
        return httpx.Response(response.status_code,content=response.content)

    async def render():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://hub") as hub, \
                httpx.AsyncClient(transport=httpx.MockTransport(upstream),base_url="https://ark.example/api/v3/") as ark, \
                httpx.AsyncClient(transport=httpx.MockTransport(download)) as cdn:
            worker = ArkWorker(hub,ark,tmp_path/"worker.sqlite3",{"name":"b"},cdn)
            hub.headers.update(b)
            try:
                await worker.process({"id":jid})
            finally:
                worker.store.close()
    asyncio.run(render())
    assert len(sent)==1 and sent[0]["model"]=="ep-video"
    assert sent[0]["resolution"]=="720p" and sent[0]["watermark"] is False and sent[0]["generate_audio"] is True
    assert [item["type"] for item in sent[0]["content"]] == [item["type"] for item in content]
    assert http.get(urlsplit(sent[0]["content"][-1]["audio_url"]["url"]).path).status_code == 404
    done = http.get(TASKS+"/"+tid,headers=auth).json()
    assert done["status"]=="succeeded" and done["duration"]==5 and done["generate_audio"] is True
    assert http.get(urlsplit(done["content"]["video_url"]).path).content==SAMPLE
    assert http.get("/platform/v1/tasks/"+tid+"/video",headers=auth).content==SAMPLE
    detail = http.get("/admin/platform/tasks/"+tid,headers=admin).json()
    assert detail["request"] == body and detail["sha256"] == hashlib.sha256(SAMPLE).hexdigest()
    http.put("/admin/platform/models/studio-omni",headers=admin,json={"enabled":False}).raise_for_status()
    assert "studio-omni" not in http.get("/api/v3/models",headers=auth).text


def test_signed_callback_is_stable_and_retryable(api,monkeypatch):
    http,admin,client,_ = api
    auth = client
    secret = http.get("/platform/v1/callback-signing-key",headers=auth).json()["secret"]
    attempts = []

    def callback(url,body,headers):
        signed = (headers["X-Hub-Timestamp"]+"."+headers["X-Hub-Event-Id"]+".").encode()+body
        assert hmac.compare_digest(headers["X-Hub-Signature"],"sha256="+hmac.new(secret.encode(),signed,"sha256").hexdigest())
        attempts.append((headers["X-Hub-Event-Id"],json.loads(body)))
        if len(attempts)==1:
            raise OSError()
    monkeypatch.setattr(seedance,"request_url",callback)
    tid = create(http,auth,callback_url="https://events.example/hub")
    deadline = time.monotonic()+6
    while len(attempts)<2 and time.monotonic()<deadline:
        time.sleep(.05)
    assert attempts == [(tid+".queued",http.get(TASKS+"/"+tid,headers=auth).json())]*2
    with db() as c:
        assert [r[0] for r in c.execute("SELECT delivered FROM callback_log ORDER BY id")]==[0,1]


def test_preparation_recovers_and_storage_failure_never_succeeds(api, monkeypatch):
    http,_,client,(node,_) = api
    auth = client
    seen = []

    def fetch(url,limit):
        seen.append(url)
        if len(seen)==1:
            raise TimeoutError()
        return image_bytes()
    monkeypatch.setattr(input_media,"request_url",fetch)
    tid = create(http,auth,content=[{"type":"image_url","image_url":{"url":"https://media.example/frame"}}])
    deadline = time.monotonic()+6
    while len(seen)<2 and time.monotonic()<deadline:
        time.sleep(.05)
    assert len(seen)==2
    init()
    jid,fields = bind(http,node)
    path,token = urlsplit(fields["result_push_url"]).path, {"X-Doubao-Push-Token":fields["result_push_token"]}
    monkeypatch.setenv("HUB_VIDEO_STORAGE","s3")
    def fail(path,key):
        raise HTTPException(503,"存储暂不可用")
    monkeypatch.setattr(result_storage,"put",fail)
    assert http.post(path,headers=token,files={"file":("a.mp4",SAMPLE)}).status_code==503
    assert http.get(TASKS+"/"+tid,headers=auth).json()["status"]=="running"
    objects = {}
    monkeypatch.setattr(result_storage,"put",lambda path,key:objects.update({key:path.read_bytes()}))
    http.post(path,headers=token,files={"file":("a.mp4",SAMPLE)}).raise_for_status()
    done = http.get(TASKS+"/"+tid,headers=auth).json()
    assert done["status"]=="succeeded" and list(objects.values())==[SAMPLE]
    with db() as c:
        assert c.execute("SELECT object_key FROM video_results WHERE task=?", (tid,)).fetchone()[0] in objects


def test_service_restart_preserves_queued_and_bound_generation(api):
    http,_,client,(node,_) = api
    auth = client
    queued = create(http,auth)
    bound = create(http,auth)
    http.delete(TASKS+"/"+queued,headers=auth).raise_for_status()
    jid, fields = bind(http,node)
    queued = create(http,auth)
    with TestClient(app) as restarted:
        assert restarted.get(TASKS+"/"+queued,headers=auth).json()["status"] == "queued"
        assert restarted.get(TASKS+"/"+bound,headers=auth).json()["status"] == "running"
        assert jid in [item["id"] for item in restarted.get("/agent/work", headers=node).json()]
        assert restarted.post("/agent/claim",headers=node).json()["job_id"] is None
        path = urlsplit(fields["result_push_url"]).path
        token = {"X-Doubao-Push-Token":fields["result_push_token"]}
        restarted.post(path,headers=token,files={"file":("result.mp4",SAMPLE)}).raise_for_status()
        restarted.delete(TASKS+"/"+queued,headers=auth).raise_for_status()
    assert http.get(TASKS+"/"+queued,headers=auth).json()["status"]=="cancelled"
    assert http.get("/platform/v1/tasks/"+bound+"/video",headers=auth).content==SAMPLE


def test_official_ark_sdk(fresh_api):
    sdk = pytest.importorskip("volcenginesdkarkruntime")
    http,_,client,_ = fresh_api
    ark = sdk.Ark(base_url="http://testserver/api/v3",api_key=client["Authorization"].removeprefix("Bearer "),http_client=http)
    tasks = ark.content_generation.tasks
    task = tasks.create(**TEXT)
    assert tasks.get(task_id=task.id).status == "queued"
    assert [item.id for item in tasks.list(task_ids=[task.id],status="queued").items] == [task.id]
    tasks.delete(task.id)
    assert tasks.get(task_id=task.id).status == "cancelled"


def test_s3_roundtrip_with_sdk(api,monkeypatch):
    moto = pytest.importorskip("moto")
    http,admin,client,(node,_) = api
    auth = client
    monkeypatch.setenv("AWS_DEFAULT_REGION","us-east-1")
    monkeypatch.setenv("HUB_VIDEO_STORAGE","s3")
    monkeypatch.setenv("HUB_S3_BUCKET","video-archive")
    monkeypatch.delenv("HUB_S3_ENDPOINT",raising=False)
    with moto.mock_aws():
        result_storage.s3().create_bucket(Bucket="video-archive")
        tid = create(http,auth)
        _, fields = bind(http,node)
        http.post(urlsplit(fields["result_push_url"]).path,
                  headers={"X-Doubao-Push-Token":fields["result_push_token"]},
                  files={"file":("vid.mp4",SAMPLE)}).raise_for_status()
        data = http.get(TASKS+"/"+tid,headers=auth).json()
        assert http.get(urlsplit(data["content"]["video_url"]).path).content == SAMPLE
        preview = f"/admin/platform/tasks/{tid}/thumbnail"
        image = http.get(preview, headers=admin).raise_for_status().content
        assert image.startswith(b"\xff\xd8")
        with db(True) as c:
            c.execute("DELETE FROM video_thumbnails WHERE task=?", (tid,))
        assert http.get(preview, headers=admin).raise_for_status().content == image
        media = "/admin/platform/tasks/" + tid + "/video"
        response = http.get(media, headers={**admin, "Range":"bytes=-256"})
        assert response.status_code == 206 and response.content == SAMPLE[-256:]
        assert response.headers["content-range"] == f"bytes {len(SAMPLE)-256}-{len(SAMPLE)-1}/{len(SAMPLE)}"
        assert http.get(media, headers=admin).content == SAMPLE
        http.delete(TASKS+"/"+tid,headers=auth).raise_for_status()
        seedance.maintain_tasks()
        assert result_storage.s3().list_objects_v2(Bucket="video-archive")["KeyCount"]==0


def test_result_upload_without_video_validation(api, monkeypatch):
    http, _, client, (node,_) = api
    tid = create(http,client,ratio="9:16")
    _, fields = bind(http,node)
    path = urlsplit(fields["result_push_url"]).path
    headers = {"X-Hub-Result-Token":fields["result_push_token"]}
    monkeypatch.setenv("PATH", "")
    data = b"unprobed worker output"
    http.post(path, headers=headers, files={"file": ("video.mp4", data)}).raise_for_status()
    done = http.get(TASKS+"/"+tid, headers=client).json()
    assert done["status"] == "succeeded" and done["ratio"] == "9:16"
    assert http.get("/platform/v1/tasks/"+tid+"/video", headers=client).content == data


def test_worker_request_and_private_media(api):
    http, _, client, (node,_) = api
    tid = create(http,client,content=[{"type":"image_url","role":"reference_image",
                 "image_url":{"url":"data:image/png;base64,"+base64.b64encode(image_bytes()).decode()}}])
    jid, _ = bind(http,node)
    payload = http.get("/agent/jobs/"+jid,headers=node).json()
    req = payload["request"]
    assert req["model"] == "Seedance 2.0" and req["duration"] == 5
    media = urlsplit(req["content"][0]["image_url"]["url"]).path
    assert http.get(media).content == image_bytes()
    assert http.get(media.rsplit("/",1)[0]+"/incorrect").status_code == 404
    assert http.get(TASKS+"/"+tid,headers=node).status_code == 401
    upload = urlsplit(payload["fields"]["result_push_url"]).path
    assert http.post(upload,headers=client,files={"file":("v.mp4",SAMPLE)}).status_code == 403
