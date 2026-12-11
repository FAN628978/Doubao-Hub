"""Prepaid video seconds. All mutations use the caller's SQLite write transaction."""
import time

from fastapi import HTTPException


def charge(c, account, job, seconds, protocol):
    if account is None:
        raise HTTPException(401, "提交视频任务需要调用方密钥")
    debited = c.execute("""UPDATE billing_accounts SET balance=balance-?
                           WHERE id=? AND key_hash IS NOT NULL AND balance>=?""",
                        (seconds, account, seconds)).rowcount
    if not debited:
        active = c.execute("SELECT balance FROM billing_accounts WHERE id=? AND key_hash IS NOT NULL", (account,)).fetchone()
        if not active:
            raise HTTPException(401, "调用方密钥已撤销")
        raise HTTPException(402, f"额度不足，需要 {seconds} 秒，可用 {active['balance']} 秒")
    now = int(time.time())
    c.execute("""INSERT INTO billing_jobs(job,account,seconds,protocol,created,updated) VALUES(?,?,?,?,?,?)""",
              (job, account, seconds, protocol, now, now))


def check_owner(c, jid, account):
    row = c.execute("SELECT account FROM billing_jobs WHERE job=?", (jid,)).fetchone()
    if row and row["account"] != account:
        raise HTTPException(404, "任务不存在")


def request_cancel(c, jid, origin):
    c.execute("UPDATE billing_jobs SET cancel_origin=? WHERE job=? AND cancel_origin IS NULL", (origin, jid))


def confirm_cancel(c, jid):
    # A cancellation reported independently by the execution node is operator-side.
    row = c.execute("""UPDATE billing_jobs SET state='refunded',updated=? WHERE job=? AND state='charged'
                       AND COALESCE(cancel_origin,'operator')='operator' RETURNING account,seconds""",
                    (int(time.time()), jid)).fetchone()
    if row:
        c.execute("UPDATE billing_accounts SET balance=balance+? WHERE id=?", (row["seconds"], row["account"]))


def adjust(c, account, delta, note, request_id):
    old = c.execute("""SELECT delta,note,balance FROM billing_adjustments WHERE account=? AND request_id=?""",
                    (account, request_id)).fetchone()
    if old:
        if old["delta"] != delta or old["note"] != note:
            raise HTTPException(409, "调整编号已被用于其他调整")
        return old["balance"]
    row = c.execute("SELECT balance,key_hash FROM billing_accounts WHERE id=?", (account,)).fetchone()
    if not row:
        raise HTTPException(404, "密钥账户不存在")
    if row["key_hash"] is None:
        raise HTTPException(409, "密钥已撤销")
    balance = row["balance"] + delta
    if balance < 0:
        raise HTTPException(409, "扣减秒数超过当前余额")
    c.execute("UPDATE billing_accounts SET balance=? WHERE id=?", (balance, account))
    c.execute("""INSERT INTO billing_adjustments(account,request_id,delta,balance,note,created)
                 VALUES(?,?,?,?,?,?)""", (account, request_id, delta, balance, note, int(time.time())))
    return balance


def accounts(c, account=None):
    where = "" if account is None else "WHERE a.id=?"
    rows = c.execute(f"""SELECT a.id AS account_id,a.name,a.created,a.balance AS balance_seconds,
                          a.key_hash IS NULL AS revoked, 'client' AS role, COUNT(b.job) AS calls,
                          COALESCE(SUM(b.seconds),0) AS charged_seconds,
                          COALESCE(SUM(CASE WHEN b.state='refunded' THEN b.seconds END),0) AS refunded_seconds
                          FROM billing_accounts a LEFT JOIN billing_jobs b ON b.account=a.id
                          {where} GROUP BY a.id ORDER BY a.created DESC,a.id DESC""",
                     () if account is None else (account,))
    return [{**dict(row), "used_seconds": row["charged_seconds"] - row["refunded_seconds"]} for row in rows]


def usage(c, account, offset):
    result = accounts(c, account)
    if not result:
        raise HTTPException(404, "密钥账户不存在")
    ledger = """SELECT b.created AS time,'charge' AS kind,-b.seconds AS delta,
                       COALESCE(t.id,b.job) AS reference,b.protocol AS note,b.rowid AS seq
                FROM billing_jobs b LEFT JOIN seedance_tasks t ON t.job=b.job WHERE b.account=?
                UNION ALL SELECT b.updated,'refund',b.seconds,COALESCE(t.id,b.job),b.protocol,b.rowid
                FROM billing_jobs b LEFT JOIN seedance_tasks t ON t.job=b.job WHERE b.account=? AND b.state='refunded'
                UNION ALL SELECT created,'adjust',delta,request_id,note,id FROM billing_adjustments WHERE account=?"""
    rows = list(c.execute(ledger + """ ORDER BY time DESC,seq DESC,kind DESC LIMIT 51 OFFSET ?""",
                          (account, account, account, offset)))
    return {**result[0], "entries": [dict(r) for r in rows[:50]], "has_more": len(rows) > 50}
