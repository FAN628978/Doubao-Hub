import json

import pytest

from db import db
from test_hub import beat, fields


@pytest.mark.parametrize("token", [None, "t" * 32])
def test_myh3_callback_is_delivered_without_a_hub_route(api, token):
    http, admin, client, (node, _) = api
    data = fields()
    data["result_push_url"] = "https://myh3.example:8443/prefix/api/v1/doubao-results/1?h3_execution=7"
    if token:
        data["result_push_token"] = token
    else:
        del data["result_push_token"]
    beat(http, node, "a")
    assert http.post("/api/v1/videos", headers=client, data=data).status_code == 202
    assert http.post("/agent/claim", headers=node).json()["job_id"] == "job_1"
    assert http.post("/agent/begin/job_1", headers=node).is_success
    result = http.get("/agent/jobs/job_1", headers=node).json()["fields"]
    assert result["result_push_url"] == data["result_push_url"]
    assert result.get("result_push_token") == token
    assert http.post("/api/v1/videos", headers=client, data=data).is_success
    changed = {**data, "result_push_url": data["result_push_url"].replace(".example", ".invalid")}
    assert http.post("/api/v1/videos", headers=client, data=changed).status_code == 409
    assert http.put("/admin/callback-route", headers=admin, json={"url":"http://unused"}).status_code == 404


@pytest.mark.parametrize("url", [None, "/api/v1/doubao-results/1", "ftp://myh3/api/v1/doubao-results/1",
                                 "https://user@myh3/api/v1/doubao-results/1", "http://myh3:0/api/v1/doubao-results/1"])
def test_new_job_requires_valid_myh3_callback(api, url):
    http, _, client, _ = api
    data = fields()
    if url is None:
        del data["result_push_url"]
    else:
        data["result_push_url"] = url
    assert http.post("/api/v1/videos", headers=client, data=data).status_code == 422


def test_pending_legacy_job_uses_its_saved_node_route(api):
    http, _, client, (a,b) = api
    data = fields()
    beat(http,a,"a")
    beat(http,b,"b")
    assert http.post("/api/v1/videos", headers=client, data=data).is_success
    with db(True) as c:
        data["result_push_url"] = "/api/v1/doubao-results/1"
        c.execute("UPDATE jobs SET fields=? WHERE id='job_1'", (json.dumps(data),))
        c.execute("INSERT INTO callback_routes VALUES ('b','http://old:6001')")
    assert http.post("/agent/claim",headers=a).json()["job_id"] is None
    assert http.post("/agent/claim",headers=b).json()["job_id"] == "job_1"
    assert http.post("/agent/begin/job_1",headers=b).is_success
    assert http.get("/agent/jobs/job_1",headers=b).json()["fields"]["result_push_url"] == "http://old:6001/api/v1/doubao-results/1"
