from db import db
from test_hub import submit_task


def test_only_seedance_public_generation_routes(fresh_api):
    http,_,client,_ = fresh_api
    schema = http.get("/openapi.json").json()["paths"]
    assert not any(path.startswith("/api/v1/") for path in schema)
    for path in ("/api/v1/videos","/api/v1/videos/job_1","/api/v1/doubao-capabilities","/api/v1/doubao-results/1"):
        assert http.get(path,headers=client).status_code == 404
        assert http.post(path,headers=client).status_code == 404
    assert submit_task(http,client,result_push_url="https://receiver.example/").status_code == 400
    with db() as c:
        assert c.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
