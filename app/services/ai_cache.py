"""Cache kết quả dịch vụ AI tốn tiền (LLM/VLM, Content Understanding) trong blob, theo từng tài liệu.

- Khoá = sha256 của mọi thứ quyết định kết quả (mục đích, định danh model, tham số, nội dung + ảnh). Cùng đầu vào →
  không gọi lại (chạy lại trang, 「弱点をAIで修正」 lần hai, retry job sau lỗi ở bước sau...).
- Nằm dưới `docs/{doc}/cache/` → bị xoá cùng tài liệu (`delete_document` xoá cả prefix), không phình vô hạn.
- Không lưu secret: định danh model chỉ lấy các thuộc tính công khai (endpoint, deployment, model id...).
- Lỗi đọc / ghi cache không bao giờ làm hỏng lời gọi chính (chỉ log mã lỗi).
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from app.ports import ChatMessage, ChatResult

log = logging.getLogger("hoken.ai_cache")

PUBLIC_ATTRS = ("endpoint", "base_url", "region", "deployments", "deployment", "model", "models", "model_id",
                "model_ids", "api_version", "analyzer", "temperature", "seed")  # fmt: skip


def identity(adapter: Any) -> str:
    """Định danh adapter cho khoá cache: tên lớp + thuộc tính công khai (không bao giờ có key / header)."""
    attrs = {k: getattr(adapter, k) for k in PUBLIC_ATTRS if hasattr(adapter, k)}
    return f"{type(adapter).__name__}:{json.dumps(attrs, sort_keys=True, default=str)}"


def _digest(parts: list[bytes]) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(len(p).to_bytes(8, "big"))  # tách ranh giới: ("ab","c") ≠ ("a","bc")
        h.update(p)
    return h.hexdigest()


def k_cache(doc_id: str, kind: str, digest: str) -> str:
    return f"docs/{doc_id}/cache/{kind}/{digest[:2]}/{digest}.json"


def _get(c, key: str) -> dict | None:
    try:
        if c.blob.exists(key):
            return json.loads(c.blob.get(key))
    except Exception as e:  # noqa: BLE001 — cache hỏng = coi như không có
        log.warning("ai_cache.read_failed key=%s error=%s", key.rsplit("/", 1)[-1][:12], type(e).__name__)
    return None


def _put(c, key: str, data: dict) -> None:
    try:
        c.blob.put(key, json.dumps(data, ensure_ascii=False).encode(), "application/json")
    except Exception as e:  # noqa: BLE001
        log.warning("ai_cache.write_failed key=%s error=%s", key.rsplit("/", 1)[-1][:12], type(e).__name__)


def chat(
    c,
    doc_id: str,
    llm: Any,
    messages: list[ChatMessage],
    *,
    purpose: str,
    tier: str = "main",
    json_mode: bool = False,
    max_tokens: int = 4096,
) -> tuple[ChatResult, bool]:
    """llm.chat có cache. Trả (kết quả, lấy từ cache?). `purpose` + phiên bản prompt nằm trong khoá: đổi prompt →
    khoá mới, không dùng nhầm kết quả cũ."""
    parts = [purpose.encode(), identity(llm).encode(), f"{tier}|{json_mode}|{max_tokens}".encode()]
    for m in messages:
        parts += [m.role.encode(), m.text.encode()] + [hashlib.sha256(img).digest() for img in m.images]
    key = k_cache(doc_id, "llm", _digest(parts))
    hit = _get(c, key)
    if hit and isinstance(hit.get("text"), str):
        return ChatResult(hit["text"], {"prompt_tokens": 0, "completion_tokens": 0, "cached": 1}), True
    res = llm.chat(messages, tier=tier, json_mode=json_mode, max_tokens=max_tokens)
    _put(c, key, {"text": res.text, "usage": res.usage})
    return res, False


def layout_key(doc_id: str, page: int, layout: Any) -> str:
    """Khoá cache kết quả Content Understanding của một trang (nguồn PDF của tài liệu không đổi sau upload)."""
    return k_cache(doc_id, "cu", _digest([str(page).encode(), identity(layout).encode()]))


def get_layout(c, key: str) -> dict | None:
    hit = _get(c, key)
    return hit if hit and isinstance(hit.get("markdown"), str) and "raw" in hit else None


def put_layout(c, key: str, markdown: str, raw: dict) -> None:
    _put(c, key, {"markdown": markdown, "raw": raw})
