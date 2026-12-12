import os

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator

from seedance_http import parse_url


class MediaSettings(BaseModel):
    public_base_url: str | None = None
    upload_base_url: str | None = None
    video_retention_days: int | None = Field(default=None, ge=0, le=2147483647)

    @field_validator("public_base_url", "upload_base_url")
    @classmethod
    def root_url(cls, value):
        if value is None or not value.strip():
            return None
        value = value.strip()
        parts = parse_url(value)
        if parts.path not in ("", "/") or "?" in value or "#" in value:
            raise HTTPException(422, "请填写 HTTP(S) 根地址，例如 http://topnpu.cn:8771")
        return value.rstrip("/")


def overrides(c):
    return dict(c.execute("""SELECT name,value FROM platform_settings
                             WHERE name IN ('public_base_url','upload_base_url','video_retention_days')"""))


def default_public_base():
    base = os.getenv("HUB_SEEDANCE_BASE_URL")
    if base:
        return base.rstrip("/")
    host = os.getenv("HUB_HOST", "127.0.0.1")
    host = {"*": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    authority = f"[{host}]" if ":" in host else host
    return f"http://{authority}:{os.getenv('HUB_PORT', '8771')}"


def defaults():
    return dict(public_base_url=default_public_base(),
                upload_base_url=(os.getenv("HUB_SEEDANCE_UPLOAD_BASE_URL") or "").rstrip("/"),
                video_retention_days=int(os.getenv("HUB_VIDEO_RETENTION_DAYS", "0")))


def effective(c):
    values = defaults() | overrides(c)
    values["upload_base_url"] = values["upload_base_url"] or values["public_base_url"]
    return values
