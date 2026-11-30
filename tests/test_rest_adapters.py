"""Kiểm tra request/response của adapter gọi REST (Azure OpenAI, CU, AI Search) bằng HTTP giả."""

from __future__ import annotations

import json

import httpx
import pytest

from app.ports import ChatMessage, IndexDoc


class FakeHttp:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[httpx.Request] = []

    def request(self, method, url, **kw):
        content = kw.get("content")
        if kw.get("json") is not None:
            content = json.dumps(kw["json"]).encode()
        req = httpx.Request(method, url, headers=kw.get("headers"), content=content)
        self.calls.append(req)
        resp = self.handler(req)
        resp.request = req
        return resp

    def install(self, monkeypatch):
        monkeypatch.setattr(httpx, "request", self.request)
        monkeypatch.setattr(httpx, "post", lambda url, **kw: self.request("POST", url, **kw))
        monkeypatch.setattr(httpx, "get", lambda url, **kw: self.request("GET", url, **kw))


def test_azure_openai_chat_and_embedding(monkeypatch):
    from app.adapters.azure.openai import AzureOpenAIEmbedder, AzureOpenAILLM

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        if req.url.path.endswith("/embeddings"):
            assert body["dimensions"] == 4
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]})
        assert req.headers["api-key"] == "k"
        assert "/deployments/gpt-mini/" in req.url.path
        assert body["response_format"] == {"type": "json_object"} and body["seed"] == 7
        assert body["messages"][1]["content"][1]["type"] == "image_url"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "{}"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1}},
        )

    FakeHttp(handler).install(monkeypatch)
    cfg = {
        "endpoint": "https://x.openai.azure.com",
        "deployment": "gpt",
        "mini_deployment": "gpt-mini",
        "auth": "key",
        "seed": 7,
    }
    llm = AzureOpenAILLM.from_config(cfg, {"api_key": "k"})
    res = llm.chat([ChatMessage("system", "s"), ChatMessage("user", "u", [b"png"])], json_mode=True, tier="mini")
    assert res.text == "{}" and res.usage["prompt_tokens"] == 3
    emb = AzureOpenAIEmbedder.from_config({**cfg, "deployment": "emb", "dims": 4}, {"api_key": "k"})
    assert emb.embed(["a"]) == [[0.1, 0.2, 0.3, 0.4]]


def _cu(handler, sleeps: list | None = None):
    from app.adapters.azure.cu import ContentUnderstanding

    return ContentUnderstanding(
        {"endpoint": "https://r.services.ai.azure.com", "auth": "key"},
        {"api_key": "k"},
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=(sleeps.append if sleeps is not None else lambda s: None),
    )


def test_content_understanding_polls_operation():
    state = {"polls": 0}

    def handler(req: httpx.Request):
        if req.method == "POST":
            assert req.url.path.endswith("/analyzers/prebuilt-layout:analyzeBinary")
            assert req.headers["Ocp-Apim-Subscription-Key"] == "k"
            assert req.headers["content-type"] == "application/pdf"
            return httpx.Response(202, headers={"operation-location": "https://cu/op/1"}, json={})
        state["polls"] += 1
        if state["polls"] < 2:
            return httpx.Response(200, json={"status": "Running"})
        return httpx.Response(200, json={"status": "Succeeded", "result": {"contents": [{"markdown": "# 表\n| a |"}]}})

    res = _cu(handler).analyze(b"%PDF", "application/pdf")
    assert res.markdown == "# 表\n| a |" and state["polls"] == 2


def test_content_understanding_retries_throttling_and_transient_errors():
    """429 (Retry-After) / 503 / lỗi mạng: thử lại, giữ nguyên header khi gửi lại; poll lỗi tạm thời cũng thử lại."""
    calls = {"post": 0, "get": 0}
    sleeps: list[float] = []

    def handler(req: httpx.Request):
        if req.method == "POST":
            calls["post"] += 1
            assert req.headers["content-type"] == "application/pdf"  # header không mất ở lần gửi lại
            if calls["post"] == 1:
                return httpx.Response(429, headers={"retry-after": "7"}, json={"error": {"code": "TooManyRequests"}})
            if calls["post"] == 2:
                raise httpx.ConnectError("reset")
            return httpx.Response(202, headers={"operation-location": "https://cu/op/2"}, json={})
        calls["get"] += 1
        if calls["get"] == 1:
            return httpx.Response(503, json={})
        return httpx.Response(200, json={"status": "Succeeded", "result": {"contents": [{"markdown": "ok"}]}})

    res = _cu(handler, sleeps).analyze(b"%PDF")
    assert res.markdown == "ok" and calls == {"post": 3, "get": 2}
    assert 7.0 in sleeps  # tôn trọng Retry-After


def test_content_understanding_client_errors_fail_fast_without_body():
    """4xx khác (sai key / file hỏng): không thử lại; thông báo chỉ có mã lỗi, không chép thân response."""
    calls = {"n": 0}

    def handler(req: httpx.Request):
        calls["n"] += 1
        return httpx.Response(400, json={"error": {"code": "InvalidContent", "message": "患者 secret text"}})

    with pytest.raises(RuntimeError) as ei:
        _cu(handler).analyze(b"%PDF")
    assert calls["n"] == 1 and "InvalidContent" in str(ei.value) and "患者" not in str(ei.value)


def test_content_understanding_failed_operation():
    def handler(req: httpx.Request):
        if req.method == "POST":
            return httpx.Response(202, headers={"operation-location": "https://cu/op/3"}, json={})
        return httpx.Response(200, json={"status": "Failed", "error": {"code": "InternalServerError"}})

    with pytest.raises(RuntimeError, match="InternalServerError"):
        _cu(handler).analyze(b"%PDF")


def test_azure_ai_search_index_and_hybrid_query(monkeypatch):
    from app.adapters.azure.ai_search import AzureAISearch

    seen: dict[str, dict] = {}

    def handler(req: httpx.Request):
        path = req.url.path
        if req.method == "GET" and path == "/indexes/hoken-chunks":
            return httpx.Response(404, json={})
        body = json.loads(req.content) if req.content else {}
        seen[f"{req.method} {path}"] = body
        if path.endswith("/docs/search"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "d-c1",
                            "doc_id": "d",
                            "doc_name": "赤本",
                            "item_code": "M015-2",
                            "title": "",
                            "page_from": 536,
                            "page_to": 536,
                            "content": "x",
                            "@search.score": 0.5,
                            "@search.rerankerScore": 2.9,
                        }
                    ]
                },
            )
        return httpx.Response(200, json={})

    FakeHttp(handler).install(monkeypatch)
    s = AzureAISearch.from_config({"endpoint": "https://s.search.windows.net", "auth": "key"}, {"api_key": "k"})
    s.ensure(4)
    idx = seen["PUT /indexes/hoken-chunks"]
    vec = next(f for f in idx["fields"] if f["name"] == "content_vector")
    assert vec["dimensions"] == 4 and idx["semantic"]["configurations"][0]["name"] == "default"
    s.upsert([IndexDoc("d-c1", "d", "赤本", "M015-2", "", 536, 536, "x", [0.0] * 4)])
    assert seen["POST /indexes/hoken-chunks/docs/index"]["value"][0]["@search.action"] == "mergeOrUpload"
    hits = s.search("CAD/CAM", [0.0] * 4, 5)
    q = seen["POST /indexes/hoken-chunks/docs/search"]
    assert q["queryType"] == "semantic" and q["filter"] == "enabled eq true" and q["vectorQueries"][0]["k"] == 50
    assert hits[0].item_code == "M015-2" and hits[0].score == 2.9


def test_bedrock_converse_payload(monkeypatch):
    pytest.importorskip("boto3")
    from app.adapters.aws.bedrock import BedrockLLM

    captured = {}

    class FakeClient:
        def converse(self, **kw):
            captured.update(kw)
            return {
                "output": {"message": {"content": [{"text": 'Sure: {"score": 0.8}'}]}},
                "usage": {"inputTokens": 5, "outputTokens": 2},
            }

    llm = BedrockLLM.__new__(BedrockLLM)
    llm.client, llm.models, llm.temperature = FakeClient(), {"main": "m", "mini": "mm", "vision": "mv"}, 0
    res = llm.chat([ChatMessage("system", "sys"), ChatMessage("user", "u", [b"png"])], json_mode=True, tier="vision")
    assert res.text == '{"score": 0.8}'
    assert captured["modelId"] == "mv" and captured["messages"][0]["content"][1]["image"]["format"] == "png"
    assert captured["system"][0]["text"] == "sys" and captured["inferenceConfig"]["temperature"] == 0.0


def test_reasoning_model_out_of_tokens_is_retried_once(monkeypatch):
    """Model có suy luận dùng hết max_tokens trước khi trả lời (finish_reason=length, content rỗng) → gọi lại 1 lần
    với giới hạn ×4; usage cộng cả hai lần. Trả lời bình thường thì không gọi lại."""
    from app.adapters import openai_common as oc

    sent = []

    def fake_post(url, headers, payload, **kw):
        sent.append(payload["max_tokens"])
        if len(sent) == 1:
            return {"choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 700}}  # fmt: skip
        return {"choices": [{"message": {"content": "{\"items\": []}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 900}}  # fmt: skip

    monkeypatch.setattr(oc, "post_json", fake_post)
    res = oc.post_chat("u", {}, {"max_tokens": 700}, "max_tokens")
    assert sent == [700, 2800] and res.text == '{"items": []}'
    assert res.usage["prompt_tokens"] == 200 and res.usage["completion_tokens"] == 1600 and res.usage["retried"] == 1

    sent.clear()
    monkeypatch.setattr(oc, "post_json", lambda *a, **k: (sent.append(1), {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "length"}], "usage": {}})[1])  # fmt: skip
    assert oc.post_chat("u", {}, {"max_tokens": 50}, "max_tokens").text == "ok" and sent == [
        1
    ]  # có chữ → không gọi lại


def test_bedrock_reasoning_out_of_tokens_is_retried_once():
    from app.adapters.aws.bedrock import BedrockLLM

    calls = []

    class Client:
        def converse(self, **kw):
            calls.append(kw["inferenceConfig"]["maxTokens"])
            if len(calls) == 1:
                return {"output": {"message": {"content": []}}, "stopReason": "max_tokens",
                        "usage": {"inputTokens": 10, "outputTokens": 700}}  # fmt: skip
            return {"output": {"message": {"content": [{"text": "ok"}]}}, "stopReason": "end_turn",
                    "usage": {"inputTokens": 10, "outputTokens": 800}}  # fmt: skip

    llm = BedrockLLM.__new__(BedrockLLM)
    llm.client, llm.models, llm.temperature = Client(), {"vision": "m"}, None
    res = llm.chat([ChatMessage("user", "hi")], tier="vision", max_tokens=700)
    assert calls == [700, 2800] and res.text == "ok" and res.usage == {"prompt_tokens": 20, "completion_tokens": 1500}


def test_reasoning_option_maps_to_provider_params(monkeypatch):
    from app.adapters import openai_common as oc
    from app.adapters.local.openai_compat import OpenAICompatLLM

    sent = []
    monkeypatch.setattr(oc, "post_json", lambda url, h, payload, **k: (sent.append(payload), {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}})[1])  # fmt: skip
    for value, key, expect in (("off", "thinking", {"type": "disabled"}), ("low", "reasoning_effort", "low"),
                               ("", None, None)):  # fmt: skip
        llm = OpenAICompatLLM.from_config({"base_url": "https://x/v1", "model": "m", "reasoning": value}, {})
        llm.chat([ChatMessage("user", "hi")])
        if key:
            assert sent[-1][key] == expect
        else:
            assert "thinking" not in sent[-1] and "reasoning_effort" not in sent[-1]
