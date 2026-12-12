import sqlite3
from concurrent.futures import ThreadPoolExecutor

from db import db, digest, init
from seedance import TASKS
from test_hub import beat, submit_task, upload_result
from test_seedance import MODEL


def new_account(http, admin, name):
    key = http.post("/admin/keys", headers=admin, json={"name": name}).raise_for_status().json()["key"]
    auth = {"Authorization": "Bearer " + key}
    account = http.get("/platform/v1/usage", headers=auth).raise_for_status().json()
    assert account["balance_seconds"] == account["calls"] == 0
    return key, account["account_id"]


def test_billing_balance_concurrency_and_isolation(fresh_api):
    http, admin, original, _ = fresh_api
    key, account = new_account(http, admin, "budget")
    client = auth = {"Authorization":"Bearer "+key}
    credit = f"/admin/billing/{account}/adjustments"
    create = lambda i: submit_task(http,client,i,duration=4)
    usage = lambda: http.get("/platform/v1/usage", headers=auth).json()
    assert create(1).status_code == 402
    assert http.post(credit, headers=auth, json={"delta_seconds":4, "request_id":"1"}).status_code == 401
    def adjust(delta, request_id):
        return http.post(credit, headers=admin, json={"delta_seconds":delta, "request_id":request_id})
    assert adjust(4, "1").json() == adjust(4, "1").json() == {"balance_seconds":4}
    assert adjust(8, "1").status_code == 409
    assert adjust(-5, "2").status_code == 409
    assert adjust(2, "3").is_success and adjust(-2, "4").is_success
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(create, (1,2)))
    assert sorted(r.status_code for r in results) == [200,402]
    i = next(i for i,r in enumerate(results,1) if r.status_code == 200)
    assert create(i).status_code == 200
    tid = results[i-1].json()["id"]
    assert http.get(TASKS+"/"+tid, headers=original).status_code == 404
    view = usage()
    assert (view["calls"],view["balance_seconds"],view["used_seconds"]) == (1,0,4)
    http.delete(TASKS+"/"+tid, headers=client).raise_for_status()
    assert usage()["refunded_seconds"] == 0
    with db() as c:
        assert c.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1


def test_seedance_refunds_only_operator_and_retains_revoked_history(api):
    http, admin, original, (node,_) = api
    key, account = new_account(http, admin, "studio")
    auth = {"Authorization":"Bearer "+key}
    def create():
        return http.post(TASKS, headers=auth, json={"model":MODEL,"duration":5,"content":[{"type":"text","text":"sea"}]})
    assert create().json()["error"]["code"] == "InsufficientBalance"
    http.post(f"/admin/billing/{account}/adjustments", headers=admin, json={"delta_seconds":15, "request_id":"credit"}).raise_for_status()
    one, two, three = [create().raise_for_status().json()["id"] for _ in range(3)]
    assert create().status_code == 402
    http.delete(TASKS+"/"+one, headers=auth).raise_for_status()
    def job_for(task):
        with db() as c:
            return c.execute("SELECT job FROM seedance_tasks WHERE id=?", (task,)).fetchone()[0]
    path = "/admin/jobs/" + job_for(two) + "/cancel"
    assert http.post(path,headers=original).status_code == 401
    http.post(path,headers=admin).raise_for_status()
    assert http.post(path,headers=admin).status_code == 409
    beat(http,node,"a")
    jid=http.post("/agent/claim",headers=node).json()["job_id"]
    assert jid == job_for(three)
    http.post("/agent/begin/"+jid,headers=node).raise_for_status()
    http.post("/agent/jobs/"+jid+"/report",headers=node,json={"status":"failed","error_code":"RenderError"}).raise_for_status()
    usage=http.get("/platform/v1/usage",headers=auth).json()
    assert (usage["calls"],usage["charged_seconds"],usage["refunded_seconds"],usage["balance_seconds"]) == (3,15,5,5)
    assert {e["reference"] for e in usage["entries"] if e["kind"]=="refund"} == {two}
    http.delete("/admin/keys/client/studio", headers=admin).raise_for_status()
    replacement, new_id = new_account(http,admin,"studio")
    assert new_id != account
    assert http.get(TASKS+"/"+one,headers={"Authorization":"Bearer "+replacement}).status_code == 404
    assert http.get(f"/admin/billing/{account}",headers=admin).json()["used_seconds"] == 10


def test_node_cancel_confirmation_and_repeated_reports(api):
    http, admin, client, (node,_) = api
    beat(http,node,"a")
    def submit(i):
        submit_task(http,client,i).raise_for_status()
        jid=http.post("/agent/claim",headers=node).json()["job_id"]
        http.post("/agent/begin/"+jid,headers=node).raise_for_status()
        return jid
    def report(jid):
        for _ in range(2):
            http.post("/agent/jobs/"+jid+"/report",headers=node,json={
                "status":"failed","error_code":"USER_CANCELED","delivery_state":"delivered"}).raise_for_status()
    report(submit(1))
    jid = submit(2)
    with db(True) as c:
        c.execute("UPDATE nodes SET seen=0 WHERE id='a'")
    assert http.post(f"/admin/jobs/{jid}/cancel",headers=admin).status_code == 503
    report(jid)
    balance=http.get("/platform/v1/usage",headers=client).json()
    assert balance["balance_seconds"] == 1000 and balance["refunded_seconds"] == 10


def test_existing_keys_migrate_once_with_zero_balance(tmp_path,monkeypatch):
    monkeypatch.setenv("HUB_DATA",str(tmp_path))
    with sqlite3.connect(tmp_path/"hub.sqlite3") as c:
        c.execute("CREATE TABLE keys(hash TEXT PRIMARY KEY,role TEXT,name TEXT,created INTEGER,UNIQUE(role,name))")
        c.execute("INSERT INTO keys VALUES(?,'client','old',1)", (digest("old-value"),))
    init()
    with db(True) as c:
        row=c.execute("SELECT id,balance FROM billing_accounts").fetchone()
        assert row["balance"] == 0
        c.execute("UPDATE billing_accounts SET balance=42")
    init()
    with db() as c:
        assert [tuple(r) for r in c.execute("SELECT id,balance FROM billing_accounts")] == [(row["id"],42)]



def test_seedance_billed_retry_reuses_paid_job(fresh_api):
    http, admin, _, _ = fresh_api
    key, account = new_account(http, admin, "retry")
    auth = {"Authorization": "Bearer " + key, "Idempotency-Key": "scene-1"}
    body = {"model": MODEL, "duration": 5, "content": [{"type":"text", "text":"sea"}]}
    http.post(f"/admin/billing/{account}/adjustments", headers=admin,
              json={"delta_seconds":5,"request_id":"setup"}).raise_for_status()
    with ThreadPoolExecutor(3) as pool:
        ids = list(pool.map(lambda _: http.post(TASKS, headers=auth, json=body).raise_for_status().json()["id"], range(3)))
    assert len(set(ids)) == 1
    assert http.post(TASKS, headers=auth, json={**body, "duration":4}).status_code == 409
    result = http.get("/platform/v1/usage", headers=auth).json()
    assert (result["balance_seconds"], result["calls"]) == (0, 1)
