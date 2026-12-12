import io
import json

from PIL import Image

from db import db
from test_seedance import bind, create
from test_task_inspection import upload


def test_queue_projection_filters_progress_and_thumbnail(api):
    http, admin, client, (node, _) = api
    route = "/admin/task-queue"
    tid = create(http, client, content=[{"type":"text","text":"远山清晨"}])
    jid, fields = bind(http, node)
    assert http.get(route, headers=client).status_code == 401
    def listing(**query):
        return http.get(route, params=query, headers=admin).raise_for_status().json()
    data = listing(status="running", q="清晨")
    row, = data["items"]
    assert row["task_id"] == tid and row["id"] == jid and row["references_count"] == 0
    assert row["caller"] == "studio-test" and row["model"] and row["ratio"] == "16:9"
    assert not row["can_play"] and "progress" not in row["snapshot"]
    assert listing(caller=data["callers"][0]["id"], node=row["node"])["total"] == 1
    assert listing(caller="other")["total"] == listing(status="failed")["total"] == 0
    assert fields["result_push_token"] not in json.dumps(data)
    http.post(f"/agent/jobs/{jid}/report",headers=node,json={"status":"generating","progress":0}).raise_for_status()
    assert listing(q=tid)["items"][0]["snapshot"]["progress"] == 0
    path = f"/admin/platform/tasks/{tid}/thumbnail"
    assert http.get(path, headers=admin).status_code == 404
    upload(http, fields).raise_for_status()
    assert listing(status="succeeded")["items"][0]["can_play"]
    assert http.get(path, headers=client).status_code == 401
    thumb = http.get(path, headers=admin).raise_for_status()
    assert thumb.headers["content-type"] == "image/jpeg"
    img = Image.open(io.BytesIO(thumb.content))
    assert img.format == "JPEG" and img.size == (192,108)
    assert http.get(path, headers=admin).content == thumb.content
    with db(True) as c:
        c.execute("UPDATE seedance_tasks SET media_removed=1 WHERE id=?", (tid,))
    assert http.get(path, headers=admin).status_code == 404


def test_queue_search_and_paginate_thousands(fresh_api):
    http, admin, *_ = fresh_api
    with db(True) as c:
        c.executemany("""INSERT INTO jobs(id,idem,fp,fields,title,created,duration)
                         VALUES(?,?, 'hash','{}',?,?,5)""",
                      [(f"old-{i}",str(i),"夜色" if i%2 else "云海",i) for i in range(3200)])
    def page(**params):
        return http.get("/admin/task-queue", params=params, headers=admin).raise_for_status().json()
    r=page(q="云海", page=64, page_size=25)
    assert r["total"]==1600 and r["counts"]=={"queued":3200} and r["page"]==64
    assert len(r["items"])==25 and r["items"][-1]["id"]=="old-3198"
    assert page(q="old-3199",page=9)["items"][0]["id"]=="old-3199"
    assert page(q="%_")["total"]==0


def test_node_filter_excludes_unused_deleted_registrations(fresh_api):
    http, admin, *_ = fresh_api
    with db(True) as c:
        c.executemany("INSERT INTO nodes(id,instance,name,deleted) VALUES(?,?,'HUAWEI',?)",
                      [(node,node,deleted) for node,deleted in [('active',0),('old',1),('unused',1)]])
        c.execute("""INSERT INTO jobs(id,idem,fp,fields,title,node,status,settled)
                     VALUES('history','history','','{}','历史任务','old','downloaded',1)""")
    data = http.get('/admin/task-queue',headers=admin,params={'node':'old'}).raise_for_status().json()
    assert [(n['id'],n['deleted']) for n in data['nodes'] if n['name']=='HUAWEI'] == [('active',0),('old',1)]
    assert [r['id'] for r in data['items']] == ['history']
