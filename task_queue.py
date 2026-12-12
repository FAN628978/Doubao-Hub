"""Paginated admin queue projection. Never select request bodies or media blobs."""
import json

import admin_media
from task_inspection import sanitize


STATE = """COALESCE(t.status, CASE WHEN json_extract(j.snapshot,'$.error_code')='USER_CANCELED' THEN 'cancelled'
           WHEN j.status='failed' THEN 'failed' WHEN j.status='downloaded' THEN 'succeeded'
           WHEN j.phase='bound' THEN 'running' ELSE 'queued' END)"""
SOURCE = """ FROM jobs j LEFT JOIN seedance_tasks t ON t.job=j.id
             LEFT JOIN billing_jobs b ON b.job=j.id LEFT JOIN billing_accounts a ON a.id=b.account """
CALLER = "COALESCE('account:'||a.id,t.owner,'')"
ORDER = """ ORDER BY (j.phase='waiting') DESC, CASE WHEN j.phase='waiting' THEN j.pin_order END DESC,
            CASE WHEN j.phase='waiting' THEN j.created END, j.created DESC,j.id """


def listing(c, status, caller, node, search, page, limit):
    where, args = [], []
    for column, value in ((STATE, status), (CALLER, caller), ("COALESCE(j.node,j.target_node,'')", node)):
        if value:
            where.append(column + "=?")
            args.append(value)
    if search.strip():
        where.append("""(instr(lower(j.id),?) OR instr(lower(t.id),?) OR instr(lower(j.title),?) OR
                      instr(lower(json_extract(j.fields,'$.prompt')),?) OR instr(lower(t.model),?))""")
        args.extend([search.strip().lower()] * 5)
    clause = " WHERE " + " AND ".join(where) if where else ""
    counts = dict(c.execute("SELECT " + STATE + ", count(*) FROM jobs j LEFT JOIN seedance_tasks t ON t.job=j.id GROUP BY 1"))
    total = c.execute("SELECT count(*)" + SOURCE + clause, args).fetchone()[0]
    page = min(page, max(1, (total + limit - 1)//limit))
    rows = [dict(r) for r in c.execute("""SELECT j.id,t.id AS task_id,j.title,j.duration,j.created,j.phase,j.status,
            j.node,j.target_node,j.delivery,j.pin_order,j.snapshot,
            substr(COALESCE(json_extract(j.fields,'$.prompt'),j.title),1,400) AS prompt,
            COALESCE(t.model,json_extract(j.fields,'$.model')) AS model,json_extract(j.fields,'$.ratio') AS ratio,
            COALESCE(a.name,t.owner) AS caller, """ + STATE + """ AS state,
            COALESCE(g.reference_count,(SELECT count(*) FROM assets x WHERE x.job=j.id)) AS references_count
            """ + SOURCE + " LEFT JOIN generation_requests g ON g.job=j.id" + clause + ORDER + " LIMIT ? OFFSET ?",
            [*args, limit, (page-1)*limit])]
    for row in rows:
        row["snapshot"] = json.loads(row["snapshot"] or "{}")
    callers = [dict(r) for r in c.execute("SELECT DISTINCT " + CALLER + " AS id, COALESCE(a.name,t.owner) AS name"
                                           + SOURCE + " WHERE " + CALLER + "!='' ORDER BY name,id")]
    return dict(items=sanitize(admin_media.mark_playable(c, rows)), counts=counts, total=total, page=page,
                page_size=limit, callers=sanitize(callers))
