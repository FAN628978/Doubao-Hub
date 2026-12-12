"""Optional approved worker for an operator-configured Ark endpoint."""
import argparse
import asyncio
import hashlib
import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx

try:
    from .agent import Agent, hub_url, journal_path, read_json, service_tls, single_instance
except ImportError:  # Executed from the downloadable worker bundle.
    from agent import Agent, hub_url, journal_path, read_json, service_tls, single_instance

TASKS = "contents/generations/tasks"


class ArkWorker(Agent):
    def __init__(self, hub, upstream, state, config, downloads):
        super().__init__(hub, upstream, state, config["name"])
        self.config = config
        self.downloads = downloads

    async def heartbeat(self):
        slots = self.config.get("capacity", 1)
        # Each credential is one execution account. Report its real configured admission budget.
        account = {"id":"ark", "name":self.name, "paused":False, "remaining":self.config["account_seconds"],
                   "limit":self.config["account_seconds"],
                   "identity":hashlib.sha256(self.local.headers["Authorization"].encode()).hexdigest()}
        reply = await self.request(self.hub, "POST", "/agent/heartbeat", json={
            "name":self.name, "instance":self.instance, "capacity":slots, "busy":0, "accounts":[account],
            "accepting":True, "models":self.config["models"]})
        return not reply["paused"]

    async def archive(self, jid, url, fields):
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username is not None:
            raise ValueError("上游视频下载地址无效")
        # Never attach the upstream or node credential to the CDN request.
        with tempfile.TemporaryFile() as output:
            async with self.downloads.stream("GET", url) as resp:
                resp.raise_for_status()
                size = 0
                async for chunk in resp.aiter_bytes(256 * 1024):
                    size += len(chunk)
                    if size > 512 * 1024 * 1024:
                        raise ValueError("上游视频超出平台大小限制")
                    output.write(chunk)
            output.seek(0)
            reply = await self.downloads.post(fields["result_push_url"], headers={
                "X-Hub-Result-Token":fields["result_push_token"]}, files={"file":("video.mp4",output,"video/mp4")})
            reply.raise_for_status()

    async def process(self, item):
        jid = item["id"]
        key = "upstream:" + jid
        remote = self.get(key)
        if item.get("cancel_requested"):
            cmd = await self.request(self.hub,"POST",f"/agent/jobs/{jid}/command")
            if cmd:
                result = self.get("cmd:" + str(cmd["id"]))
                if not result:
                    if remote == "sending":
                        result = {"code":409, "detail":"上游接单状态待核实"}
                    elif not remote:
                        result = {"code":200, "detail":"canceled_before_submit"}
                    else:
                        status = await self.request(self.local, "GET", TASKS + "/" + remote)
                        if status["status"] == "queued":
                            response = await self.local.delete(TASKS + "/" + remote)
                            result = {"code":200 if response.is_success else response.status_code,
                                      "detail":"cancelled" if response.is_success else "上游未确认取消"}
                        elif status["status"] == "cancelled":
                            result = {"code":200, "detail":"cancelled"}
                        else:
                            result = {"code":409, "detail":"上游任务已开始或结束"}
                    self.put("cmd:" + str(cmd["id"]), result)
                await self.request(self.hub,"POST",f"/agent/commands/{cmd['id']}/result",json=result)
                return
        if remote == "sending":
            await self.report(jid,status="needs_review",error_code="UPSTREAM_UNCONFIRMED",
                              error_message="上游接单回执未确认，请核对上游记录")
            return
        payload = await self.request(self.hub, "GET", f"/agent/jobs/{jid}")
        if not remote:
            body = payload["request"]
            self.put(key, "sending")
            try:
                response = await self.local.post(TASKS, json=body)
            except httpx.ConnectError:
                self.put(key, None)
                raise
            if 400 <= response.status_code < 500:
                if response.status_code == 429:
                    self.put(key, None)
                    return
                await self.report(jid,status="failed",error_code="UpstreamRejected",
                                  error_message=f"上游拒绝建单 (HTTP {response.status_code})")
                return
            response.raise_for_status()
            remote = response.json()["id"]
            if not re.fullmatch(r"[\w.-]{1,160}", remote):
                raise ValueError("上游任务编号无效")
            self.put(key, remote)
        task = await self.request(self.local,"GET",TASKS + "/" + remote)
        status = task["status"]
        if status == "succeeded":
            await self.archive(jid,task["content"]["video_url"],payload["fields"])
        elif status in ("expired","failed","cancelled"):
            error = task.get("error") or {}
            code = {"cancelled":"USER_CANCELED","expired":"TaskExpired"}.get(status, error.get("code","UpstreamFailed"))
            await self.report(jid,status="failed",error_code=code[:100],error_message="上游任务已结束")
        else:
            await self.report(jid,status="generating",accepted=True)


async def run(path):
    cfg = read_json(path)
    base = hub_url(cfg["hub_url"])
    upstream = hub_url(cfg["upstream_base_url"])
    if urlsplit(upstream).scheme != "https":
        raise ValueError("上游 Base URL 须使用 HTTPS")
    async with httpx.AsyncClient(base_url=base, trust_env=False, verify=service_tls()) as hub, \
            httpx.AsyncClient(base_url=upstream+"/", headers={"Authorization":"Bearer "+os.environ["ARK_UPSTREAM_KEY"]},
                              trust_env=False, timeout=90) as ark, \
            httpx.AsyncClient(trust_env=False, timeout=180, verify=service_tls()) as downloads:
        state = journal_path({**cfg, "journal_scope":base+"|"+upstream,"journal_hub":""}, path.parent)
        worker = ArkWorker(hub, ark, state, cfg, downloads)
        try:
            await worker.run()
        finally:
            worker.store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    config = parser.parse_args().config.resolve()
    logging.basicConfig(level=logging.WARNING)
    with single_instance(config.with_suffix(".lock")):
        asyncio.run(run(config))
