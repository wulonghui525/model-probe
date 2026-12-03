"""Read CCSwitch Codex provider metadata without printing credentials or changing config."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import ipaddress
from pathlib import Path
import sqlite3
import tomllib
from urllib.parse import urlsplit

from privacy import redact_text, redact_value


DEFAULT_DB = Path.home() / ".cc-switch" / "cc-switch.db"
REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh"}


def endpoint_reason(endpoint):
    """Allow HTTPS or literal local HTTP; never send credentials over remote plaintext."""
    try:
        parsed = urlsplit(endpoint)
        if (parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            return "缺少安全、明确的 API base URL"
        if parsed.scheme == "http" and parsed.hostname.lower() != "localhost":
            try:
                local = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                local = False
            if not local:
                return "远程 API 必须使用 HTTPS；仅本机回环地址允许 HTTP"
        parsed.port  # Validate malformed ports before any request or artifact is created.
    except (ValueError, TypeError, AttributeError):
        return "API base URL 无效"
    return ""


def api_base_url(endpoint):
    """Normalize known full endpoints for shared model-list and protocol routing."""
    base = endpoint.rstrip("/")
    for suffix in ("/responses", "/chat/completions"):
        if base.endswith(suffix):
            return base[:-len(suffix)]
    return base


def model_choices(records, key=""):
    """Keep only model IDs, labels and declared effort levels from a provider catalog."""
    choices = {}
    for item in records if isinstance(records, list) else []:
        if not isinstance(item, dict):
            continue
        model = item.get("id") or item.get("model")
        if not isinstance(model, str) or not model.strip() or len(model) > 200:
            continue
        label = item.get("displayName") or model
        levels = item.get("supported_reasoning_efforts", item.get("supported_reasoning_levels", []))
        efforts = []
        for level in levels if isinstance(levels, list) else []:
            effort = level.get("effort") if isinstance(level, dict) else level
            if isinstance(effort, str) and effort in REASONING_EFFORTS and effort not in efforts:
                efforts.append(effort)
        model = redact_text(model.strip(), key)
        label = redact_text(label, key)[:200]
        choices[model] = {"id": model, "label": label, "efforts": efforts}
    return list(choices.values())


@dataclass
class Provider:
    """A local config snapshot; api_key is memory-only and excluded from repr/metadata."""

    id: str
    name: str
    current: bool
    base_url: str = ""
    model: str = ""
    api: str = ""
    reason: str = ""
    api_key: str = field(default="", repr=False)
    _known_key: str = field(default="", repr=False)
    reasoning_effort: str | None = None
    model_catalog: list = field(default_factory=list, repr=False)
    provider_source: str = "ccswitch"
    config_revision: int = 0

    def __repr__(self) -> str:
        """Keep accidental object logging within the same redacted metadata boundary."""
        return f"Provider({self.metadata()!r})"

    def metadata(self) -> dict:
        """Return only the allowlisted fields safe for inventory and run records."""
        data = {
            "id": self.id,
            "app_type": "codex" if self.provider_source == "ccswitch" else None,
            "provider_source": self.provider_source,
            "config_revision": self.config_revision,
            "name": self.name,
            "current": self.current,
            "base_url": self.base_url,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "api": self.api,
            "ready": not self.reason,
            "reason": self.reason,
        }
        return redact_value(data, self._known_key)


def local_provider(values, provider_id, key="", revision=0):
    """Validate app-owned configuration without persisting or reflecting its credential."""
    fields = {}
    for name, limit in (("name", 100), ("base_url", 2000), ("model", 200)):
        value = values.get(name)
        if (not isinstance(value, str) or not value.strip() or len(value) > limit
                or any(ord(char) < 32 for char in value) or redact_text(value, key) != value):
            raise ValueError("供应商名称、API 地址或模型无效，配置字段不能包含凭据")
        fields[name] = value.strip()
    reason = endpoint_reason(fields["base_url"])
    if reason:
        raise ValueError(reason)
    api = values.get("api")
    if api not in {"responses", "chat_completions"}:
        raise ValueError("请选择 Responses 或 Chat Completions 协议")
    endpoint = fields["base_url"].rstrip("/")
    if ((api == "responses" and endpoint.endswith("/chat/completions"))
            or (api == "chat_completions" and endpoint.endswith("/responses"))):
        raise ValueError("API 完整端点与所选协议不一致")
    effort = values.get("reasoning_effort")
    if effort is not None and effort not in REASONING_EFFORTS:
        raise ValueError("请选择有效的默认思考强度")
    return Provider(provider_id, fields["name"], False, endpoint, fields["model"], api,
                    api_key=key, _known_key=key, reasoning_effort=effort,
                    provider_source="local", config_revision=revision)


def parse_provider(provider_id: str, name: str, current: bool, raw: str) -> Provider:
    """Parse supported API-key config, failing closed for ambiguous authentication."""
    provider = Provider(provider_id, name, current)
    try:
        settings = json.loads(raw)
        auth = settings.get("auth") or {}
        known_key = auth.get("OPENAI_API_KEY")
        provider._known_key = known_key if isinstance(known_key, str) else ""
        config = tomllib.loads(settings.get("config", ""))
        provider_name = config.get("model_provider", "")
        options = config.get("model_providers", {}).get(provider_name, {})
        provider.model = str(config.get("model") or "")
        effort = config.get("model_reasoning_effort")
        if effort is not None and (not isinstance(effort, str) or not effort.strip()):
            provider.reason = "推理强度配置无效"
            return provider
        provider.reasoning_effort = effort.strip() if effort is not None else None
        catalog = settings.get("modelCatalog")
        provider.model_catalog = model_choices(catalog.get("models") if isinstance(catalog, dict) else [], provider._known_key)
        endpoint = options.get("base_url", "")
        if provider._known_key and provider._known_key in endpoint:
            provider.reason = "API 地址中含凭据，暂不支持"
            return provider
        provider.reason = endpoint_reason(endpoint)
        if provider.reason:
            return provider
        provider.base_url = endpoint
        provider.api = {
            "responses": "responses",
            "chat": "chat_completions",
            "chat_completions": "chat_completions",
        }.get(options.get("wire_api"), "")
        if auth.get("auth_mode") not in {None, "", "apikey", "api_key"}:
            provider.reason = "网页登录/OAuth 认证暂不支持"
        elif options.get("http_headers") or options.get("env_http_headers"):
            provider.reason = "包含自定义认证/请求头，需要明确适配"
        elif options.get("experimental_bearer_token"):
            provider.reason = "内联令牌认证需要明确适配"
        elif options.get("env_key") not in {None, "", "OPENAI_API_KEY"}:
            provider.reason = "自定义环境凭据引用暂不支持"
        elif not provider.api:
            provider.reason = "wire_api 缺失或协议暂不支持"
        elif not provider.model:
            provider.reason = "未配置请求模型"
        elif not isinstance(auth.get("OPENAI_API_KEY"), str) or not auth["OPENAI_API_KEY"]:
            provider.reason = "未配置可用 API Key"
        else:
            provider.api_key = auth["OPENAI_API_KEY"]
    except (ValueError, TypeError, AttributeError, KeyError):
        # Do not include parser exceptions: invalid source strings may contain secrets.
        provider.reason = "供应商配置不是受支持的 JSON/TOML 结构"
    return provider


def load_providers(db: Path = DEFAULT_DB) -> list[Provider]:
    """Take a read-only SQLite snapshot; never export the source config or auth JSON."""
    db = db.expanduser().resolve()
    connection = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        with connection:
            rows = connection.execute(
                "SELECT id, name, is_current, settings_config FROM providers "
                "WHERE app_type = ? ORDER BY COALESCE(sort_index, 2147483647), name, id",
                ("codex",),
            ).fetchall()
        return [parse_provider(row[0], row[1], bool(row[2]), row[3]) for row in rows]
    finally:
        connection.close()


def select_providers(providers: list[Provider], selector: str) -> list[Provider]:
    """Resolve current, all, or an exact provider ID/name; reject ambiguous names."""
    if selector == "all":
        return providers
    if selector == "current":
        matches = [provider for provider in providers if provider.current]
    else:
        matches = [provider for provider in providers if provider.id == selector]
        if not matches:
            matches = [provider for provider in providers if provider.name == selector]
    if len(matches) != 1:
        raise ValueError("供应商选择不存在或不唯一；请使用明确的供应商 ID")
    return matches


def main() -> int:
    """Print safe inventory only; this command never makes a model request."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--select", default="current", help="current, all, exact ID/name")
    args = parser.parse_args()
    try:
        providers = select_providers(load_providers(args.db), args.select)
    except sqlite3.Error:
        print(json.dumps({"error": "CCSwitch 数据库不可读或结构不兼容"}, ensure_ascii=False))
        return 2
    except (ValueError, OSError) as error:
        message = str(error) if isinstance(error, ValueError) else "配置路径不可读"
        print(json.dumps({"error": message}, ensure_ascii=False))
        return 2
    print(json.dumps([provider.metadata() for provider in providers], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
