"""Manage credentials for this Hub installation."""
import argparse
import getpass
import json
from urllib.request import Request, urlopen

from db import db, init, issue


def rotate_admin_token():
    init()
    with db(True) as c:
        c.execute("DELETE FROM keys WHERE role='admin' AND name='standalone'")
        return issue(c, "admin", "standalone")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("admin-token", help="Generate or replace the local administrator token")
    commands.add_parser("migrate", help="Apply idempotent database migrations")
    command = commands.add_parser("client", help="Issue an API caller key")
    command.add_argument("name")
    command.add_argument("--import-key", action="store_true")
    command.add_argument("--url", default="http://127.0.0.1:8771")
    args = parser.parse_args()
    if args.command == "migrate":
        init()
        print("数据库迁移已完成")
        return
    if args.command == "admin-token":
        print(rotate_admin_token())
        return

    payload = {"role": args.command, "name": args.name}
    if args.import_key:
        payload["existing"] = getpass.getpass("Existing API key: ")
    token = getpass.getpass("Hub administrator token: ").strip()
    req = Request(args.url.rstrip("/") + "/admin/keys", data=json.dumps(payload).encode(),
                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    with urlopen(req, timeout=5) as resp:
        print(json.load(resp)["key"])


if __name__ == "__main__":
    main()
