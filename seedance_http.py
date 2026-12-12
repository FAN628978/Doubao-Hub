"""HTTP transport for caller-supplied image and notification URLs."""
import http.client
import ipaddress
import os
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

from fastapi import HTTPException

from media import MAX_IMAGE


def parse_url(url):
    try:
        parts = urlsplit(url)
        if (len(url) <= 8192 and parts.scheme in ("https", "http") and parts.hostname
                and parts.port != 0 and parts.username is None and not parts.fragment
                and "\\" not in url and not any(ch.isspace() or ord(ch) < 32 for ch in url)):
            return parts
    except ValueError:
        pass
    raise HTTPException(400, "请输入有效的 HTTP(S) 地址")


def request_url(url, body=None, redirects=3, *, headers=None, limit=MAX_IMAGE):
    parts = parse_url(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    origin = f"{parts.scheme}://{parts.netloc}".lower()
    allowed = {s.strip().lower() for s in os.getenv("HUB_SEEDANCE_ALLOWED_ORIGINS", "").split(",")}
    addresses = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    for _, _, _, _, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if origin not in allowed and (not ip.is_global or ip.is_multicast):
            raise HTTPException(400, "内网素材或回调地址须在 HUB_SEEDANCE_ALLOWED_ORIGINS 中配置")
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname, port, timeout=5 if body is not None else 15)
    # Pin the validated address while preserving the original TLS and Host names.
    conn._create_connection = lambda address, timeout, source: socket.create_connection(addresses[0][4][:2], timeout)
    try:
        path = urlunsplit(("", "", parts.path or "/", parts.query, ""))
        headers = {"Content-Type": "application/json", **(headers or {})} if body is not None else {}
        conn.request("POST" if body is not None else "GET", path, body=body, headers=headers)
        response = conn.getresponse()
        if body is None and response.status in (301, 302, 303, 307, 308) and redirects and response.getheader("Location"):
            return request_url(urljoin(url, response.getheader("Location")), redirects=redirects-1, limit=limit)
        if not 200 <= response.status < 300:
            code = 503 if response.status == 429 or response.status >= 500 else 400
            raise HTTPException(code, f"远端返回 HTTP {response.status}")
        if body is None:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise HTTPException(413, "远端素材超出大小限制")
            return data
    finally:
        conn.close()
