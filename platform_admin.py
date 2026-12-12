"""Administrative API for the public gateway. Mounted behind the Hub admin dependency."""
import json
import os
import sqlite3
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import gateway
import model_catalog
from db import db, event

router = APIRouter(prefix="/admin/platform")


class User(BaseModel):
    name: str = Field(min_length=1, max_length=96, pattern=r".*\S.*")
    enabled: bool = True


class Switch(BaseModel):
    enabled: bool


class Settings(BaseModel):
    max_inflight: int = Field(ge=0, le=1000000)


def max_inflight(c):
    row = c.execute("SELECT value FROM platform_settings WHERE name='max_inflight'").fetchone()
    return int(row[0] if row else os.getenv("HUB_MAX_INFLIGHT", "0"))


@router.get("")
def overview(offset: Annotated[int, Query(ge=0)] = 0):
    with db() as c:
        users = [dict(r) for r in c.execute("SELECT * FROM platform_users ORDER BY id")]
        keys = [dict(r) for r in c.execute("""SELECT a.id,a.name,p.user_id,COALESCE(p.enabled,1) AS enabled,
                p.expires_at,p.models,COALESCE(p.concurrency,0) AS concurrency,COALESCE(p.rpm,0) AS rpm,
                COALESCE(p.daily_seconds,0) AS daily_seconds FROM billing_accounts a LEFT JOIN key_policies p
                ON p.account=a.id WHERE a.key_hash IS NOT NULL ORDER BY a.id""")]
        for key in keys:
            key["models"] = json.loads(key["models"]) if key["models"] is not None else None
        models = {r[0]:bool(r[1]) for r in c.execute("SELECT model,enabled FROM model_settings")}
        for profile in model_catalog.available(c):
            models.setdefault(profile["id"], True)
        calls = [dict(r) for r in c.execute("""SELECT at,account,method,route,status FROM api_calls
                                               ORDER BY id DESC LIMIT 50 OFFSET ?""", (offset,))]
        callbacks = [dict(r) for r in c.execute("SELECT * FROM callback_log ORDER BY id DESC LIMIT 50")]
        legacy = [dict(r) for r in c.execute("""SELECT n.id,n.name,l.profiles FROM nodes n
                  LEFT JOIN node_models m ON m.node=n.id LEFT JOIN legacy_models l ON l.node=n.id
                  WHERE n.deleted=0 AND n.instance!='' AND m.node IS NULL ORDER BY n.name""")]
        for node in legacy:
            node["profiles"] = json.loads(node["profiles"]) if node["profiles"] else [model_catalog.LEGACY]
        return dict(users=users, keys=keys, models=models, legacy_nodes=legacy, profiles=model_catalog.available(c),
                    calls=calls, callbacks=callbacks, max_inflight=max_inflight(c))


@router.post("/users")
def create_user(user: User):
    try:
        with db(True) as c:
            return {"id":c.execute("INSERT INTO platform_users(name,enabled) VALUES(?,?)",
                                   (user.name.strip(), user.enabled)).lastrowid}
    except sqlite3.IntegrityError:
        raise HTTPException(409, "用户名已存在")


@router.put("/users/{uid}")
def update_user(uid: int, user: User):
    try:
        with db(True) as c:
            if not c.execute("UPDATE platform_users SET name=?,enabled=? WHERE id=?",
                             (user.name.strip(),user.enabled,uid)).rowcount:
                raise HTTPException(404, "用户不存在")
    except sqlite3.IntegrityError:
        raise HTTPException(409, "用户名已存在")
    return {"ok":True}


@router.delete("/users/{uid}")
def delete_user(uid: int):
    with db(True) as c:
        c.execute("UPDATE key_policies SET enabled=0,user_id=NULL WHERE user_id=?", (uid,))
        if not c.execute("DELETE FROM platform_users WHERE id=?", (uid,)).rowcount:
            raise HTTPException(404, "用户不存在")
    return {"ok":True}


@router.put("/keys/{account}")
def update_policy(account: int, policy: gateway.KeyPolicy):
    with db(True) as c:
        gateway.set_policy(c, account, policy)
        event(c, "密钥", str(account), "已更新权限和限额")
    return {"ok":True}


@router.put("/models/{model}")
def update_model(model: gateway.ModelID, switch: Switch):
    with db(True) as c:
        c.execute("INSERT OR REPLACE INTO model_settings VALUES(?,?)", (model, switch.enabled))
    return {"ok":True}


@router.put("/settings")
def update_settings(settings: Settings):
    with db(True) as c:
        c.execute("INSERT OR REPLACE INTO platform_settings VALUES('max_inflight',?)", (settings.max_inflight,))
    return {"ok":True}


@router.get("/tasks/{task_id}")
def task_detail(task_id: str):
    with db() as c:
        row = c.execute("""SELECT t.job,t.status,g.request,v.backend,v.sha256,v.size,v.metadata
                           FROM seedance_tasks t LEFT JOIN generation_requests g ON g.job=t.job
                           LEFT JOIN video_results v ON v.task=t.id WHERE t.id=? OR t.job=?""",
                        (task_id,task_id)).fetchone()
        if not row:
            raise HTTPException(404,"Seedance 任务不存在")
        records = [dict(r) for r in c.execute(
            "SELECT at,node,status,snapshot FROM execution_records WHERE job=? ORDER BY id", (row["job"],))]
        return {"status":row["status"],"request":json.loads(row["request"]) if row["request"] else None,
                "execution":records,"storage":row["backend"],"sha256":row["sha256"],"bytes":row["size"],
                "result":json.loads(row["metadata"]) if row["metadata"] else None}


@router.put("/nodes/{node}/legacy-models")
def legacy_node_models(node: str, profiles: list[model_catalog.ModelProfile]):
    if len(profiles) > 128:
        raise HTTPException(422, "每个节点最多配置 128 个模型")
    for profile in profiles:
        if ("omni_reference" in profile.modes or profile.generate_audio or profile.watermark or profile.resolutions):
            raise HTTPException(422, "扩展执行参数需由节点主动声明")
    with db(True) as c:
        if not c.execute("SELECT 1 FROM nodes WHERE id=? AND deleted=0", (node,)).fetchone():
            raise HTTPException(404,"节点不存在")
        if c.execute("SELECT 1 FROM node_models WHERE node=?", (node,)).fetchone():
            raise HTTPException(409,"此节点从执行渠道同步模型")
        c.execute("INSERT OR REPLACE INTO legacy_models VALUES(?,?)",
                  (node,json.dumps([p.model_dump() for p in profiles])))
    return {"ok":True}
