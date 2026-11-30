from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.services.jobs import run_worker
from tests.conftest import manual_review

H = {"X-Requested-With": "hoken"}


@pytest.fixture
def client(container):
    from app.api.server import create_app

    with TestClient(create_app()) as cl:
        yield cl


def _setup_admin(client):
    r = client.post("/api/setup", json={"email": "admin@example.com", "password": "password-123"}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def test_setup_login_roles_and_csrf(client, container):
    assert client.get("/api/setup/status").json()["needs_setup"] is True
    _setup_admin(client)
    assert (
        client.post("/api/setup", json={"email": "b@example.com", "password": "password-123"}, headers=H).status_code
        == 409
    )
    # Thiếu header chống CSRF → 403
    assert client.post("/api/auth/logout").status_code == 403
    r = client.post(
        "/api/users", json={"email": "v@example.com", "role": "viewer", "password": "password-123"}, headers=H
    )
    assert r.status_code == 200
    client.post("/api/auth/logout", headers=H)
    assert client.get("/api/auth/me").status_code == 401
    assert (
        client.post("/api/auth/login", json={"email": "v@example.com", "password": "wrong-pass"}, headers=H).status_code
        == 401
    )
    assert (
        client.post(
            "/api/auth/login", json={"email": "v@example.com", "password": "password-123"}, headers=H
        ).status_code
        == 200
    )
    assert client.get("/api/documents").status_code == 200
    assert client.get("/api/settings/providers").status_code == 403  # viewer không vào cài đặt


def test_providers_from_env_secrets_never_returned(client, container):
    """Lớp 2 đọc từ biến môi trường; API chỉ xem, secret chỉ có cờ "đã đặt"."""
    from app.services.config_service import ConfigService

    _setup_admin(client)
    container.config = ConfigService(
        container.repo,
        "dev",
        {
            "LLM_TYPE": "azure",
            "LLM_ENDPOINT": "https://x.openai.azure.com",
            "LLM_DEPLOYMENT": "gpt",
            "LLM_AUTH": "key",
            "LLM_API_KEY": "SUPER-SECRET",
            "CU_TYPE": "azure",  # thiếu CU_ENDPOINT
            "SEARCH_TYPE": "nope",
        },
    )
    r = client.get("/api/settings/providers")
    assert r.status_code == 200 and "SUPER-SECRET" not in r.text
    comps = r.json()["components"]
    llm = comps["llm"]
    assert llm["ok"] and llm["type"] == "azure"
    rows = {f["name"]: f for f in llm["fields"]}
    assert rows["api_key"] == {"name": "api_key", "env": "LLM_API_KEY", "kind": "secret", "set": True}
    assert rows["deployment"]["value"] == "gpt" and rows["api_version"]["default"] is True
    assert comps["cu"]["ok"] is False and comps["cu"]["error"] == {"code": "required", "env": "CU_ENDPOINT"}
    assert comps["search"]["error"] == {"code": "type_unsupported", "env": "SEARCH_TYPE"}
    assert comps["search"]["ok"] is False and comps["embedding"]["type"] is None
    assert container.config.is_configured("llm") and not container.config.is_configured("cu")
    # Không còn API sửa lớp 2 / SSO
    assert client.put("/api/settings/providers/llm", json={}, headers=H).status_code in (404, 405)
    r = client.post("/api/settings/providers/cu/test", headers=H)
    assert r.json() == {"ok": False, "config_error": {"code": "required", "env": "CU_ENDPOINT"}}


def test_managed_identity_needs_no_key():
    from app.services.config_service import ConfigService

    env = {"CU_TYPE": "azure", "CU_ENDPOINT": "https://x.services.ai.azure.com"}
    assert ConfigService(None, "prod", env).is_configured("cu")  # auth mặc định managed_identity
    assert not ConfigService(None, "prod", {**env, "CU_AUTH": "key"}).is_configured("cu")


def test_short_env_infers_type_and_auth():
    """CU chỉ cần CU_ENDPOINT + CU_API_KEY; mọi dịch vụ Azure: có <X>_API_KEY thì <X>_AUTH = key."""
    from app.services.config_service import ConfigService

    cfg = ConfigService(None, "prod", {"CU_ENDPOINT": "https://x.services.ai.azure.com/", "CU_API_KEY": "k"})
    spec, config, secrets = cfg._resolve("cu")
    assert spec.type == "azure" and config["auth"] == "key" and secrets == {"api_key": "k"}
    assert config["analyzer_id"] == "prebuilt-layout" and config["api_version"] == "2025-11-01"
    assert cfg.providers_public()["components"]["cu"]["type"] == "azure"
    # không có key → managed identity như cũ; đặt AUTH rõ ràng thì luôn theo đó
    assert ConfigService(None, "prod", {"CU_ENDPOINT": "https://x"})._resolve("cu")[1]["auth"] == "managed_identity"
    explicit = {"CU_ENDPOINT": "https://x", "CU_API_KEY": "k", "CU_AUTH": "managed_identity"}
    assert ConfigService(None, "prod", explicit)._resolve("cu")[1]["auth"] == "managed_identity"
    # LLM có nhiều adapter → vẫn cần LLM_TYPE; auth suy từ key
    llm = {"LLM_ENDPOINT": "https://x.openai.azure.com", "LLM_DEPLOYMENT": "gpt-4o", "LLM_API_KEY": "k"}
    assert not ConfigService(None, "dev", llm).is_configured("llm")
    assert ConfigService(None, "dev", {**llm, "LLM_TYPE": "azure"})._resolve("llm")[1]["auth"] == "key"
    # AWS: có access key → access_key
    aws = {"LLM_TYPE": "aws", "LLM_ACCESS_KEY_ID": "a", "LLM_SECRET_ACCESS_KEY": "b"}
    assert ConfigService(None, "dev", aws)._resolve("llm")[1]["auth"] == "access_key"


def test_llm_per_purpose_config():
    """LLM_CHUNK_* / LLM_CHAT_* / LLM_OCR_*: không đặt → dùng chung LLM_*; đặt một phần → kế thừa kết nối, không
    kế thừa model; đổi hẳn nhà cung cấp → không kế thừa gì."""
    from app.services.config_service import ConfigService

    base = {"LLM_TYPE": "azure", "LLM_ENDPOINT": "https://x.openai.azure.com", "LLM_DEPLOYMENT": "gpt-4.1-mini",
            "LLM_VISION_DEPLOYMENT": "gpt-4o-vision", "LLM_API_KEY": "k"}  # fmt: skip
    cfg = ConfigService(None, "dev", base)
    for p in ("llm_chunk", "llm_chat", "llm_ocr"):
        assert cfg.is_configured(p) and not cfg.has_own(p)
        assert cfg.adapter(p) is cfg.adapter("llm")  # dùng chung một adapter
    env = {**base, "LLM_OCR_DEPLOYMENT": "gpt-4o", "LLM_CHAT_TYPE": "aws"}
    cfg = ConfigService(None, "dev", env)
    spec, config, secrets = cfg._resolve("llm_ocr")
    assert spec.type == "azure" and config["endpoint"] == "https://x.openai.azure.com" and secrets == {"api_key": "k"}
    assert config["auth"] == "key" and config["deployment"] == "gpt-4o" and "vision_deployment" not in config
    ocr = cfg.adapter("llm_ocr")
    assert ocr is not cfg.adapter("llm") and ocr.deployments["vision"] == "gpt-4o"
    spec, config, secrets = cfg._resolve("llm_chat")  # Bedrock: không kế thừa endpoint / key của Azure
    assert spec.type == "aws" and "endpoint" not in config and not secrets and config["auth"] == "iam_role"
    # thiếu model của mục đích → báo đúng tên biến
    bad = ConfigService(None, "dev", {**base, "LLM_OCR_API_KEY": "k2"})
    assert not bad.is_configured("llm_ocr") and bad.is_configured("llm_chunk")
    pub = bad.providers_public()["components"]
    assert pub["llm_ocr"]["error"] == {"code": "required", "env": "LLM_OCR_MODEL"}  # báo tên chung
    assert pub["llm_chunk"]["inherits"] == "llm" and pub["llm_chunk"]["ok"]
    # không có LLM_* chung và việc này để trống → báo đúng biến của việc này
    empty = ConfigService(None, "dev", {"LLM_CHAT_TYPE": "local", "LLM_CHAT_MODEL": "m"}).providers_public()[
        "components"
    ]
    assert empty["llm_ocr"]["error"] == {"code": "type_missing", "env": "LLM_OCR_TYPE"} and empty["llm_chat"]["ok"]


def test_four_generic_llm_fields_for_every_provider():
    """Mỗi việc chỉ cần TYPE / ENDPOINT / MODEL / API_KEY, dù là Azure, Bedrock hay API kiểu OpenAI."""
    from app.services.config_service import ConfigService

    env = {
        "LLM_CHUNK_TYPE": "local", "LLM_CHUNK_ENDPOINT": "https://api.openai.com/v1",
        "LLM_CHUNK_MODEL": "gpt-4.1-mini", "LLM_CHUNK_API_KEY": "sk",
        "LLM_CHAT_TYPE": "aws", "LLM_CHAT_ENDPOINT": "", "LLM_CHAT_MODEL": "jp.anthropic.claude-sonnet-4-5",
        "LLM_CHAT_API_KEY": "bedrock-key",
        "LLM_OCR_TYPE": "azure", "LLM_OCR_ENDPOINT": "https://r.openai.azure.com", "LLM_OCR_MODEL": "gpt4o-ocr",
        "LLM_OCR_API_KEY": "az",
    }  # fmt: skip
    cfg = ConfigService(None, "dev", env)
    _, c, s = cfg._resolve("llm_chunk")
    assert c["base_url"] == "https://api.openai.com/v1" and c["model"] == "gpt-4.1-mini" and s == {"api_key": "sk"}
    _, c, s = cfg._resolve("llm_chat")
    assert c["model_id"] == "jp.anthropic.claude-sonnet-4-5" and c["region"] == "ap-northeast-1"
    assert c["auth"] == "api_key" and s == {"api_key": "bedrock-key"}
    _, c, s = cfg._resolve("llm_ocr")
    assert c["deployment"] == "gpt4o-ocr" and c["auth"] == "key" and s == {"api_key": "az"}
    # Bedrock: ENDPOINT là region hoặc URL có region; không có key → IAM role
    for ep in ("us-east-1", "https://bedrock-runtime.us-east-1.amazonaws.com"):
        aws = {"LLM_CHAT_TYPE": "aws", "LLM_CHAT_ENDPOINT": ep, "LLM_CHAT_MODEL": "m"}
        _, c, s = ConfigService(None, "dev", aws)._resolve("llm_chat")
        assert c["region"] == "us-east-1" and c["auth"] == "iam_role" and not s
    # tên riêng cũ vẫn nhận và được ưu tiên
    old = {**env, "LLM_OCR_DEPLOYMENT": "explicit"}
    assert ConfigService(None, "dev", old)._resolve("llm_ocr")[1]["deployment"] == "explicit"


def test_bedrock_api_key_sends_bearer_without_sigv4():
    from botocore.awsrequest import AWSResponse

    from app.adapters.aws._session import bedrock_client

    seen = {}
    client = bedrock_client({"auth": "api_key", "region": "ap-northeast-1"}, {"api_key": "bk-123"})

    def capture(request, **_):
        seen.update(request.headers)

        class Raw:
            def stream(self, **_):
                body = {
                    "output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}},
                    "usage": {},
                    "stopReason": "end_turn",
                    "metrics": {"latencyMs": 1},
                }
                yield json.dumps(body).encode()

        return AWSResponse(request.url, 200, {"Content-Type": "application/json"}, Raw())

    client.meta.events.register_last("before-send.bedrock-runtime.*", capture)
    res = client.converse(modelId="m", messages=[{"role": "user", "content": [{"text": "hi"}]}])
    assert res["output"]["message"]["content"][0]["text"] == "ok"
    assert seen["Authorization"] == "Bearer bk-123"  # không có chữ ký SigV4 (AWS4-HMAC-SHA256)


def test_prod_rejects_local():
    from app.services.config_service import ConfigService

    env = {"LLM_TYPE": "local", "LLM_MODEL": "m"}
    assert ConfigService(None, "dev", env).is_configured("llm")
    assert not ConfigService(None, "prod", env).is_configured("llm")


def test_sso_from_env(client, container):
    from app.services.config_service import ConfigService

    _setup_admin(client)
    env = {"AUTH_ENTRA_TENANT_ID": "t1", "AUTH_ENTRA_CLIENT_ID": "c1", "AUTH_ENTRA_DEFAULT_ROLE": "admin"}
    container.config = ConfigService(container.repo, "dev", env)
    assert client.get("/api/auth/providers").json()["providers"] == []  # thiếu client_secret → chưa bật
    container.config = ConfigService(container.repo, "dev", {**env, "AUTH_ENTRA_CLIENT_SECRET": "S3CRET"})
    assert client.get("/api/auth/providers").json()["providers"] == ["entra"]
    assert "S3CRET" not in client.get("/api/auth/providers").text
    entra = container.config.auth()["entra"]
    assert entra["secrets_set"] == ["client_secret"] and entra["default_role"] == "viewer"  # admin không được phép
    assert container.config.auth_secret("entra") == "S3CRET"


def test_pipeline_settings_only_editable_keys(client, container):
    """Admin chỉ chỉnh vài mục trong EDITABLE; prompt/luật cố định trong code, khoá lạ bị bỏ qua."""
    from app.domain.options import DEFAULT_CHUNK_PROMPT, EDITABLE

    _setup_admin(client)
    got = client.get("/api/settings/pipeline").json()
    assert {s: set(v) for s, v in got["options"].items()} == {s: set(k) for s, k in EDITABLE.items()}

    r = client.put(
        "/api/settings/pipeline",
        json={
            "options": {"review": {"mode": "manual"}, "chunk": {"prompt": "hack"}, "quality": {"weak_confidence": 0.6}}
        },
        headers=H,
    )
    assert r.status_code == 200, r.text
    _, opts = container.config.pipeline()
    assert opts.review.mode == "warn" and opts.quality.weak_confidence == 0.6  # mode không chỉnh được
    assert opts.review.chunk_warn_below == 0.7  # không gửi → giữ nguyên
    assert opts.chunk.prompt == DEFAULT_CHUNK_PROMPT  # khoá không chỉnh được → theo code

    r = client.put("/api/settings/pipeline", json={"options": {"quality": {"auto_vlm_below": 1.5}}}, headers=H)
    assert r.status_code == 422


def test_upload_review_flow_via_api(client, container, sample_pdf):
    import app.steps.handlers  # noqa: F401

    _setup_admin(client)
    manual_review(container)  # luồng duyệt tay (review.auto_review = false)
    r = client.post(
        "/api/documents",
        files={"file": ("s.pdf", sample_pdf, "application/pdf")},
        data={"name": "Sample", "kind": "akahon", "book_page_start": "536"},
        headers=H,
    )
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    run_worker(container, ["docling", "light", "ai"], drain=True, idle_exit_s=0, poll_s=0)
    pages = client.get(f"/api/documents/{doc_id}/pages").json()
    assert len(pages) == 3 and all(p["status"] == "review" for p in pages)
    detail = client.get(f"/api/documents/{doc_id}/pages/1").json()
    assert "M015-2" in detail["markdown"] and "docling" in detail["sources"]
    assert client.get(f"/api/documents/{doc_id}/pages/1/image").headers["content-type"] == "image/png"
    # Chưa duyệt hết trang → không chunk được
    r = client.post(f"/api/documents/{doc_id}/actions/start_chunking", headers=H)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "pages_not_approved"
    for p in pages:
        assert client.post(f"/api/documents/{doc_id}/pages/{p['page']}/submit", json={}, headers=H).status_code == 200
    assert client.get(f"/api/documents/{doc_id}").json()["status"] == "ready_for_chunking"
    assert client.post(f"/api/documents/{doc_id}/actions/start_chunking", headers=H).status_code == 200
    run_worker(container, ["ai"], drain=True, idle_exit_s=0, poll_s=0)
    chunks = client.get(f"/api/documents/{doc_id}/chunks").json()
    assert chunks
    # Gộp 2 chunk đầu rồi tách lại
    merged = client.post(
        f"/api/documents/{doc_id}/chunks/merge", json={"ids": [chunks[0]["id"], chunks[1]["id"]]}, headers=H
    ).json()
    parts = client.post(f"/api/documents/{doc_id}/chunks/{merged['id']}/split", json={"offset": 10}, headers=H).json()
    assert len(parts) == 2
    jobs = client.get(f"/api/jobs?doc_id={doc_id}").json()
    assert {j["step"] for j in jobs} >= {"docling", "route", "stitch", "chunk"}
    events = client.get(f"/api/documents/{doc_id}/events").json()
    assert any(e["code"] == "stitch.done" for e in events)
    dash = client.get("/api/dashboard").json()
    assert dash["documents"] == 1


def test_rename_and_paged_lists(client, container, sample_pdf):
    import app.steps.handlers  # noqa: F401

    _setup_admin(client)
    doc_id = client.post(
        "/api/documents",
        files={"file": ("s.pdf", sample_pdf, "application/pdf")},
        data={"name": "Sample", "kind": "akahon"},
        headers=H,
    ).json()["id"]
    run_worker(container, ["docling", "light", "ai"], drain=True, idle_exit_s=0, poll_s=0)

    # Đổi tên: tên rỗng giữ nguyên, tên mới ghi audit (chỉ id, không chép tên)
    assert client.patch(f"/api/documents/{doc_id}", json={"name": "  "}, headers=H).json()["name"] == "Sample"
    assert client.patch(f"/api/documents/{doc_id}", json={"name": " Renamed "}, headers=H).json()["name"] == "Renamed"
    audit = client.get("/api/audit?q=doc.rename&paged=true").json()
    assert audit["total"] == 1 and audit["items"][0]["target"] == doc_id
    assert "Renamed" not in str(audit["items"][0]["detail"])

    # Jobs: mặc định vẫn trả mảng; paged trả {items, total}; q lọc theo tên tài liệu
    assert isinstance(client.get("/api/jobs").json(), list)
    page = client.get("/api/jobs?paged=true&limit=2&offset=1").json()
    total = page["total"]
    assert total >= 4 and len(page["items"]) == 2
    assert client.get("/api/jobs?paged=true&q=renam").json()["total"] == total
    assert client.get("/api/jobs?paged=true&q=nope").json() == {"items": [], "total": 0}


def test_page_low_confidence_and_raw_json(client, container, sample_pdf):
    import json

    import app.steps.handlers  # noqa: F401
    from app.steps.common import k_page

    _setup_admin(client)
    doc_id = client.post(
        "/api/documents",
        files={"file": ("s.pdf", sample_pdf, "application/pdf")},
        data={"name": "Sample", "kind": "akahon"},
        headers=H,
    ).json()["id"]
    run_worker(container, ["docling", "light", "ai"], drain=True, idle_exit_s=0, poll_s=0)
    cu = {
        "result": {
            "contents": [
                {
                    "markdown": "x",
                    "pages": [
                        {
                            "width": 8.0,
                            "height": 10.0,
                            "words": [{"content": "点", "confidence": 0.5, "source": "D(1,0,0,4,0,4,5,0,5)"}],
                        }
                    ],
                }
            ]
        }
    }
    container.blob.put(k_page(doc_id, 1, "cu.json"), json.dumps(cu).encode(), "application/json")

    page = client.get(f"/api/documents/{doc_id}/pages/1").json()
    low = page["low_confidence"]
    assert low["threshold"] == 0.8
    assert low["boxes"] == [
        {"source": "cu", "label": "word", "text": "点", "confidence": 0.5, "bbox": [0.0, 0.0, 0.5, 0.5], "span": None}
    ]
    assert client.get(f"/api/documents/{doc_id}/pages/1/raw/cu").json() == cu
    assert "elements" in client.get(f"/api/documents/{doc_id}/pages/1/raw/docling").json()
    assert client.get(f"/api/documents/{doc_id}/pages/1/raw/secrets").status_code == 404
    assert client.get(f"/api/documents/{doc_id}/pages/2/raw/cu").status_code == 404


def test_document_upload_runs_automatically_by_default(client, container, sample_pdf):
    """review.mode auto: upload ở màn 文書 tự chạy hết tới chunk, tự duyệt bởi "auto"."""
    from conftest import set_review_mode

    set_review_mode(container, "auto")
    import app.steps.handlers  # noqa: F401

    _setup_admin(client)
    r = client.post("/api/documents", files={"file": ("s.pdf", sample_pdf, "application/pdf")}, headers=H)
    doc_id = r.json()["id"]
    assert r.json()["auto_review"] is True
    run_worker(container, ["docling", "light", "ai"], drain=True, idle_exit_s=0, poll_s=0)
    pages = client.get(f"/api/documents/{doc_id}/pages").json()
    assert all(p["status"] == "approved" and p["reviewed_by"] == "auto" for p in pages)
    chunks = client.get(f"/api/documents/{doc_id}/chunks").json()
    assert chunks and all(ch["status"] != "draft" for ch in chunks)
