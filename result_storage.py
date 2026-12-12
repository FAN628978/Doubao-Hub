"""Persist completed media and serve it through the same signed Hub URL."""
import os
import subprocess

from fastapi.responses import StreamingResponse


def s3():
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        raise RuntimeError("S3 存储需要安装项目的 s3 扩展")
    return boto3.client("s3", endpoint_url=os.getenv("HUB_S3_ENDPOINT") or None,
                        config=Config(connect_timeout=5, read_timeout=60, retries={"max_attempts":3},
                                      s3={"addressing_style":"path"}))


def bucket():
    return os.environ["HUB_S3_BUCKET"]


def put(path, key):
    client = s3()
    client.upload_file(str(path), bucket(), key, ExtraArgs={"ContentType":"video/mp4"})
    if client.head_object(Bucket=bucket(), Key=key)["ContentLength"] != path.stat().st_size:
        raise OSError("对象存储文件大小不符")


def remove(key):
    s3().delete_object(Bucket=bucket(), Key=key)


def download(key, headers):
    obj = s3().get_object(Bucket=bucket(), Key=key)
    stream = obj["Body"]

    def chunks():
        try:
            yield from stream.iter_chunks(256 * 1024)
        finally:
            stream.close()

    return StreamingResponse(chunks(), media_type="video/mp4",
                             headers={**headers, "Content-Length":str(obj["ContentLength"])})


def thumbnail(path):
    """Extract a small first-frame JPEG, leaving video archival independent of previews."""
    try:
        result = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
            "-threads", "1", "-f", "mov", "-enable_drefs", "0", "-i", str(path), "-an", "-map", "0:v:0",
            "-frames:v", "1", "-vf", "scale=192:108:force_original_aspect_ratio=decrease",
            "-threads", "1", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 and result.stdout.startswith(b"\xff\xd8") else None
