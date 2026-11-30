"""Lớp 2 (dịch vụ AI & search, xác thực SSO) và lớp 4 (tuỳ chọn pipeline).

- Lớp 2 đọc từ **biến môi trường**, giống hệt lớp 1: dev đặt trong `.env`, prod do IaC đặt (secret lấy từ
  Key Vault / Secrets Manager qua tham chiếu secret của Container Apps / ECS). Admin UI chỉ xem + thử kết nối.
  Tên biến: `<COMPONENT>_TYPE` chọn adapter, mỗi trường là `<COMPONENT>_<FIELD>` (vd `LLM_TYPE=azure`,
  `LLM_ENDPOINT`, `LLM_DEPLOYMENT`, `LLM_API_KEY`). SSO: `AUTH_<GOOGLE|ENTRA>_<FIELD>`.
- Lớp 4 lưu DB (collection `settings`), có phiên bản + lịch sử; Admin sửa trên UI.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections.abc import Mapping
from typing import Any

from app.adapters.registry import COMPONENTS, AdapterSpec, find_spec, specs_for
from app.core.util import now_iso
from app.domain.options import PipelineOptions, editable_dump, options_from
from app.services.repo import Repo

log = logging.getLogger(__name__)


class NotConfigured(RuntimeError):
    """Thiếu / sai cấu hình. `code`: type_missing | type_unsupported | required | not_number | invalid;
    `env`: tên biến môi trường liên quan (chỉ tên, không có giá trị)."""

    def __init__(self, component: str, code: str = "type_missing", env: str = ""):
        super().__init__(f"{component} chưa được cấu hình ({code} {env})".strip())
        self.component = component
        self.code = code
        self.env = env

    @property
    def reason(self) -> str:
        return f"{self.code}:{self.env}"

    def public(self) -> dict:
        return {"code": self.code, "env": self.env}


ENV_PREFIX = {"llm": "LLM", "embedding": "EMBEDDING", "cu": "CU", "search": "SEARCH"}

# LLM theo mục đích: mỗi việc dùng model / nhà cung cấp riêng được (vd chunk = model rẻ, chatbot = model mạnh,
# đọc lại OCR = model đọc ảnh). Không đặt biến LLM_<MỤC ĐÍCH>_* nào → dùng chung cấu hình LLM_*.
# Đặt một phần → kế thừa phần kết nối (endpoint, key, region…) từ LLM_* nếu cùng loại; model không kế thừa.
LLM_PURPOSES = {"llm_chunk": "LLM_CHUNK", "llm_chat": "LLM_CHAT", "llm_ocr": "LLM_OCR"}
ENV_PREFIX.update(LLM_PURPOSES)
# Tên chung cho mọi nhà cung cấp: <X>_MODEL, <X>_ENDPOINT (tên riêng của adapter vẫn nhận, và được ưu tiên).
#   azure: MODEL = tên deployment · aws: MODEL = model id, ENDPOINT = region (hoặc URL bedrock-runtime chứa region)
#   local: ENDPOINT = base URL
FIELD_ALIASES = {"deployment": "model", "model_id": "model", "base_url": "endpoint", "region": "endpoint"}
_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d")
INHERITED_FIELDS = frozenset(
    {"endpoint", "base_url", "region", "api_version", "auth", "api_key", "access_key_id", "secret_access_key"}
)


def env_name(component: str, field: str) -> str:
    return f"{ENV_PREFIX[component]}_{field.upper()}"


AUTH_PROVIDERS = {
    "google": ["client_id", "client_secret", "allowed_domains", "default_role"],
    "entra": ["tenant_id", "client_id", "client_secret", "allowed_domains", "default_role"],
}
AUTH_SECRETS = {"client_secret"}


def auth_env_name(provider: str, field: str) -> str:
    return f"AUTH_{provider.upper()}_{field.upper()}"


def _as_bool(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


class ConfigService:
    def __init__(self, repo: Repo, app_env: str, env: Mapping[str, str] | None = None):
        self.repo = repo
        self.app_env = app_env
        self.env = dict(os.environ if env is None else env)
        self._cache: dict[str, Any] = {}
        self._lock = threading.Lock()
        self.overrides: dict[str, Any] = {}  # chỉ dùng cho test: component → adapter

    def _get(self, name: str) -> str:
        return (self.env.get(name) or "").strip()

    # ================================================================ lớp 2: provider (từ env)
    def has_own(self, component: str) -> bool:
        """Mục đích LLM (llm_chunk / llm_chat / llm_ocr) có cấu hình riêng (ít nhất một biến LLM_<MỤC ĐÍCH>_*)."""
        prefix = ENV_PREFIX[component] + "_"
        return any(k.startswith(prefix) and (v or "").strip() for k, v in self.env.items())

    def _value(self, component: str, field: str, own_type: str) -> str:
        """Giá trị env của trường: tên riêng (vd LLM_OCR_DEPLOYMENT) → tên chung (LLM_OCR_MODEL) → kế thừa trường
        kết nối từ LLM_* (mục đích LLM, cùng loại adapter)."""
        v = self._raw(component, field, own_type)
        if v or field not in FIELD_ALIASES:
            return v
        v = self._raw(component, FIELD_ALIASES[field], own_type)
        if field == "region" and v:  # ENDPOINT của Bedrock: "ap-northeast-1" hoặc URL có region
            m = _REGION.search(v)
            return m.group(0) if m else ""
        return v

    def _raw(self, component: str, field: str, own_type: str) -> str:
        v = self._get(env_name(component, field))
        if v or component not in LLM_PURPOSES or field not in INHERITED_FIELDS:
            return v
        base_type = self._get(env_name("llm", "type")).lower()
        return self._get(env_name("llm", field)) if own_type in ("", base_type) else ""

    def _env_label(self, component: str, field: str, own_type: str) -> str:
        """Tên biến để báo thiếu: tên chung (MODEL / ENDPOINT) nếu trường có tên chung."""
        if field in FIELD_ALIASES and not self._get(env_name(component, field)):
            return env_name(component, FIELD_ALIASES[field])
        return env_name(component, field)

    def _resolve(self, component: str) -> tuple[AdapterSpec, dict, dict]:
        """(spec, config, secrets) của component theo env. Ném NotConfigured nếu thiếu / sai."""
        kind = "llm" if component in LLM_PURPOSES else component  # mục đích LLM dùng danh mục adapter của LLM
        own_type = self._get(env_name(component, "type")).lower()
        type_ = own_type or (self._get(env_name("llm", "type")).lower() if kind != component else "")
        type_ = type_ or self._infer_type(component)
        if not type_:
            raise NotConfigured(component, "type_missing", env_name(component, "type"))
        try:
            spec = find_spec(kind, type_, self.app_env)
        except KeyError as e:
            raise NotConfigured(component, "type_unsupported", env_name(component, "type")) from e
        config: dict[str, Any] = {}
        secrets: dict[str, str] = {}
        for f in spec.fields:
            raw = self._value(component, f.name, own_type)
            if f.name == "auth" and not raw:
                raw = self._infer_auth(component, f, own_type)
            if f.kind == "secret":
                if raw:
                    secrets[f.name] = raw
                continue
            v: Any = raw if raw else f.default
            if isinstance(v, str) and "<" in v and ">" in v:  # giá trị mẫu kiểu https://<resource>...
                v = None
            if v in (None, ""):
                continue
            if f.kind == "number" and isinstance(v, str):
                try:
                    v = float(v) if "." in v else int(v)
                except ValueError as e:
                    raise NotConfigured(component, "not_number", self._env_label(component, f.name, own_type)) from e
            if f.kind == "bool" and isinstance(v, str):
                v = _as_bool(v)
            if f.kind == "select" and v not in f.options:
                raise NotConfigured(component, "invalid", self._env_label(component, f.name, own_type))
            config[f.name] = v
        for f in spec.fields:
            shown = all(config.get(k) == val for k, val in f.show_if.items())
            present = f.name in (secrets if f.kind == "secret" else config)
            # secret gắn với một chế độ auth (show_if) là bắt buộc khi chế độ đó được chọn
            needed = f.required or (f.kind == "secret" and bool(f.show_if))
            if needed and shown and not present:
                raise NotConfigured(component, "required", self._env_label(component, f.name, own_type))
        return spec, config, secrets

    def _infer_type(self, component: str) -> str:
        """Component chỉ có một adapter (CU = Azure) và đã đặt <X>_ENDPOINT → không cần <X>_TYPE."""
        if component in LLM_PURPOSES:
            return ""
        specs = specs_for(component, self.app_env)
        if len(specs) == 1 and self._get(env_name(component, "endpoint")):
            return specs[0].type
        return ""

    def _infer_auth(self, component: str, f, own_type: str = "") -> str:
        """<X>_AUTH trống: có <X>_API_KEY → key (Azure); có <X>_ACCESS_KEY_ID → access_key (AWS);
        không có → mặc định của adapter (managed_identity / iam_role). Đặt <X>_AUTH rõ ràng thì luôn theo đó."""
        if "key" in f.options and self._value(component, "api_key", own_type):
            return "key"
        if "access_key" in f.options and self._value(component, "access_key_id", own_type):
            return "access_key"
        if "api_key" in f.options and self._value(component, "api_key", own_type):  # Bedrock API key
            return "api_key"
        return ""

    def providers_public(self) -> dict:
        """Cho Admin UI (chỉ xem): adapter đang chọn, giá trị thường, secret chỉ có cờ "đã đặt"."""
        out: dict[str, dict] = {}
        for c in COMPONENTS + tuple(LLM_PURPOSES):
            if c in LLM_PURPOSES and not self.has_own(c):
                base = out.get("llm") or {}
                if base.get("ok"):  # cấu hình cũ có LLM_* chung → dùng chung, chỉ báo kế thừa
                    out[c] = {"type_env": env_name(c, "type"), "type": base.get("type"), "inherits": "llm",
                              "ok": True, "fields": []}  # fmt: skip
                else:  # chưa cấu hình: chỉ đúng biến của việc này (không phải LLM_TYPE chung)
                    out[c] = {"type_env": env_name(c, "type"), "type": None, "ok": False, "fields": [],
                              "error": {"code": "type_missing", "env": env_name(c, "type")}}  # fmt: skip
                continue
            type_ = self._get(env_name(c, "type")).lower()
            item: dict[str, Any] = {"type_env": env_name(c, "type"), "type": type_ or None, "fields": []}
            try:
                spec, config, secrets = self._resolve(c)
                item["type"] = spec.type  # có thể được suy ra (vd CU chỉ cần CU_ENDPOINT)
                item["service"] = spec.service
                item["ok"] = True
            except NotConfigured as e:
                item["ok"] = False
                item["error"] = e.public()
                try:
                    spec = find_spec("llm" if c in LLM_PURPOSES else c, type_, self.app_env) if type_ else None
                except KeyError:
                    spec = None
                config, secrets = {}, {}
                if spec:
                    item["service"] = spec.service
            if spec:
                for f in spec.fields:
                    if f.show_if and not all(
                        (config.get(k) or self._get(env_name(c, k))) == val for k, val in f.show_if.items()
                    ):
                        continue
                    row: dict[str, Any] = {"name": f.name, "env": env_name(c, f.name), "kind": f.kind}
                    if f.kind == "secret":
                        row["set"] = f.name in secrets or bool(self._get(env_name(c, f.name)))
                    else:
                        v = config.get(f.name, self._get(env_name(c, f.name)) or None)
                        row["value"] = v
                        row["default"] = not self._get(env_name(c, f.name)) and v is not None
                    item["fields"].append(row)
            out[c] = item
        return {"app_env": self.app_env, "components": out}

    def _shared(self, component: str) -> bool:
        """Mục đích LLM không có cấu hình riêng → dùng chung adapter "llm"."""
        return component in LLM_PURPOSES and not self.has_own(component)

    def build(self, component: str):
        """Dựng adapter mới từ env (để thử kết nối)."""
        if self._shared(component):
            return self.build("llm")
        spec, config, secrets = self._resolve(component)
        return spec.load(config, secrets)

    def adapter(self, component: str):
        """Adapter đang dùng cho component (env không đổi khi đang chạy → dựng một lần)."""
        if component in self.overrides:
            return self.overrides[component]
        if self._shared(component):  # ngoài khoá: adapter("llm") tự lấy khoá
            return self.adapter("llm")
        with self._lock:
            if component not in self._cache:
                try:
                    self._cache[component] = self.build(component)
                except NotConfigured as e:
                    log.warning("provider_not_configured component=%s reason=%s", component, e.reason)
                    raise
            return self._cache[component]

    def is_configured(self, component: str) -> bool:
        if component in self.overrides:
            return True
        if self._shared(component):
            return self.is_configured("llm")
        try:
            self._resolve(component)
        except NotConfigured:
            return False
        return True

    # ================================================================ lớp 4: tuỳ chọn pipeline
    def pipeline(self) -> tuple[int, PipelineOptions]:
        d = self.repo.get_setting("pipeline")
        if not d:
            return 0, PipelineOptions()
        return int(d["version"]), options_from(d["options"])

    def pipeline_at(self, version: int) -> PipelineOptions:
        """Tuỳ chọn ở đúng phiên bản job đã ghi lại (để chạy lại cho kết quả giống)."""
        cur_v, cur = self.pipeline()
        if version in (0, cur_v):
            return cur if version == cur_v else PipelineOptions()
        d = self.repo.s.get("settings_history", "pipeline", f"{version:08d}")
        return options_from(d["options"]) if d else cur

    def update_pipeline(self, options: dict, actor: str) -> tuple[int, PipelineOptions]:
        """Chỉ nhận các mục trong EDITABLE (khoá khác bỏ qua); mục không gửi giữ giá trị hiện tại."""
        v, cur = self.pipeline()
        merged = editable_dump(cur)
        for sec, vals in (options or {}).items():
            if sec in merged and isinstance(vals, dict):
                merged[sec].update({k: x for k, x in vals.items() if k in merged[sec]})
        opts = options_from(merged)
        v += 1
        doc = {"version": v, "options": editable_dump(opts), "updated_by": actor, "updated_at": now_iso()}
        self.repo.put_setting("pipeline", doc)
        self.repo.s.put("settings_history", "pipeline", f"{v:08d}", doc)
        self.repo.audit(actor, "settings.pipeline.update", "pipeline", version=v)
        return v, opts

    # ================================================================ xác thực SSO (từ env)
    def auth(self) -> dict:
        """Bật khi có client_id + client_secret. Không trả secret, chỉ cờ `secrets_set`."""
        out = {}
        for name, fields in AUTH_PROVIDERS.items():
            vals = {f: self._get(auth_env_name(name, f)) for f in fields}
            role = vals.get("default_role") or "viewer"
            out[name] = {
                "enabled": bool(vals["client_id"] and vals["client_secret"]),
                **{f: v for f, v in vals.items() if f not in AUTH_SECRETS},
                "default_role": role if role in ("viewer", "reviewer") else "viewer",
                "secrets_set": [f for f in AUTH_SECRETS if vals.get(f)],
                "env": {f: auth_env_name(name, f) for f in fields},
            }
        return out

    def auth_secret(self, name: str) -> str | None:
        return self._get(auth_env_name(name, "client_secret")) or None
