"""Execution capabilities reported by approved workers and used during dispatch."""
import json
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from gateway import ModelID

Mode = Literal["text2video", "image2video", "first_last_frame", "reference_images", "omni_reference"]
Ratio = Literal["16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "adaptive"]
Resolution = Literal["480p", "720p", "1080p"]


class ModelProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: ModelID
    executor_model: str = Field(min_length=1, max_length=100)
    modes: list[Mode] = Field(min_length=1, max_length=5)
    durations: list[Annotated[int, Field(ge=1, le=60)]] = Field(min_length=1, max_length=60)
    ratios: list[Ratio] = Field(min_length=1, max_length=7)
    resolutions: list[Resolution] = Field(default_factory=list, max_length=3)
    generate_audio: list[bool] = Field(default_factory=list, max_length=2)
    watermark: list[bool] = Field(default_factory=list, max_length=2)


LEGACY = ModelProfile(id="doubao-seedance-2-0-260128", executor_model="Seedance 2.0",
    modes=["text2video", "image2video", "first_last_frame", "reference_images"],
    durations=list(range(4, 16)), ratios=["16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "adaptive"]).model_dump()


def available(c):
    profiles = []
    for row in c.execute("""SELECT COALESCE(m.profiles,l.profiles) FROM nodes n LEFT JOIN node_models m ON n.id=m.node
                            LEFT JOIN legacy_models l ON l.node=n.id
                            WHERE n.deleted=0 AND n.instance!=''"""):
        profiles.extend(json.loads(row[0]) if row[0] is not None else [LEGACY])
    if not c.execute("SELECT 1 FROM nodes WHERE deleted=0 AND instance!='' LIMIT 1").fetchone():
        profiles = [LEGACY]
    disabled = {r[0] for r in c.execute("SELECT model FROM model_settings WHERE enabled=0")}
    return [p for p in profiles if p["id"] not in disabled]


def matches(profile, needs):
    fields = {"mode":"modes", "duration":"durations", "ratio":"ratios", "resolution":"resolutions",
              "generate_audio":"generate_audio", "watermark":"watermark"}
    return profile["id"] == needs["model"] and all(
        needs[k] in profile[v] for k, v in fields.items() if k in needs)


def validate(c, needs):
    profiles = [p for p in available(c) if p["id"] == needs["model"]]
    if not profiles:
        raise HTTPException(400, "模型不可用，请查询 /api/v3/models")
    if not any(matches(p, needs) for p in profiles):
        raise HTTPException(400, "此模型的执行节点不支持请求的参数组合 " + json.dumps(needs, ensure_ascii=False))


def worker_model(c, node, needs):
    if not needs:
        return None
    row = c.execute("""SELECT profiles FROM node_models WHERE node=? UNION ALL
                       SELECT profiles FROM legacy_models WHERE node=? LIMIT 1""", (node,node)).fetchone()
    profiles = json.loads(row[0]) if row else [LEGACY]
    return next((p["executor_model"] for p in profiles if matches(p, needs)), None)


def requirements(c, job):
    row = c.execute("SELECT requirements FROM generation_requests WHERE job=?", (job,)).fetchone()
    return json.loads(row[0]) if row else None
