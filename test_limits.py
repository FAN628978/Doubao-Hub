import hashlib
from test_hub import submit_task, upload_result

def test_shared_profile_and_global_limit(api,monkeypatch):
    http,admin,client,(a,b)=api
    profile=hashlib.sha256(b"same authorized account").hexdigest()
    def beat(key,name,identity,remaining=30):
        r=http.post("/agent/heartbeat",headers=key,json={"instance":name*16,"name":name,
            "capacity":2,"busy":0,"accepting":True,"accounts":[dict(id="local",identity=identity,
            name="sample",paused=False,remaining=remaining,limit=30)]})
        assert r.is_success
    beat(a,"a",profile)
    beat(b,"b",profile)
    for i in (1,2):
        assert submit_task(http,client,i).is_success
    claim=lambda k:http.post("/agent/claim",headers=k).json()["job_id"]
    assert claim(a)=="job_1"
    assert http.post("/agent/begin/job_1",headers=a).is_success
    assert claim(b) is None
    beat(b,"b","",remaining=2)
    assert claim(b) is None
    beat(b,"b","")
    monkeypatch.setenv("HUB_MAX_INFLIGHT","1")
    assert claim(b) is None
    monkeypatch.setenv("HUB_MAX_INFLIGHT","2")
    assert claim(b)=="job_2"
    assert profile not in http.get("/admin/state",headers=admin).text

def test_docs_describes_public_gateway(api):
    http,_,client,_=api
    assert "/api/v3/contents/generations/tasks" in http.get("/docs").text
    assert http.get("/api/v3/models",headers=client).is_success
