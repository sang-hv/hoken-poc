"""Azure AI Content Understanding — analyzer prebuilt-layout (bảng, hình, OCR) qua REST.

GA (2025-11-01): POST .../analyzers/{id}:analyzeBinary ; bản preview cũ dùng :analyze với body nhị phân.
Kết quả là operation dài: poll Operation-Location đến khi Succeeded.

Chịu lỗi: 429 / 5xx / lỗi mạng được thử lại có backoff (tôn trọng Retry-After) cả lúc gửi lẫn lúc poll — không để
một lần nghẽn tạm thời làm hỏng job (job retry sẽ phải gửi lại cả trang). Lỗi 4xx khác (sai key, sai endpoint,
file hỏng) ném ngay, không thử lại vô ích. Một `httpx.Client` dùng chung cho mọi lời gọi (giữ kết nối TLS).
"""

from __future__ import annotations

import time

import httpx

from app.adapters.azure._auth import headers_for
from app.ports import LayoutResult

SCOPE = "https://cognitiveservices.azure.com/.default"
RETRY_STATUS = frozenset({408, 429, 500, 502, 503, 504})
MAX_RETRIES = 4
MAX_WAIT_S = 60.0
POLL_TIMEOUT_S = 600.0


class ContentUnderstanding:
    def __init__(self, cfg: dict, secrets: dict, client: httpx.Client | None = None, sleep=None):
        self.endpoint = cfg["endpoint"].rstrip("/")
        self.analyzer = cfg.get("analyzer_id") or "prebuilt-layout"
        self.api_version = cfg.get("api_version") or "2025-11-01"
        self.headers = headers_for(cfg, secrets, SCOPE, key_header="Ocp-Apim-Subscription-Key")
        self._client = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0))
        self._sleep = sleep or (lambda s: time.sleep(s))

    @classmethod
    def from_config(cls, cfg: dict, secrets: dict) -> ContentUnderstanding:
        return cls(cfg, secrets)

    def close(self) -> None:
        self._client.close()

    def _url(self, suffix: str = "") -> str:
        return f"{self.endpoint}/contentunderstanding/analyzers/{self.analyzer}{suffix}?api-version={self.api_version}"

    def _request(self, method: str, url: str, **kw) -> httpx.Response:
        """Gửi có thử lại. Trả response 2xx; 4xx/5xx không thử lại được → RuntimeError (không chép nội dung)."""
        extra = kw.pop("headers", {})
        delay = 2.0
        for attempt in range(MAX_RETRIES + 1):
            try:
                r = self._client.request(method, url, headers={**self.headers(), **extra}, **kw)
            except httpx.TransportError:
                if attempt == MAX_RETRIES:
                    raise
                self._sleep(delay)
                delay = min(delay * 2, MAX_WAIT_S)
                continue
            if r.status_code in RETRY_STATUS and attempt < MAX_RETRIES:
                self._sleep(_retry_after(r, delay))
                delay = min(delay * 2, MAX_WAIT_S)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"CU HTTP {r.status_code}: {_error_code(r)}")
            return r
        raise RuntimeError("unreachable")

    def analyze(self, data: bytes, content_type: str = "application/pdf") -> LayoutResult:
        op = ":analyze" if "preview" in self.api_version else ":analyzeBinary"
        r = self._request("POST", self._url(op), content=data, headers={"Content-Type": content_type})
        loc = r.headers.get("operation-location")
        result = r.json() if not loc else None
        deadline = time.monotonic() + POLL_TIMEOUT_S
        wait = 1.0
        while loc and time.monotonic() < deadline:
            self._sleep(wait)
            pr = self._request("GET", loc)
            body = pr.json()
            status = str(body.get("status", "")).lower()
            if status == "succeeded":
                result = body
                break
            if status in ("failed", "canceled", "cancelled"):
                err = body.get("error") or {}
                raise RuntimeError(f"CU {status}: {err.get('code', '') if isinstance(err, dict) else ''}")
            wait = min(_retry_after(pr, wait * 1.5), 5.0)  # trang đơn thường xong trong 3–6 giây
        if result is None:
            raise TimeoutError("CU không trả kết quả trong 10 phút")
        contents = (result.get("result") or {}).get("contents") or []
        md = "\n\n".join(c.get("markdown", "") for c in contents if c.get("markdown"))
        return LayoutResult(md, result)

    def health(self) -> None:
        self._request("GET", self._url())


def _retry_after(r: httpx.Response, default: float) -> float:
    try:
        return max(0.5, min(float(r.headers.get("retry-after", default)), MAX_WAIT_S))
    except ValueError:
        return default


def _error_code(r: httpx.Response) -> str:
    """Chỉ mã lỗi của Azure (vd InvalidRequest), không chép thân response (có thể lặp lại nội dung gửi lên)."""
    try:
        err = (r.json() or {}).get("error") or {}
        return str(err.get("code", "")) or r.reason_phrase
    except ValueError:
        return r.reason_phrase
