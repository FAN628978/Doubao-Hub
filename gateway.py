"""Caller policies and admission control shared by both public API protocols."""
import hashlib
import hmac
import json
import time
from typing import Annotated

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from db import db, digest

ModelID = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")]


class KeyPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int | None = Field(None, ge=1)
    enabled: bool = True
    expires_at: int | None = Field(None, ge=0)
    models: list[ModelID] | None = Field(None, max_length=256)
    concurrency: int = Field(0, ge=0, le=1000000)
    rpm: int = Field(0, ge=0, le=1000000)
    daily_seconds: int = Field(0, ge=0, le=1000000000)


def set_policy(c, account, policy):
    if not c.execute("SELECT 1 FROM billing_accounts WHERE id=? AND key_hash IS NOT NULL", (account,)).fetchone():
        raise HTTPException(404, "调用方密钥不存在")
    if policy.user_id and not c.execute("SELECT 1 FROM platform_users WHERE id=?", (policy.user_id,)).fetchone():
        raise HTTPException(404, "用户不存在")
    c.execute("""INSERT OR REPLACE INTO key_policies
                 (account,user_id,enabled,expires_at,models,concurrency,rpm,daily_seconds)
                 VALUES(?,?,?,?,?,?,?,?)""", (account, policy.user_id, policy.enabled, policy.expires_at,
                 json.dumps(policy.models) if policy.models is not None else None,
                 policy.concurrency, policy.rpm, policy.daily_seconds))


def active_policy(c, account):
    row = c.execute("""SELECT a.key_hash,p.*,u.enabled AS user_enabled FROM billing_accounts a
                       LEFT JOIN key_policies p ON p.account=a.id LEFT JOIN platform_users u ON u.id=p.user_id
                       WHERE a.id=?""", (account,)).fetchone()
    if (not row or not row["key_hash"] or row["enabled"] == 0 or row["user_enabled"] == 0
            or row["expires_at"] is not None and row["expires_at"] <= time.time()):
        raise HTTPException(401, "调用方密钥已失效")
    return row


def authenticate(request: Request, key: str):
    with db(True) as c:
        row = c.execute("SELECT id FROM billing_accounts WHERE key_hash=?", (digest(key),)).fetchone()
        if not row:
            raise HTTPException(401, "调用方密钥无效")
        account = row["id"]
        request.state.call_account = account
        policy = active_policy(c, account)
        now = time.time()
        if policy["rpm"] and c.execute(
            "SELECT count(*) FROM api_calls WHERE account=? AND at>? AND metered=1",
            (account, now - 60)).fetchone()[0] >= policy["rpm"]:
            raise HTTPException(429, "超过每分钟请求额度")
        request.state.api_call = c.execute("INSERT INTO api_calls(account,at,method,route) VALUES(?,?,?,?)",
            (account, now, request.method, request.scope["route"].path)).lastrowid
        return account


class CallLog:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        def finish(route, state, status):
            with db(True) as c:
                if state.get("api_call"):
                    c.execute("UPDATE api_calls SET status=? WHERE id=?", (status,state["api_call"]))
                else:
                    c.execute("""INSERT INTO api_calls(account,at,method,route,status,metered)
                                 VALUES(?,?,?,?,?,0)""", (state.get("call_account"),time.time(),scope["method"],route,status))

        async def record(message):
            route = getattr(scope.get("route"), "path", "")
            state = scope.get("state", {})
            if message["type"] == "http.response.start" and (state.get("api_call") or route.startswith(("/api/v3/", "/platform/v1/"))):
                await run_in_threadpool(finish, route, state, message["status"])
            await send(message)

        await self.app(scope, receive, record)


def allowed(policy, model):
    return policy["models"] is None or model in json.loads(policy["models"])


def admit(c, account, seconds, model):
    policy = active_policy(c, account)
    if not allowed(policy, model):
        raise HTTPException(403, "密钥没有此模型的使用权限")
    if policy["concurrency"]:
        active = c.execute("""SELECT count(*) FROM billing_jobs b JOIN jobs j ON j.id=b.job
                              WHERE b.account=? AND j.settled=0 AND j.phase!='closed'""", (account,)).fetchone()[0]
        if active >= policy["concurrency"]:
            raise HTTPException(429, "超过并发任务额度")
    if policy["daily_seconds"]:
        midnight = int(time.time()) // 86400 * 86400
        used = c.execute("SELECT COALESCE(sum(seconds),0) FROM billing_jobs WHERE account=? AND created>=?",
                         (account, midnight)).fetchone()[0]
        if used + seconds > policy["daily_seconds"]:
            raise HTTPException(429, "超过今日提交秒数额度")


def callback_secret(c, account):
    master = c.execute("SELECT value FROM platform_settings WHERE name='callback_master'").fetchone()[0]
    return hmac.new(bytes.fromhex(master), str(account).encode(), hashlib.sha256).hexdigest()
