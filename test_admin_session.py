from io import BytesIO
from zipfile import ZipFile

from manage import rotate_admin_token


def test_local_admin_and_rotation(fresh_api):
    http, admin, client, _ = fresh_api
    for headers in ({}, client, {"Authorization": "Bearer " + client["Authorization"].removeprefix("Bearer ")}):
        assert http.get("/admin/state", headers=headers).status_code == 401
    assert http.get("/admin/state", headers=admin).is_success
    replacement = rotate_admin_token()
    assert http.get("/admin/state", headers=admin).status_code == 401
    new_admin = {"Authorization": "Bearer " + replacement}
    assert http.put("/admin/auto-dispatch?enabled=false", headers=new_admin).is_success


def test_standalone_entry_and_download(fresh_api):
    http, *_ = fresh_api
    page = http.get("/", follow_redirects=False)
    assert page.is_success and "管理员密钥" in page.text
    for asset in ("hub.css", "hub.js", "standalone.js", "vue.global.prod.js"):
        assert http.get("/static/" + asset).is_success
    package = http.get("/download/windows-agent.zip")
    with ZipFile(BytesIO(package.content)) as archive:
        assert set(archive.namelist()) == {"agent.py", "start.ps1", "requirements.txt", "install.ps1", "README.md",
                                          "ark_worker.py", "ark-worker.example.json"}
