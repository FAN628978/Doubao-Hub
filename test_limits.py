import hashlib
from test_hub import fields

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
        assert http.post("/api/v1/videos",data=fields(i),headers=client).is_success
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

def test_docs_uses_actual_h3_credentials(api):
    http,_,client,_=api
    assert http.get("/docs",headers=client).status_code==200
    assert http.get("/docs",headers={"X-API-Key":"incorrect"}).status_code==401
    assert http.get("/docs").status_code==401
    assert http.get("/docs",headers={"Accept":"text/html"}).status_code==200

