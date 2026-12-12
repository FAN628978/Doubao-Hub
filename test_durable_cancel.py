import json
import asyncio
import httpx
from test_hub import submit_task,connect_agent,Manager
from agent.agent import Agent
from db import db

def test_offline_cancel_prevents_submission_on_reconnect(fresh_api,tmp_path):
    http,admin,client,(key,_)=fresh_api
    async def run():
        manager=Manager()
        async with httpx.AsyncClient(base_url="http://hub",transport=httpx.ASGITransport(app=__import__("hub").app),headers=key) as h:
            async with httpx.AsyncClient(base_url="http://local",transport=httpx.MockTransport(manager)) as local:
                a=Agent(h,local,tmp_path/"cancel.sqlite3","Windows")
                await connect_agent(http,admin,a,key)
                assert submit_task(http,client).is_success
                assert http.post("/agent/claim",headers=key).json()["job_id"]=="job_1"
                assert http.post("/agent/begin/job_1",headers=key).is_success
                with db(True) as c:
                    c.execute("UPDATE nodes SET seen=0")
                r=http.post("/admin/jobs/job_1/cancel",headers=admin)
                assert r.status_code==503
                await a.tick()
                await asyncio.gather(*a.tasks.values())
                assert manager.created==0
                assert http.get("/api/v3/contents/generations/tasks/cgt-1",headers=client).json()["status"]=="cancelled"
    asyncio.run(run())
