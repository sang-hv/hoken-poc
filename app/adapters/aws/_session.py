"""Phiên boto3: IAM role (mặc định, ECS task role), access key, hoặc Bedrock API key (Bearer, chỉ bedrock-runtime)."""

from __future__ import annotations


def session(region: str, cfg: dict | None = None, secrets: dict | None = None):
    import boto3

    cfg, secrets = cfg or {}, secrets or {}
    if cfg.get("auth") == "access_key" and secrets.get("access_key_id"):
        return boto3.Session(
            aws_access_key_id=secrets["access_key_id"],
            aws_secret_access_key=secrets.get("secret_access_key", ""),
            region_name=region,
        )
    return boto3.Session(region_name=region)


def bedrock_client(cfg: dict | None = None, secrets: dict | None = None):
    """Client bedrock-runtime. auth = api_key: dùng Bedrock API key (header `Authorization: Bearer`) gắn riêng cho
    client này — không ký SigV4, không đặt biến môi trường toàn tiến trình (mỗi việc dùng key riêng được)."""
    cfg, secrets = cfg or {}, secrets or {}
    region = cfg.get("region") or "ap-northeast-1"
    key = secrets.get("api_key", "") if cfg.get("auth") == "api_key" else ""
    if not key:
        return session(region, cfg, secrets).client("bedrock-runtime")
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config

    client = boto3.Session(region_name=region).client("bedrock-runtime", config=Config(signature_version=UNSIGNED))

    def _bearer(request, **_kw):
        request.headers["Authorization"] = f"Bearer {key}"

    client.meta.events.register("before-send.bedrock-runtime.*", _bearer)
    return client
