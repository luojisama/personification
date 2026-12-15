from __future__ import annotations

from .provider_catalog import normalize_purpose_bindings, stable_provider_id

import asyncio
import hashlib
import inspect
import json
import logging
import threading
import time
import httpx
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

from .llm_context import (
    LLM_MAX_WIRE_ATTEMPTS,
    current_llm_context,
    remember_successful_route,
    reset_llm_context,
    set_wire_retry_disabled,
    set_wire_budget,
    successful_route_key,
    use_single_attempt_retry_policy,
    wire_budget_remaining,
)
from .gemini_transport import safe_upstream_diagnostics
from .context_budget import ContextBudget, ContextBudgetExceeded, estimate_request_tokens, fit_request_to_budget, record_usage_calibration, request_token_categories, route_estimation_multiplier
from .provider_types import (
    PROVIDER_TYPE_REMOVED,
    normalize_removed_provider_type,
    removed_provider_migration_hint,
)
from .route_capabilities import DEFAULT_ROUTE_CAPABILITY_REGISTRY, RouteKey
from .safety_filter import build_safe_reframe_messages, detect_route_safety_issue
from .tool_schema_compat import classify_schema_rejection, prepare_tools_for_provider


_EMITTED_ROUTE_WARNINGS: set[str] = set()
_ROUTE_WARNING_LOCK = threading.RLock()
_NATIVE_COUNT_WARNED_TYPES: set[str] = set()


def _warn_native_count_failure(exc: Exception) -> None:
    error_type = type(exc).__name__
    with _ROUTE_WARNING_LOCK:
        if error_type in _NATIVE_COUNT_WARNED_TYPES:
            return
        _NATIVE_COUNT_WARNED_TYPES.add(error_type)
    logging.getLogger(__name__).warning(
        "[provider] native token counter unavailable error_type=%s", error_type,
    )
_CANONICAL_PROVIDER_CODES = {
    "provider_auth_failed",
    "provider_call_failed",
    "provider_caller_unavailable",
    "provider_context_budget_exceeded",
    "provider_invalid_response",
    "provider_model_candidate_unavailable",
    "provider_model_unavailable",
    "provider_network_failed",
    "provider_permission_denied",
    "provider_request_rejected",
    "provider_request_budget_exhausted",
    "provider_safety_block",
    "provider_timeout",
    "provider_type_removed",
    "provider_vision_unavailable",
    "providers_exhausted",
}
_MODEL_UNAVAILABLE_ERROR_CODES = {
    "invalid_model",
    "model_deprecated",
    "model_not_available",
    "model_not_found",
    "unsupported_model",
}
_SAFE_MULTIMODAL_PART_TYPES = {
    "image_url": "image_url",
    "image_file": "image_file",
    "input_image": "input_image",
    "image": "anthropic_image",
    "input_audio": "input_audio",
    "video_url": "video_url",
    "video_file": "video_file",
    "audio_url": "audio_url",
    "audio_file": "audio_file",
}


def _tool_caller_impl() -> Any:
    from ..skills.skillpacks.tool_caller.scripts import impl

    return impl


def _build_tool_caller(config: Any) -> Any:
    return _tool_caller_impl().build_tool_caller(config)


def _tool_caller_response_cls() -> Any:
    return _tool_caller_impl().ToolCallerResponse


def _build_vision_caller(config: Any) -> Any:
    from ..skills.skillpacks.vision_caller.scripts.impl import build_vision_caller

    return build_vision_caller(config)


@dataclass(frozen=True)
class ProviderResolution:
    provider: dict[str, str]
    source: str
    ignored_sources: tuple[str, ...] = ()


class RoutedToolCallerError(RuntimeError):
    def __init__(self, attempts: list[dict[str, Any]]) -> None:
        self.route_attempts = tuple(dict(item) for item in attempts)
        selected = self._select_attempt(attempts)
        self.code = str(selected.get("code") or "providers_exhausted")
        self.status_code = int(selected.get("status_code") or 0)
        self.retryable = bool(selected.get("retryable", True))
        self.auth_mode = str(selected.get("auth_mode") or "")[:48]
        self.request_count = sum(max(1, int(item.get("request_count") or 1)) for item in attempts)
        self.request_kind = str(selected.get("request_kind") or "")[:32]
        self.request_purpose = str(selected.get("request_purpose") or "")[:64]
        self.message_count = max(0, int(selected.get("message_count") or 0))
        self.prompt_chars = max(0, int(selected.get("prompt_chars") or 0))
        self.tools_count = max(0, int(selected.get("tools_count") or 0))
        self.wire_tools_count = max(0, int(selected.get("wire_tools_count", self.tools_count) or 0))
        self.tool_names_hash = str(selected.get("tool_names_hash") or "")[:16]
        self.tool_schema_hash = str(selected.get("tool_schema_hash") or "")[:16]
        self.builtin_search = bool(selected.get("builtin_search", False))
        self.image_count = max(0, int(selected.get("image_count") or 0))
        self.multimodal_types = str(selected.get("multimodal_types") or "")[:160]
        self.multimodal_type_counts = str(selected.get("multimodal_type_counts") or "")[:160]
        self.upstream_status = str(selected.get("upstream_status") or "")[:48]
        self.upstream_reason = str(selected.get("upstream_reason") or "")[:48]
        self.upstream_detail_code = str(selected.get("upstream_detail_code") or "")[:64]
        super().__init__("all routed tool callers failed")

    @staticmethod
    def _select_attempt(attempts: list[dict[str, Any]]) -> dict[str, Any]:
        priorities = (
            lambda item: item.get("code") == "provider_model_candidate_unavailable",
            lambda item: item.get("code") == "provider_auth_failed" or item.get("status_code") == 401,
            lambda item: item.get("code") == "provider_permission_denied" or item.get("status_code") == 403,
            lambda item: item.get("code") == "provider_request_rejected" or (
                item.get("status_code") in {400, 422}
                and item.get("code") not in {"provider_model_candidate_unavailable", "provider_model_unavailable"}
            ),
            lambda item: item.get("code") == "provider_model_unavailable" or item.get("status_code") == 404,
            lambda item: bool(item.get("retryable")),
        )
        for predicate in priorities:
            matched = next((item for item in attempts if predicate(item)), None)
            if matched is not None:
                return matched
        return attempts[-1] if attempts else {"code": "providers_exhausted", "retryable": True}


def _route_trace_atom(value: Any, *, limit: int) -> str:
    text = "_".join(str(value or "").split())
    text = text.replace("|", "_").replace("=", "_")
    return text[:limit] or "-"


def summarize_provider_route_attempts(exc: BaseException, *, limit: int = 3) -> str:
    current: BaseException | None = exc
    seen: set[int] = set()
    attempts: list[dict[str, Any]] = []
    while current is not None and id(current) not in seen and len(seen) < 6:
        seen.add(id(current))
        candidate = getattr(current, "route_attempts", None)
        if isinstance(candidate, (list, tuple)):
            attempts = [dict(item) for item in candidate if isinstance(item, dict)]
            break
        current = current.__cause__ or current.__context__
    if not attempts:
        return ""
    rendered: list[str] = [f"route_count={len(attempts)}"]
    for index, attempt in enumerate(attempts[: max(1, int(limit or 1))], start=1):
        code = str(attempt.get("code") or "provider_call_failed").strip().lower()
        if code not in _CANONICAL_PROVIDER_CODES:
            code = "provider_call_failed"
        try:
            status = max(0, int(attempt.get("status_code") or 0))
        except (TypeError, ValueError):
            status = 0
        try:
            tools_count = max(0, int(attempt.get("wire_tools_count") or 0))
        except (TypeError, ValueError):
            tools_count = 0
        try:
            request_count = max(1, int(attempt.get("request_count") or 1))
        except (TypeError, ValueError):
            request_count = 1
        route = "|".join(
            (
                f"provider:{_route_trace_atom(attempt.get('provider'), limit=48)}",
                f"api:{_route_trace_atom(attempt.get('api_type'), limit=32)}",
                f"model:{_route_trace_atom(attempt.get('concrete_model') or attempt.get('model'), limit=80)}",
                f"http:{status or '-'}",
                f"tools:{tools_count}",
                f"schema:{_route_trace_atom(attempt.get('tool_schema_hash') or attempt.get('tool_names_hash'), limit=16)}",
                f"requests:{request_count}",
                f"code:{code}",
                f"exception:{_route_trace_atom(attempt.get('exception_type'), limit=80)}",
                f"schema_rejection:{_route_trace_atom(attempt.get('schema_rejection_code'), limit=64)}",
            )
        )
        upstream_status = _route_trace_atom(attempt.get("upstream_status"), limit=48)
        upstream_detail = _route_trace_atom(attempt.get("upstream_detail_code"), limit=64)
        if upstream_status != "-" or upstream_detail != "-":
            route += f"|upstream:{upstream_status}/{upstream_detail}"
        rendered.append(f"route_{index}={route}")
    return " ".join(rendered)


def _exception_route_metadata(exc: BaseException) -> tuple[int, str, bool, str, str, str, int]:
    current: BaseException | None = exc
    seen: set[int] = set()
    status_code = 0
    code = ""
    retryable = False
    concrete_model = ""
    next_model = ""
    auth_mode = ""
    request_count = 0
    saw_model_unavailable_text = False
    class_names: list[str] = []
    while current is not None and id(current) not in seen and len(seen) < 6:
        seen.add(id(current))
        class_names.append(type(current).__name__.lower())
        candidate_code = str(getattr(current, "code", "") or "").strip().lower()
        current_text = str(current or "").strip().lower()
        saw_model_unavailable_text = saw_model_unavailable_text or any(
            marker in current_text
            for marker in (
                "model does not exist",
                "model is invalid",
                "model is not available",
                "model not found",
                "model unavailable",
                "model was not found",
            )
        )
        if (
            candidate_code in _MODEL_UNAVAILABLE_ERROR_CODES
            and code != "provider_model_candidate_unavailable"
        ):
            code = "provider_model_unavailable"
        elif candidate_code == "provider_model_candidate_unavailable":
            code = candidate_code
        elif candidate_code == "provider_model_unavailable" and code != "provider_model_candidate_unavailable":
            code = candidate_code
        elif not code and candidate_code in _CANONICAL_PROVIDER_CODES:
            code = candidate_code
        if not status_code:
            values = (
                getattr(current, "status_code", None),
                getattr(getattr(current, "response", None), "status_code", None),
            )
            for value in values:
                try:
                    status_code = int(value or 0)
                except (TypeError, ValueError):
                    continue
                if status_code:
                    break
        retryable = retryable or getattr(current, "retryable", False) is True
        if not concrete_model:
            concrete_model = str(getattr(current, "concrete_model", "") or "").strip()
        if not next_model:
            next_model = str(getattr(current, "next_model", "") or "").strip()
        if not auth_mode:
            auth_mode = str(getattr(current, "auth_mode", "") or "").strip().lower()
        if not request_count:
            try:
                request_count = int(getattr(current, "request_count", 0) or 0)
            except (TypeError, ValueError):
                request_count = 0
        current = current.__cause__ or current.__context__
    from .provider_health import is_auth_unavailable

    unavailable = status_code == 503 and is_auth_unavailable(exc)
    if status_code == 401 or unavailable:
        code = "provider_auth_failed"
    elif status_code == 403:
        code = "provider_permission_denied"
    elif saw_model_unavailable_text and code != "provider_model_candidate_unavailable":
        code = "provider_model_unavailable"
    elif status_code in {400, 422}:
        if code not in {"provider_model_candidate_unavailable", "provider_model_unavailable"}:
            code = "provider_request_rejected"
    elif status_code == 404:
        code = (
            "provider_model_candidate_unavailable"
            if code == "provider_model_candidate_unavailable"
            else "provider_model_unavailable"
        )
    elif any("timeout" in name for name in class_names):
        code = "provider_timeout"
        retryable = True
    elif any(
        marker in name
        for name in class_names
        for marker in ("connect", "network", "protocol", "readerror", "writeerror", "dnserror")
    ):
        code = "provider_network_failed"
        retryable = True
    elif not code:
        code = "provider_call_failed"
    if unavailable or status_code in {400, 401, 403, 422} or (
        status_code == 404 and code != "provider_model_candidate_unavailable"
    ):
        retryable = False
    elif status_code in {408, 409, 425, 429} or status_code >= 500:
        retryable = True
    return (
        status_code,
        code,
        retryable,
        concrete_model[:120],
        next_model[:120],
        auth_mode[:48],
        max(1, request_count),
    )


def _is_provider_failure(exc: Exception) -> bool:
    """Only upstream failures may select another route.

    A plain TypeError/RuntimeError from request preparation or a caller is an
    implementation fault; labelling it as a provider outage hides the cause
    and can issue an unrelated second request.
    """
    current: BaseException | None = exc
    if isinstance(exc, (TypeError, AttributeError, AssertionError, NameError, KeyError)):
        return False
    sdk_error_types: list[type[BaseException]] = []
    try:
        from openai import APIError as OpenAIAPIError
        sdk_error_types.append(OpenAIAPIError)
    except ImportError:
        pass
    try:
        from anthropic import APIError as AnthropicAPIError
        sdk_error_types.append(AnthropicAPIError)
    except ImportError:
        pass
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(seen) < 6:
        seen.add(id(current))
        if str(getattr(current, "code", "") or "").strip().lower() in _CANONICAL_PROVIDER_CODES | _MODEL_UNAVAILABLE_ERROR_CODES:
            return True
        if getattr(current, "status_code", None) is not None or getattr(getattr(current, "response", None), "status_code", None) is not None:
            return True
        if isinstance(current, (TimeoutError, ConnectionError, httpx.TransportError, httpx.HTTPStatusError)):
            return True
        if sdk_error_types and isinstance(current, tuple(sdk_error_types)):
            return True
        current = current.__cause__
    return False


def _exception_wire_tools_count(exc: BaseException) -> int | None:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(seen) < 6:
        seen.add(id(current))
        if hasattr(current, "wire_tools_count"):
            try:
                return max(0, int(getattr(current, "wire_tools_count", 0) or 0))
            except (TypeError, ValueError):
                return 0
        current = current.__cause__ or current.__context__
    return None


def _response_wire_tools_count(response: Any, fallback: int) -> int:
    value = getattr(response, "wire_tools_count", None)
    if value is None:
        value = fallback
        try:
            response.wire_tools_count = max(0, int(value or 0))
        except Exception:
            pass
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return max(0, int(fallback or 0))


def _attach_response_wire_tools_count(exc: BaseException, response: Any, fallback: int) -> None:
    try:
        exc.wire_tools_count = _response_wire_tools_count(response, fallback)
    except Exception:
        pass


def _request_text_chars(messages: list[dict]) -> int:
    total = 0
    for message in list(messages or []):
        if not isinstance(message, dict):
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            total += len(content)
            continue
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                total += len(str(part.get("text", "") or ""))
    return total


def _request_tool_name(tool: Any) -> str:
    if not isinstance(tool, dict):
        return ""
    function = tool.get("function", tool)
    if not isinstance(function, dict):
        return ""
    return str(function.get("name", "") or "").strip()


def _request_multimodal_shape(messages: list[dict]) -> tuple[int, str, str]:
    """Return bounded multimodal facts without inspecting media payloads."""

    image_count = 0
    observed: dict[str, int] = {}
    for message in list(messages or []):
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            raw_type = str(part.get("type") or "").strip().lower()
            part_type = _SAFE_MULTIMODAL_PART_TYPES.get(
                raw_type
            )
            if not part_type and ("inlineData" in part or "inline_data" in part):
                # Gemini transport can carry inline data without a generic type.
                # Its payload is never inspected or logged.
                part_type = "gemini_inline_data"
            if not part_type:
                continue
            observed[part_type] = observed.get(part_type, 0) + 1
            if part_type in {"image_url", "image_file", "input_image", "anthropic_image"}:
                image_count += 1
    types = ",".join(sorted(observed))
    type_counts = ",".join(f"{key}:{observed[key]}" for key in sorted(observed))
    return image_count, types, type_counts


def _safe_request_shape(
    messages: list[dict],
    tools: list[dict],
    use_builtin_search: bool,
) -> dict[str, Any]:
    names = sorted(name for name in (_request_tool_name(tool) for tool in list(tools or [])) if name)
    names_hash = hashlib.sha256("\0".join(names).encode("utf-8")).hexdigest()[:12] if names else ""
    schema_json = json.dumps(
        list(tools or []),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    schema_hash = hashlib.sha256(schema_json.encode("utf-8")).hexdigest()[:12] if tools else ""
    purpose = str(current_llm_context().get("purpose") or "").strip()[:64]
    image_count, multimodal_types, multimodal_type_counts = _request_multimodal_shape(messages)
    return {
        "request_kind": "function_calling" if tools else "text",
        "request_purpose": purpose,
        "message_count": len(list(messages or [])),
        "prompt_chars": _request_text_chars(messages),
        "tools_count": len(list(tools or [])),
        "tool_names_hash": names_hash,
        "tool_schema_hash": schema_hash,
        "builtin_search": bool(use_builtin_search),
        "image_count": image_count,
        "multimodal_types": multimodal_types,
        "multimodal_type_counts": multimodal_type_counts,
    }


def _normalize_api_type(api_type: str) -> str:
    value = normalize_removed_provider_type(api_type)
    if value == PROVIDER_TYPE_REMOVED:
        return PROVIDER_TYPE_REMOVED
    if value in {"gemini", "gemini_official"}:
        return "gemini_official"
    if value == "anthropic":
        return "anthropic"
    if value in {"openai_codex", "codex"}:
        return "openai_codex"
    if value in {"gemini_cli", "geminicli"}:
        return "gemini_cli"
    if value in {"antigravity_cli", "antigravity", "agy", "agy_cli"}:
        return "antigravity_cli"
    return "openai"


def _provider_signature(provider: dict[str, Any] | None) -> tuple[str, str, str, str, str, str]:
    payload = provider or {}
    api_type = _normalize_api_type(str(payload.get("api_type", "") or ""))
    return (
        api_type,
        str(payload.get("api_url", "") or "").strip(),
        str(payload.get("api_key", "") or "").strip(),
        str(payload.get("model", "") or "").strip(),
        str(payload.get("auth_path", "") or "").strip(),
        (
            str(payload.get("gemini_auth_mode", "auto") or "auto").strip().lower()
            if api_type == "gemini_official"
            else ""
        ),
    )


def _provider_model_is_compatible(api_type: str, model: str) -> bool:
    normalized_type = _normalize_api_type(api_type)
    if normalized_type == PROVIDER_TYPE_REMOVED:
        return False
    normalized_model = str(model or "").strip().lower()
    if not normalized_model:
        return False
    if normalized_type == "openai_codex":
        return not normalized_model.startswith(("gemini", "claude"))
    if normalized_type in {"gemini_official", "gemini_cli", "antigravity_cli"}:
        return not normalized_model.startswith(("gpt-", "claude"))
    if normalized_type == "anthropic":
        return not normalized_model.startswith(("gpt-", "gemini"))
    return True


def _provider_is_usable(provider: dict[str, Any] | None) -> bool:
    payload = provider or {}
    api_type = _normalize_api_type(str(payload.get("api_type", "") or "openai"))
    if api_type == PROVIDER_TYPE_REMOVED:
        return False
    model = str(payload.get("model", "") or "").strip()
    if not model:
        return False
    if not _provider_model_is_compatible(api_type, model):
        return False
    if api_type in {"openai_codex", "gemini_cli", "antigravity_cli"}:
        return True
    return bool(str(payload.get("api_key", "") or "").strip())


def _warn_once(logger: Any, key: str, message: str) -> None:
    if logger is None:
        return
    with _ROUTE_WARNING_LOCK:
        if key in _EMITTED_ROUTE_WARNINGS:
            return
        _EMITTED_ROUTE_WARNINGS.add(key)
    try:
        logger.warning(message)
    except Exception:
        pass


def _provider_summary(provider: dict[str, Any] | None) -> str:
    payload = provider or {}
    api_type = str(payload.get("api_type", "") or "").strip() or "unset"
    model = str(payload.get("model", "") or "").strip() or "unset"
    return f"{api_type}:{model}"


def _legacy_source_field_names(source: str) -> tuple[str, ...]:
    mapping = {
        "legacy_vision_fallback": (
            "personification_vision_fallback_provider",
            "personification_vision_fallback_model",
            "personification_labeler_api_type",
            "personification_labeler_api_url",
            "personification_labeler_api_key",
            "personification_labeler_model",
        ),
        "legacy_labeler": (
            "personification_labeler_api_type",
            "personification_labeler_api_url",
            "personification_labeler_api_key",
            "personification_labeler_model",
        ),
        "legacy_style": (
            "personification_style_api_type",
            "personification_style_api_url",
            "personification_style_api_key",
            "personification_style_api_model",
        ),
        "legacy_persona": (
            "personification_persona_api_type",
            "personification_persona_api_url",
            "personification_persona_api_key",
            "personification_persona_model",
        ),
        "legacy_compress": (
            "personification_compress_api_type",
            "personification_compress_api_url",
            "personification_compress_api_key",
            "personification_compress_model",
        ),
    }
    return mapping.get(str(source or "").strip(), ())


def _field_is_configured(plugin_config: Any, field_name: str) -> bool:
    value = getattr(plugin_config, field_name, "")
    if isinstance(value, bool):
        return bool(value)
    return bool(str(value or "").strip())


def _describe_legacy_source(plugin_config: Any, source: str, provider: dict[str, Any] | None) -> str:
    field_names = [
        field_name
        for field_name in _legacy_source_field_names(source)
        if _field_is_configured(plugin_config, field_name)
    ]
    fields_text = ", ".join(field_names) if field_names else "unknown_fields"
    return f"{source} ({_provider_summary(provider)}; configured fields: {fields_text})"


def _get_primary_provider_list(plugin_config: Any, logger: Any) -> list[dict[str, Any]]:
    from .provider_router import get_configured_api_providers as get_configured_api_providers_core

    try:
        providers = list(get_configured_api_providers_core(plugin_config, logger) or [])
    except Exception:
        providers = []
    return [dict(provider) for provider in providers if isinstance(provider, dict)]


def list_primary_providers(plugin_config: Any, logger: Any) -> list[dict[str, Any]]:
    """返回当前配置的全部主回复 provider（api_pools 解析后），供 WebUI 逐个测试。"""
    return _get_primary_provider_list(plugin_config, logger)


def build_single_provider_caller(
    plugin_config: Any,
    provider: dict[str, Any],
    *,
    thinking_mode_override: str = "",
    model_override: str = "",
) -> ToolCaller:
    """为单个 provider 构建独立 caller（不走路由/回退），用于逐个连通性测试。"""
    if _normalize_api_type(str((provider or {}).get("api_type", "") or "")) == PROVIDER_TYPE_REMOVED:
        error = RuntimeError(f"{PROVIDER_TYPE_REMOVED}: {removed_provider_migration_hint()}")
        error.code = PROVIDER_TYPE_REMOVED
        error.retryable = False
        raise error
    return _build_tool_caller(
        _ProviderConfigProxy(
            plugin_config,
            provider,
            thinking_mode_override=thinking_mode_override,
            model_override=model_override,
        )
    )


def get_primary_provider_config(plugin_config: Any, logger: Any) -> dict[str, str]:
    providers = _get_primary_provider_list(plugin_config, logger)
    if providers:
        primary = providers[0]
        return {
            "api_type": str(primary.get("api_type", "") or ""),
            "api_url": str(primary.get("api_url", "") or ""),
            "api_key": str(primary.get("api_key", "") or ""),
            "model": str(primary.get("model", "") or ""),
            "auth_path": str(primary.get("auth_path", "") or ""),
            "gemini_auth_mode": str(primary.get("gemini_auth_mode", "auto") or "auto"),
        }
    legacy_api_type = _normalize_api_type(
        str(getattr(plugin_config, "personification_api_type", "") or "")
    )
    if legacy_api_type == PROVIDER_TYPE_REMOVED:
        # A removed route may still have stale URL/key/model values in an old
        # configuration file.  Do not carry them into a runtime provider
        # payload (or any downstream diagnostic) after recognizing its type.
        return {
            "api_type": PROVIDER_TYPE_REMOVED,
            "api_url": "",
            "api_key": "",
            "model": "",
            "auth_path": "",
            "gemini_auth_mode": "auto",
        }
    return {
        "api_type": legacy_api_type,
        "api_url": str(getattr(plugin_config, "personification_api_url", "") or ""),
        "api_key": str(getattr(plugin_config, "personification_api_key", "") or ""),
        "model": str(getattr(plugin_config, "personification_model", "") or ""),
        "auth_path": (
            str(getattr(plugin_config, "personification_codex_auth_path", "") or "")
            if legacy_api_type == "openai_codex"
            else ""
        ),
        "gemini_auth_mode": str(
            getattr(plugin_config, "personification_gemini_auth_mode", "auto") or "auto"
        ),
    }


def _any_values(values: Iterable[Any]) -> bool:
    return any(str(value or "").strip() for value in values)


def _build_provider(
    *,
    api_type: str = "",
    api_url: str = "",
    api_key: str = "",
    model: str = "",
    auth_path: str = "",
    gemini_auth_mode: str = "",
    inherit: dict[str, str] | None = None,
) -> dict[str, str] | None:
    base = dict(inherit or {})
    resolved_api_type = _normalize_api_type(api_type or base.get("api_type", "") or "openai")
    if resolved_api_type == PROVIDER_TYPE_REMOVED:
        return None
    resolved_api_url = str(api_url or base.get("api_url", "") or "").strip()
    resolved_api_key = str(api_key or base.get("api_key", "") or "").strip()
    resolved_model = str(model or base.get("model", "") or "").strip()
    resolved_auth_path = str(auth_path or base.get("auth_path", "") or "").strip()
    resolved_gemini_auth_mode = str(
        gemini_auth_mode or base.get("gemini_auth_mode", "auto") or "auto"
    ).strip()
    provider = {
        "api_type": resolved_api_type,
        "api_url": resolved_api_url,
        "api_key": resolved_api_key,
        "model": resolved_model,
        "auth_path": resolved_auth_path,
        "gemini_auth_mode": resolved_gemini_auth_mode,
    }
    return provider if _provider_is_usable(provider) else None


def _resolve_explicit_global_fallback(
    plugin_config: Any,
    *,
    primary_provider: dict[str, str],
) -> ProviderResolution | None:
    del primary_provider
    fallback_api_type = str(
        getattr(plugin_config, "personification_fallback_api_type", "") or ""
    )
    if _normalize_api_type(fallback_api_type) == PROVIDER_TYPE_REMOVED:
        # Check the type before reading any stale fallback credentials.
        return None
    explicit_values = (
        fallback_api_type,
        getattr(plugin_config, "personification_fallback_api_url", ""),
        getattr(plugin_config, "personification_fallback_api_key", ""),
        getattr(plugin_config, "personification_fallback_model", ""),
        getattr(plugin_config, "personification_fallback_auth_path", ""),
    )
    if not _any_values(explicit_values):
        return None
    provider = _build_provider(
        api_type=fallback_api_type,
        api_url=str(getattr(plugin_config, "personification_fallback_api_url", "") or ""),
        api_key=str(getattr(plugin_config, "personification_fallback_api_key", "") or ""),
        model=str(getattr(plugin_config, "personification_fallback_model", "") or ""),
        auth_path=str(getattr(plugin_config, "personification_fallback_auth_path", "") or ""),
        gemini_auth_mode=str(
            getattr(plugin_config, "personification_gemini_auth_mode", "auto") or "auto"
        ),
    )
    if provider is None:
        return None
    return ProviderResolution(provider=provider, source="fallback")


def _collect_legacy_global_fallback_candidates(
    plugin_config: Any,
    *,
    primary_provider: dict[str, str],
) -> list[ProviderResolution]:
    del primary_provider
    candidates: list[ProviderResolution] = []
    gemini_auth_mode = str(
        getattr(plugin_config, "personification_gemini_auth_mode", "auto") or "auto"
    )

    vision_provider = str(
        getattr(plugin_config, "personification_vision_fallback_provider", "") or ""
    )
    labeler_api_type = str(
        getattr(plugin_config, "personification_labeler_api_type", "") or ""
    )
    vision_type_removed = _normalize_api_type(vision_provider) == PROVIDER_TYPE_REMOVED
    labeler_type_removed = _normalize_api_type(labeler_api_type) == PROVIDER_TYPE_REMOVED
    labeler_api_url = ""
    labeler_api_key = ""
    labeler_model = ""
    if not labeler_type_removed:
        labeler_api_url = str(
            getattr(plugin_config, "personification_labeler_api_url", "") or ""
        )
        labeler_api_key = str(
            getattr(plugin_config, "personification_labeler_api_key", "") or ""
        )
        labeler_model = str(
            getattr(plugin_config, "personification_labeler_model", "") or ""
        )
    vision_model = ""
    if not vision_type_removed and not labeler_type_removed:
        vision_model = str(
            getattr(plugin_config, "personification_vision_fallback_model", "") or ""
        )
    legacy_vision_configured = _any_values((vision_provider, vision_model))
    if (
        not vision_type_removed
        and not labeler_type_removed
        and bool(getattr(plugin_config, "personification_vision_fallback_enabled", True))
        and legacy_vision_configured
    ):
        legacy_vision = _build_provider(
            api_type=vision_provider or labeler_api_type,
            api_url=labeler_api_url,
            api_key=labeler_api_key,
            model=vision_model or labeler_model,
            auth_path=str(getattr(plugin_config, "personification_codex_auth_path", "") or ""),
            gemini_auth_mode=gemini_auth_mode,
        )
        if legacy_vision is not None:
            candidates.append(ProviderResolution(provider=legacy_vision, source="legacy_vision_fallback"))

    labeler_configured = not labeler_type_removed and (
        _any_values((labeler_api_url, labeler_api_key)) or (
        _normalize_api_type(labeler_api_type) == "openai_codex" and _any_values((labeler_model,))
        )
    )
    if labeler_configured:
        labeler = _build_provider(
            api_type=labeler_api_type,
            api_url=labeler_api_url,
            api_key=labeler_api_key,
            model=labeler_model,
            auth_path=str(getattr(plugin_config, "personification_codex_auth_path", "") or ""),
            gemini_auth_mode=gemini_auth_mode,
        )
        if labeler is not None:
            candidates.append(ProviderResolution(provider=labeler, source="legacy_labeler"))

    style_api_type = str(getattr(plugin_config, "personification_style_api_type", "") or "")
    if _normalize_api_type(style_api_type) != PROVIDER_TYPE_REMOVED:
        style_values = (
            style_api_type,
            getattr(plugin_config, "personification_style_api_url", ""),
            getattr(plugin_config, "personification_style_api_key", ""),
            getattr(plugin_config, "personification_style_api_model", ""),
        )
    else:
        style_values = ()
    if _any_values(style_values):
        style = _build_provider(
            api_type=style_api_type,
            api_url=str(getattr(plugin_config, "personification_style_api_url", "") or ""),
            api_key=str(getattr(plugin_config, "personification_style_api_key", "") or ""),
            model=str(getattr(plugin_config, "personification_style_api_model", "") or ""),
            auth_path=str(getattr(plugin_config, "personification_codex_auth_path", "") or ""),
            gemini_auth_mode=gemini_auth_mode,
        )
        if style is not None:
            candidates.append(ProviderResolution(provider=style, source="legacy_style"))

    persona_api_type = str(getattr(plugin_config, "personification_persona_api_type", "") or "")
    if _normalize_api_type(persona_api_type) != PROVIDER_TYPE_REMOVED:
        persona_values = (
            persona_api_type,
            getattr(plugin_config, "personification_persona_api_url", ""),
            getattr(plugin_config, "personification_persona_api_key", ""),
            getattr(plugin_config, "personification_persona_api_model", ""),
        )
    else:
        persona_values = ()
    if _any_values(persona_values):
        persona = _build_provider(
            api_type=persona_api_type,
            api_url=str(getattr(plugin_config, "personification_persona_api_url", "") or ""),
            api_key=str(getattr(plugin_config, "personification_persona_api_key", "") or ""),
            model=str(getattr(plugin_config, "personification_persona_model", "") or ""),
            auth_path=str(getattr(plugin_config, "personification_codex_auth_path", "") or ""),
            gemini_auth_mode=gemini_auth_mode,
        )
        if persona is not None:
            candidates.append(ProviderResolution(provider=persona, source="legacy_persona"))

    compress_api_type = str(getattr(plugin_config, "personification_compress_api_type", "") or "")
    if _normalize_api_type(compress_api_type) != PROVIDER_TYPE_REMOVED:
        compress_values = (
            compress_api_type,
            getattr(plugin_config, "personification_compress_api_url", ""),
            getattr(plugin_config, "personification_compress_api_key", ""),
            getattr(plugin_config, "personification_compress_model", ""),
        )
    else:
        compress_values = ()
    if _any_values(compress_values):
        compress = _build_provider(
            api_type=compress_api_type,
            api_url=str(getattr(plugin_config, "personification_compress_api_url", "") or ""),
            api_key=str(getattr(plugin_config, "personification_compress_api_key", "") or ""),
            model=str(getattr(plugin_config, "personification_compress_model", "") or ""),
            auth_path=str(getattr(plugin_config, "personification_codex_auth_path", "") or ""),
            gemini_auth_mode=gemini_auth_mode,
        )
        if compress is not None:
            candidates.append(ProviderResolution(provider=compress, source="legacy_compress"))
    return candidates


def resolve_global_fallback_provider(
    plugin_config: Any,
    logger: Any = None,
    *,
    warn: bool = False,
) -> ProviderResolution | None:
    if not bool(getattr(plugin_config, "personification_fallback_enabled", True)):
        return None
    primary_provider = get_primary_provider_config(plugin_config, logger)
    explicit = _resolve_explicit_global_fallback(
        plugin_config,
        primary_provider=primary_provider,
    )
    if explicit is not None:
        return explicit

    candidates = _collect_legacy_global_fallback_candidates(
        plugin_config,
        primary_provider=primary_provider,
    )
    if not candidates:
        return None

    chosen = candidates[0]
    chosen_signature = _provider_signature(chosen.provider)
    ignored_sources = tuple(
        candidate.source
        for candidate in candidates[1:]
        if _provider_signature(candidate.provider) != chosen_signature
    )
    resolved = ProviderResolution(
        provider=chosen.provider,
        source=chosen.source,
        ignored_sources=ignored_sources,
    )
    if warn:
        _warn_once(
            logger,
            f"legacy-fallback:{resolved.source}:{chosen_signature}",
            "personification: deprecated dedicated AI configs now act only as global fallback aliases; "
            f"using {_describe_legacy_source(plugin_config, resolved.source, resolved.provider)}. "
            "Please migrate to personification_fallback_*.",
        )
        if ignored_sources:
            _warn_once(
                logger,
                f"legacy-fallback-ignored:{resolved.source}:{ignored_sources}",
                "personification: multiple deprecated fallback sources were configured; "
                f"using {resolved.source}, ignoring {', '.join(ignored_sources)}.",
            )
    return resolved


def resolve_video_fallback_provider(
    plugin_config: Any,
    logger: Any = None,
    *,
    warn: bool = False,
) -> ProviderResolution | None:
    if not bool(getattr(plugin_config, "personification_video_fallback_enabled", True)):
        return None
    raw_provider_value = str(
        getattr(plugin_config, "personification_video_fallback_provider", "") or ""
    )
    if _normalize_api_type(raw_provider_value) == PROVIDER_TYPE_REMOVED:
        # Never let a removed video route borrow a global fallback or read its
        # stale URL/key/auth path.
        return None
    raw_api_type = raw_provider_value.strip().lower().replace("-", "_")
    if raw_api_type in {"disabled", "off", "none"}:
        return None
    if raw_api_type in {"qwen", "qwen_omni", "dashscope_omni"}:
        api_key = str(
            getattr(plugin_config, "personification_video_fallback_api_key", "") or ""
        ).strip()
        if not api_key:
            return None
        return ProviderResolution(
            provider={
                "api_type": "qwen_omni",
                "api_url": str(
                    getattr(plugin_config, "personification_video_fallback_api_url", "") or ""
                ).strip(),
                "api_key": api_key,
                "model": str(
                    getattr(plugin_config, "personification_video_fallback_model", "") or ""
                ).strip()
                or "qwen3.5-omni-plus",
                "workspace_id": str(
                    getattr(
                        plugin_config,
                        "personification_video_fallback_workspace_id",
                        "",
                    )
                    or ""
                ).strip(),
                "auth_path": "",
                "gemini_auth_mode": "auto",
            },
            source="video_fallback",
        )
    global_fallback = resolve_global_fallback_provider(plugin_config, logger, warn=warn)
    base_provider = dict(global_fallback.provider) if global_fallback is not None else {}
    explicit_values = (
        getattr(plugin_config, "personification_video_fallback_provider", ""),
        getattr(plugin_config, "personification_video_fallback_api_url", ""),
        getattr(plugin_config, "personification_video_fallback_api_key", ""),
        getattr(plugin_config, "personification_video_fallback_model", ""),
        getattr(plugin_config, "personification_video_fallback_auth_path", ""),
    )
    if _any_values(explicit_values):
        provider = _build_provider(
            api_type=(
                ""
                if raw_api_type in {"", "auto"}
                else str(
                    getattr(plugin_config, "personification_video_fallback_provider", "") or ""
                )
            ),
            api_url=str(getattr(plugin_config, "personification_video_fallback_api_url", "") or ""),
            api_key=str(getattr(plugin_config, "personification_video_fallback_api_key", "") or ""),
            model=str(getattr(plugin_config, "personification_video_fallback_model", "") or ""),
            auth_path=str(getattr(plugin_config, "personification_video_fallback_auth_path", "") or ""),
            gemini_auth_mode=str(
                getattr(plugin_config, "personification_gemini_auth_mode", "auto") or "auto"
            ),
            inherit=base_provider,
        )
        if provider is None:
            return None
        return ProviderResolution(provider=provider, source="video_fallback")
    if global_fallback is None:
        return None
    return ProviderResolution(provider=dict(global_fallback.provider), source="global_fallback")


def format_provider_summary(provider: dict[str, Any] | None) -> str:
    return _provider_summary(provider)


def summarize_route_state(plugin_config: Any, logger: Any = None) -> dict[str, str]:
    providers = _get_primary_provider_list(plugin_config, logger)
    primary_summary = ", ".join(
        format_provider_summary(provider) for provider in providers
    ) or format_provider_summary(get_primary_provider_config(plugin_config, logger))
    global_fallback = resolve_global_fallback_provider(plugin_config, logger, warn=False)
    video_fallback = resolve_video_fallback_provider(plugin_config, logger, warn=False)
    return {
        "primary": primary_summary,
        "fallback": format_provider_summary(global_fallback.provider) if global_fallback is not None else "关闭/未配置",
        "fallback_source": global_fallback.source if global_fallback is not None else "",
        "fallback_ignored": ", ".join(global_fallback.ignored_sources) if global_fallback is not None else "",
        "video_fallback": format_provider_summary(video_fallback.provider) if video_fallback is not None else "关闭/未配置",
        "video_fallback_source": video_fallback.source if video_fallback is not None else "",
        "video_route_mode": str(
            getattr(plugin_config, "personification_video_route_mode", "auto") or "auto"
        ).strip(),
        "video_frame_preset": str(
            getattr(plugin_config, "personification_video_frame_preset", "balanced") or "balanced"
        ).strip(),
        "audio_transcription_provider": str(
            getattr(plugin_config, "personification_audio_transcription_provider", "auto") or "auto"
        ).strip(),
    }


class _ProviderConfigProxy:
    def __init__(
        self,
        original: Any,
        provider: dict[str, Any],
        *,
        thinking_mode_override: str = "",
        model_override: str = "",
    ) -> None:
        self._original = original
        self._provider = dict(provider or {})
        self._thinking_mode_override = str(thinking_mode_override or "").strip()
        self._model_override = str(model_override or "").strip()

    def __getattr__(self, name: str) -> Any:
        if name == "personification_api_type":
            return self._provider.get("api_type", "openai")
        if name == "personification_api_url":
            return self._provider.get("api_url", "")
        if name == "personification_api_key":
            return self._provider.get("api_key", "")
        if name == "personification_proxy":
            return self._provider.get("proxy", "")
        if name == "personification_gemini_auth_mode":
            return self._provider.get(
                "gemini_auth_mode",
                getattr(self._original, "personification_gemini_auth_mode", "auto"),
            )
        if name == "personification_provider_timeout":
            return self._provider.get("timeout", 200.0)
        if name == "personification_model":
            if self._model_override:
                return self._model_override
            return self._provider.get("model", "")
        if name == "personification_codex_auth_path":
            return self._provider.get("auth_path", "")
        if name == "personification_gemini_cli_auth_path":
            return self._provider.get("auth_path", "")
        if name == "personification_gemini_cli_project":
            return self._provider.get("project", "")
        if name == "personification_antigravity_cli_auth_path":
            return self._provider.get("auth_path", "")
        if name == "personification_antigravity_cli_project":
            return self._provider.get("project", "")
        if name == "personification_thinking_mode" and self._thinking_mode_override:
            return self._thinking_mode_override
        return getattr(self._original, name)


def _is_invalid_tool_response(response: ToolCallerResponse) -> bool:
    if response.vision_unavailable:
        return True
    if response.tool_calls:
        return False
    if str(response.content or "").strip():
        return False
    return True


class RoutedToolCaller:
    def __init__(
        self,
        *,
        primary_callers: list[ToolCaller],
        fallback_caller: ToolCaller | None,
        logger: Any,
        route_descriptors: list[dict[str, Any]] | None = None,
    ) -> None:
        self._primary_callers = list(primary_callers)
        self._fallback_caller = fallback_caller
        self._logger = logger
        self._caller_route_keys: dict[int, str] = {}
        self._caller_by_route_key: dict[str, ToolCaller] = {}
        self._caller_route_descriptors: dict[int, dict[str, Any]] = {}
        self._caller_capability_keys: dict[int, RouteKey] = {}
        self._caller_schema_profiles_enabled: dict[int, bool] = {}
        descriptors = list(route_descriptors or [])
        for index, caller in enumerate([*self._primary_callers, *([self._fallback_caller] if self._fallback_caller else [])]):
            key = f"{index}:{type(caller).__name__}"
            self._caller_route_keys[id(caller)] = key
            self._caller_by_route_key[key] = caller
            source = descriptors[index] if index < len(descriptors) else {}
            self._caller_schema_profiles_enabled[id(caller)] = bool(source)
            capability_key = RouteKey.from_config(
                provider=source.get("name") or f"route-{index + 1}",
                api_type=source.get("api_type") or "unknown",
                api_url=source.get("api_url") or "",
                model=source.get("model") or "",
                media_protocol=source.get("media_protocol") or "auto",
            )
            self._caller_capability_keys[id(caller)] = capability_key
            DEFAULT_ROUTE_CAPABILITY_REGISTRY.bind_route(key, capability_key)
            self._caller_route_descriptors[id(caller)] = {
                "provider": str(source.get("name") or f"route-{index + 1}")[:80],
                "api_type": str(source.get("api_type") or "")[:48],
                "model": str(source.get("model") or "")[:120],
                "provider_id": str(source.get("provider_id") or "")[:128],
                "usage_route_id": stable_provider_id(source) if source else "",
                "purpose": str(source.get("route_purpose") or "main")[:32],
                "auth_mode": str(source.get("gemini_auth_mode") or "")[:48],
                "caller": type(caller).__name__[:80],
                "route_fingerprint": capability_key.fingerprint,
                # The full values originate in an api_pool descriptor.  They
                # are numeric limits, not secrets, and are consumed locally
                # just before every wire request (including loop/review calls).
                "context_window_tokens": source.get("context_window_tokens", 0),
                "max_input_tokens": source.get("max_input_tokens", 0),
                "max_output_tokens": source.get("max_output_tokens", 0),
                "input_token_limit": source.get("input_token_limit", 0),
                "context_budget_enabled": source.get("context_budget_enabled", True),
                "context_input_ratio": source.get("context_input_ratio", 0.80),
                "context_safety_margin_ratio": source.get("context_safety_margin_ratio", 0.05),
            }

    def _route_attempt(
        self,
        caller: ToolCaller,
        exc: BaseException,
        *,
        request_shape: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        status_code, code, retryable, concrete_model, next_model, auth_mode, request_count = (
            _exception_route_metadata(exc)
        )
        descriptor = self._caller_route_descriptors.get(id(caller), {"caller": type(caller).__name__[:80]})
        shape = dict(request_shape or {})
        if isinstance(exc, ContextBudgetExceeded):
            shape.update(exc.budget_detail)
        schema_rejection = classify_schema_rejection(exc)
        upstream = safe_upstream_diagnostics(exc)
        wire_tools_count = _exception_wire_tools_count(exc)
        if wire_tools_count is None:
            wire_tools_count = max(0, int(shape.get("tools_count") or 0))
        return {
            **descriptor,
            **shape,
            "wire_tools_count": wire_tools_count,
            "concrete_model": concrete_model,
            "next_model": next_model,
            "auth_mode": auth_mode or str(descriptor.get("auth_mode") or "")[:48],
            "request_count": request_count,
            "status_code": status_code,
            "code": code,
            "retryable": retryable,
            "exception_type": type(exc).__name__[:80],
            "schema_rejection_code": schema_rejection.reason_code,
            "schema_rejection_field": schema_rejection.field_path,
            **upstream,
        }

    def _prepare_route_tools(
        self,
        caller: ToolCaller,
        tools: list[dict],
        messages: list[dict],
        use_builtin_search: bool,
    ) -> tuple[list[dict], dict[str, Any]]:
        started_at = time.monotonic()
        descriptor = self._caller_route_descriptors.get(id(caller), {})
        diagnostics: dict[str, Any] = {}
        shape: dict[str, Any] = {}
        wire_tools: list[dict] = []
        status = "ok"
        error_code = ""
        try:
            if not self._caller_schema_profiles_enabled.get(id(caller), False):
                wire_tools = list(tools or [])
                shape = _safe_request_shape(messages, wire_tools, use_builtin_search)
            else:
                prepared = prepare_tools_for_provider(
                    tools,
                    provider=descriptor.get("provider", ""),
                    api_type=descriptor.get("api_type", ""),
                    model=descriptor.get("model", ""),
                    route_fingerprint=descriptor.get("route_fingerprint", ""),
                )
                diagnostics = prepared.diagnostics.to_safe_dict()
                wire_tools = list(prepared.tools)
                shape = _safe_request_shape(messages, wire_tools, use_builtin_search)
                shape.update(
                    {
                        "input_tools_count": diagnostics["input_tool_count"],
                        "schema_chars": diagnostics["schema_chars"],
                        "schema_bytes": diagnostics["schema_bytes"],
                        "schema_profile": diagnostics["profile"],
                        "schema_excluded_count": diagnostics["excluded_count"],
                        "schema_excluded": diagnostics["excluded_tools"],
                        "schema_downgraded": diagnostics["downgraded_tools"],
                    }
                )
                if diagnostics["excluded_count"]:
                    status = "warn"
        except asyncio.CancelledError:
            status = "warn"
            error_code = "provider_cancelled"
            raise
        except Exception:
            status = "error"
            error_code = "schema_prepare_failed"
            raise
        finally:
            self._record_schema_prepare(
                descriptor,
                shape=shape,
                status=status,
                error_code=error_code,
                elapsed_ms=max(0, int((time.monotonic() - started_at) * 1000)),
            )
        return wire_tools, shape

    @staticmethod
    def _record_schema_prepare(
        descriptor: dict[str, Any],
        *,
        shape: dict[str, Any],
        status: str,
        error_code: str,
        elapsed_ms: int,
    ) -> None:
        try:
            from .reply_turn_trace import record_stage

            record_stage(
                key="provider_schema_prepare",
                label="Provider 请求 Schema 准备",
                status=status,
                detail=(
                    f"provider={descriptor.get('provider', '-')} api={descriptor.get('api_type', '-')} "
                    f"model={descriptor.get('model', '-')} purpose={current_llm_context().get('purpose') or descriptor.get('purpose', 'main')} route={descriptor.get('route_fingerprint', '-')} "
                    f"tools={shape.get('tools_count', 0)}/{shape.get('input_tools_count', shape.get('tools_count', 0))} "
                    f"schema={shape.get('tool_schema_hash', '-')} "
                    f"excluded={shape.get('schema_excluded_count', 0)} "
                    f"status={status} code={error_code or 'schema_prepare_complete'}"
                ),
                hint="完整参数、工具结果和凭据不会写入追踪。",
                elapsed_ms=elapsed_ms,
            )
        except Exception:
            pass

    @staticmethod
    def _shape_for_call(
        request_shape: dict[str, Any],
        messages: list[dict],
        wire_tools: list[dict],
        use_builtin_search: bool,
    ) -> dict[str, Any]:
        shape = dict(request_shape)
        shape.update(_safe_request_shape(messages, wire_tools, use_builtin_search))
        return shape

    def _record_provider_request(
        self,
        caller: ToolCaller,
        *,
        request_shape: dict[str, Any],
        elapsed_ms: int,
        response: ToolCallerResponse | None = None,
        error: BaseException | None = None,
        cancelled: bool = False,
        reframe: bool = False,
    ) -> None:
        """Emit one content-free trace event for a real Provider request."""

        # Record each completed wire attempt, including rejected responses,
        # before retry/fallback decisions can discard its reported usage.
        if response is not None:
            try:
                from .token_ledger import record_response_usage

                usage_route = self._caller_route_descriptors.get(id(caller), {})
                response.usage_route_id = str(usage_route.get("usage_route_id") or "")
                response.usage_provider = str(usage_route.get("api_type") or "")
                record_response_usage(
                    response,
                    model_fallback=str(usage_route.get("model") or ""),
                    route_id=response.usage_route_id,
                    provider=response.usage_provider,
                )
            except (OSError, ValueError) as exc:
                logging.getLogger(__name__).warning(
                    "[provider] usage projection failed error_type=%s", type(exc).__name__,
                )

        try:
            descriptor = self._caller_route_descriptors.get(
                id(caller), {"caller": type(caller).__name__[:80]}
            )
            shape = dict(request_shape)
            calibration = record_usage_calibration(
                route_key=descriptor.get("route_fingerprint") or descriptor.get("provider"),
                estimated_input_tokens=int(shape.get("estimated_input_tokens") or 0),
                usage=getattr(response, "usage", None) if response is not None else None,
            )
            if cancelled:
                status = "warn"
                code = "provider_cancelled"
                status_code = 0
                wire_tools_count = max(0, int(shape.get("tools_count") or 0))
                exception_type = ""
                schema_rejection_code = ""
            elif error is not None:
                attempt = self._route_attempt(caller, error, request_shape=shape)
                status = "error"
                code = str(attempt.get("code") or "provider_call_failed")
                status_code = max(0, int(attempt.get("status_code") or 0))
                wire_tools_count = max(0, int(attempt.get("wire_tools_count") or 0))
                exception_type = _route_trace_atom(attempt.get("exception_type"), limit=80)
                schema_rejection_code = _route_trace_atom(
                    attempt.get("schema_rejection_code"), limit=64
                )
            else:
                if bool(getattr(response, "vision_unavailable", False)):
                    status = "warn"
                    code = "provider_vision_unavailable"
                elif detect_route_safety_issue(response):
                    status = "warn"
                    code = "provider_safety_block"
                elif _is_invalid_tool_response(response):
                    status = "warn"
                    code = "provider_invalid_response"
                else:
                    status = "ok"
                    code = "provider_success"
                status_code = 0
                wire_tools_count = _response_wire_tools_count(
                    response, max(0, int(shape.get("tools_count") or 0))
                )
                exception_type = ""
                schema_rejection_code = ""
            from .reply_turn_trace import record_stage

            record_stage(
                key="provider_request",
                label="Provider 请求",
                status=status,
                detail=(
                    f"provider={descriptor.get('provider', '-')} api={descriptor.get('api_type', '-')} "
                    f"model={descriptor.get('model', '-')} purpose={current_llm_context().get('purpose') or descriptor.get('purpose', 'main')} route={descriptor.get('route_fingerprint', '-')} "
                    f"phase={'safety_reframe' if reframe else 'initial'} status={status} code={code} "
                    f"http={status_code} request_kind={shape.get('request_kind', 'text')} "
                    f"messages={max(0, int(shape.get('message_count') or 0))} "
                    f"prompt_chars={max(0, int(shape.get('prompt_chars') or 0))} "
                    f"tools={max(0, int(shape.get('tools_count') or 0))} wire_tools={wire_tools_count} "
                    f"schema={shape.get('tool_schema_hash', '-')} "
                    f"image_count={max(0, int(shape.get('image_count') or 0))} "
                    f"multimodal={shape.get('multimodal_types') or 'none'} "
                    f"multimodal_counts={shape.get('multimodal_type_counts') or 'none'} "
                    f"builtin_search={str(bool(shape.get('builtin_search'))).lower()} "
                    f"context_estimate={max(0, int(shape.get('estimated_input_tokens') or 0))}/"
                    f"{max(0, int(shape.get('input_token_limit') or 0))} "
                    f"context_source={shape.get('budget_source') or 'unavailable'} "
                    f"failure_phase={shape.get('failure_phase') or 'none'} "
                    f"context_calibration={calibration.get('usage_calibration', 'unavailable')}"
                    + (
                        f" exception_type={exception_type} schema_rejection={schema_rejection_code}"
                        if error is not None
                        else ""
                    )
                ),
                hint="仅记录安全路由描述、枚举与计数；不记录正文、媒体引用、URL、Base64 或凭据。",
                elapsed_ms=max(0, int(elapsed_ms)),
            )
        except Exception:
            pass

    async def _call_provider_with_trace(
        self,
        caller: ToolCaller,
        messages: list[dict],
        wire_tools: list[dict],
        use_builtin_search: bool,
        request_shape: dict[str, Any],
        *,
        reframe: bool = False,
    ) -> ToolCallerResponse:
        started_at = time.monotonic()
        from .generation_fence import assert_current_generation
        from .llm_context import assert_llm_sources_current
        assert_current_generation()
        assert_llm_sources_current()
        response: ToolCallerResponse | None = None
        error: BaseException | None = None
        cancelled = False
        usage_descriptor = self._caller_route_descriptors.get(id(caller), {})
        wire_retry_token = set_wire_retry_disabled(
            usage_route_id=str(usage_descriptor.get("usage_route_id") or ""),
            usage_provider=str(usage_descriptor.get("api_type") or ""),
        )
        output_limit_token = None
        try:
            descriptor = self._caller_route_descriptors.get(id(caller), {})
            if descriptor.get("context_budget_enabled", True) is not False:
                budget_route = dict(descriptor)
                budget_route["_context_estimate_multiplier"] = route_estimation_multiplier(
                    descriptor.get("route_fingerprint") or descriptor.get("provider")
                )
                budget = ContextBudget.from_route(budget_route)
                bounded_messages, budget_detail = fit_request_to_budget(messages, wire_tools, budget)
                categories = request_token_categories(
                    bounded_messages, wire_tools, multiplier=budget.estimation_multiplier
                )
                budget_detail.update(categories)
                budget_detail["output_reserve_tokens"] = budget.max_output_tokens
                budget_detail["thinking_reserve_tokens"] = budget.thinking_reserve_tokens
                budget_detail["pre_trim_message_count"] = len(messages)
                budget_detail["post_trim_message_count"] = len(bounded_messages)
                native = await self._optional_native_token_count(caller, bounded_messages, wire_tools)
                budget_detail.update(native)
                request_shape = dict(request_shape)
                request_shape.update(budget_detail)
                self._record_context_budget_stage(descriptor, budget_detail)
            else:
                bounded_messages = messages
            from .llm_context import set_llm_output_limit
            output_limit_token = set_llm_output_limit(
                budget.max_output_tokens if descriptor.get("context_budget_enabled", True) is not False
                else max(1, int(descriptor.get("max_output_tokens") or 32_768))
            )
            assert_current_generation()
            assert_llm_sources_current()
            response = await caller.chat_with_tools(
                self._strip_route_markers(bounded_messages),
                wire_tools,
                use_builtin_search,
            )
            assert_current_generation()
            assert_llm_sources_current()
            return response
        except asyncio.CancelledError:
            cancelled = True
            raise
        except ContextBudgetExceeded as exc:
            error = exc
            detail = dict(exc.budget_detail)
            # Invalid reserve configurations fail before a ContextBudget exists.
            detail.setdefault("estimated_input_tokens", estimate_request_tokens(messages, wire_tools))
            detail.setdefault("token_count_source", "estimate")
            request_shape = {**request_shape, **detail}
            self._record_context_budget_stage(usage_descriptor, detail)
            raise
        except BaseException as exc:
            error = exc
            raise
        finally:
            if output_limit_token is not None:
                reset_llm_context(output_limit_token)
            reset_llm_context(wire_retry_token)
            try:
                self._record_provider_request(
                    caller,
                    request_shape=request_shape,
                    elapsed_ms=max(0, int((time.monotonic() - started_at) * 1000)),
                    response=response,
                    error=error,
                    cancelled=cancelled,
                    reframe=reframe,
                )
            except Exception as diagnostic_error:
                if error is None and not cancelled:
                    raise
                logging.getLogger(__name__).warning(
                    "[provider] diagnostic failed after request error_type=%s",
                    type(diagnostic_error).__name__,
                )

    async def _optional_native_token_count(
        self,
        caller: ToolCaller,
        messages: list[dict],
        tools: list[dict],
    ) -> dict[str, Any]:
        """Use a caller's explicit counter when available; never emulate one."""
        counter = getattr(caller, "count_tokens", None)
        if not callable(counter):
            return {"token_count_source": "estimate"}
        from .call_compat import select_call_shape
        args, kwargs = select_call_shape(counter, [
            ((), {"messages": messages, "tools": tools}),
            ((messages, tools), {}),
        ])
        from .llm_context import assert_llm_sources_current
        assert_llm_sources_current()
        try:
            value = counter(*args, **kwargs)
            if inspect.isawaitable(value):
                value = await value
            assert_llm_sources_current()
        except Exception as exc:
            if not _is_provider_failure(exc):
                raise
            _warn_native_count_failure(exc)
            return {"token_count_source": "estimate"}
        try:
            if isinstance(value, Mapping):
                value = value.get("total_tokens", value.get("input_tokens", value.get("prompt_tokens", 0)))
            count = max(0, int(value or 0))
        except (TypeError, ValueError, OverflowError) as exc:
            _warn_native_count_failure(exc)
            return {"token_count_source": "estimate"}
        return {"token_count_source": "native" if count else "estimate", "native_input_tokens": count}

    @staticmethod
    def _record_context_budget_stage(descriptor: dict[str, Any], detail: dict[str, Any]) -> None:
        try:
            from .reply_turn_trace import current_trace_id, record_stage
            if not current_trace_id():
                return
            allowed = {
                "budget_source", "token_count_source", "estimated_input_tokens", "original_estimated_input_tokens",
                "native_input_tokens", "input_token_limit", "context_window_tokens", "system_tokens",
                "history_tokens", "memory_tokens", "tools_tokens", "media_tokens", "output_reserve_tokens",
                "thinking_reserve_tokens", "pre_trim_message_count", "post_trim_message_count",
                "failure_phase",
            }
            payload = {name: detail[name] for name in allowed if name in detail}
            exceeded = detail.get("status") == "exceeded"
            payload.update({"status": "exceeded" if exceeded else "fitted", "diagnostic_code": "provider_context_budget_exceeded" if exceeded else "context_budget_fitted"})
            record_stage(
                key="context_budget", label="上下文预算", status="error" if exceeded else "info",
                detail=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                hint="仅记录 Token 计数和安全路由状态，不记录提示词、媒体或工具参数。",
                elapsed_ms=0,
            )
        except Exception:
            pass

    async def _call_provider_with_retry(
        self,
        caller: ToolCaller,
        messages: list[dict],
        wire_tools: list[dict],
        use_builtin_search: bool,
        request_shape: dict[str, Any],
        *,
        reframe: bool = False,
    ) -> ToolCallerResponse:
        """Retry one provider request only; never rerun tools or change route."""
        deadline = current_llm_context().get("deadline_monotonic")
        last_error: Exception | None = None
        max_attempts = 1 if use_single_attempt_retry_policy() else LLM_MAX_WIRE_ATTEMPTS
        budget_token = set_wire_budget(max_attempts)
        try:
            return await self._call_provider_retry_loop(
                caller, messages, wire_tools, use_builtin_search, request_shape,
                deadline=deadline, max_attempts=max_attempts, reframe=reframe,
            )
        finally:
            reset_llm_context(budget_token)

    async def _call_provider_retry_loop(
        self, caller: ToolCaller, messages: list[dict], wire_tools: list[dict],
        use_builtin_search: bool, request_shape: dict[str, Any], *,
        deadline: float | None, max_attempts: int, reframe: bool,
    ) -> ToolCallerResponse:
        last_error: Exception | None = None
        for attempt in range(max_attempts):  # first request plus three transient retries
            if wire_budget_remaining() == 0 and last_error is not None:
                raise last_error
            try:
                remaining: float | None = None
                if deadline is not None:
                    try:
                        remaining = float(deadline) - time.monotonic()
                    except (TypeError, ValueError):
                        remaining = 0.0
                    if remaining <= 0:
                        timeout_error = TimeoutError("provider request deadline exhausted")
                        timeout_error.code = "provider_timeout"
                        timeout_error.retryable = True
                        timeout_error._personification_deadline_exhausted = True
                        raise timeout_error
                request = self._call_provider_with_trace(
                    caller, messages, wire_tools, use_builtin_search, request_shape, reframe=reframe
                )
                if remaining is not None:
                    try:
                        return await asyncio.wait_for(request, timeout=remaining)
                    except asyncio.TimeoutError as exc:
                        if time.monotonic() < float(deadline):
                            # The provider itself raised TimeoutError before
                            # our absolute budget ended.  It remains a normal
                            # transient failure and may consume a retry.
                            raise
                        # ``wait_for`` has cancelled the underlying request;
                        # this deadline, unlike a provider's own timeout, may
                        # not be retried with a fresh window.
                        exc.code = "provider_timeout"
                        exc.retryable = True
                        exc._personification_deadline_exhausted = True
                        raise
                return await request
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not _is_provider_failure(exc):
                    raise
                last_error = exc
                _status, _code, retryable, *_rest = _exception_route_metadata(exc)
                if getattr(exc, "_personification_deadline_exhausted", False):
                    # This is the shared turn deadline, not a provider-side
                    # timeout eligible for another fresh budget window.
                    raise
                if not retryable:
                    raise
                if attempt >= max_attempts - 1:
                    raise
                if wire_budget_remaining() == 0:
                    raise
                delay = float(2 ** attempt)
                if deadline is not None:
                    try:
                        remaining = float(deadline) - time.monotonic()
                    except (TypeError, ValueError):
                        remaining = 0.0
                    if remaining <= 0:
                        raise
                    # Sleeping up to the deadline is permissible, but never
                    # start a new request after it.  The next loop performs
                    # the authoritative remaining-budget check.
                    delay = min(delay, remaining)
                await asyncio.sleep(delay)
        assert last_error is not None
        raise last_error

    def _record_route_success(
        self,
        caller: ToolCaller,
        *,
        tools_declared: bool,
        builtin_search: bool,
    ) -> None:
        route_key = self._caller_capability_keys.get(id(caller))
        if route_key is None:
            return
        if tools_declared:
            DEFAULT_ROUTE_CAPABILITY_REGISTRY.record_runtime_success(
                route_key,
                "function_call",
                detail_code="runtime_tool_schema_accepted",
            )
        if builtin_search:
            DEFAULT_ROUTE_CAPABILITY_REGISTRY.record_runtime_success(
                route_key,
                "native_web_search",
                detail_code="runtime_native_search_succeeded",
            )

    def _caller_from_tool_result_markers(self, messages: list[dict]) -> ToolCaller | None:
        for message in reversed(list(messages or [])):
            if not isinstance(message, dict):
                continue
            route_key = str(message.get("_personification_routed_caller", "") or "").strip()
            if route_key:
                caller = self._caller_by_route_key.get(route_key)
                if caller is not None:
                    return caller
        return None

    def _caller_from_response(self, response: ToolCallerResponse) -> ToolCaller | None:
        route_key = str(getattr(response, "route_key", "") or "").strip()
        if route_key:
            caller = self._caller_by_route_key.get(route_key)
            if caller is not None:
                return caller
        return None

    @staticmethod
    def _strip_route_markers(messages: list[dict]) -> list[dict]:
        cleaned: list[dict] = []
        changed = False
        for message in list(messages or []):
            if isinstance(message, dict) and (
                "_personification_routed_caller" in message
                or "_personification_untrusted" in message
            ):
                cloned = dict(message)
                cloned.pop("_personification_routed_caller", None)
                cloned.pop("_personification_untrusted", None)
                cleaned.append(cloned)
                changed = True
            else:
                cleaned.append(message)
        return cleaned if changed else messages

    async def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        use_builtin_search: bool,
    ) -> ToolCallerResponse:
        from .generation_fence import assert_current_generation
        assert_current_generation()
        source = getattr(self, "_dynamic_source_config", None)
        if source is not None:
            from .generation_fence import active_config, generation_route_cache
            config = active_config(source)
            options = self._dynamic_build_options
            cache = generation_route_cache()
            selected = cache.get(id(self)) if cache is not None else None
            if selected is None:
                selected = build_routed_tool_caller(config, self._logger, **options, _dynamic=False)
                if cache is not None:
                    cache[id(self)] = selected
            response = await selected.chat_with_tools(messages, tools, use_builtin_search)
            # Tool-result rendering must use the same provider/protocol that
            # produced this response, even when a new turn changes its model.
            response._routed_origin = selected
            return response
        last_error: Exception | None = None
        route_attempts: list[dict[str, Any]] = []
        saw_vision_unavailable = False
        pinned_caller = self._caller_from_tool_result_markers(messages)
        if pinned_caller is not None:
            call_chain = [pinned_caller]
        else:
            # A route which already succeeded in this turn's ContextVar is
            # preferred for later review/quality calls, but not persisted on
            # the shared RoutedToolCaller across unrelated turns.  Tool-result
            # markers above remain stricter and never permit route fallback.
            scoped = self._caller_by_route_key.get(successful_route_key())
            primary = list(self._primary_callers)
            call_chain = ([scoped] if scoped is not None else []) + [item for item in primary if item is not scoped]
            if self._fallback_caller is not None:
                if self._fallback_caller is not scoped:
                    call_chain.append(self._fallback_caller)
        for caller in call_chain:
            wire_tools, request_shape = self._prepare_route_tools(
                caller,
                tools,
                messages,
                use_builtin_search,
            )
            try:
                response = await self._call_provider_with_retry(
                    caller,
                    messages,
                    wire_tools,
                    use_builtin_search,
                    self._shape_for_call(request_shape, messages, wire_tools, use_builtin_search),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not _is_provider_failure(exc):
                    raise
                last_error = exc
                route_attempts.append(self._route_attempt(caller, exc, request_shape=request_shape))
                continue
            _response_wire_tools_count(response, len(wire_tools))
            safety_issue = detect_route_safety_issue(response)
            if safety_issue:
                if use_single_attempt_retry_policy():
                    last_error = RuntimeError("provider safety block")
                    last_error.code = "provider_safety_block"
                    _attach_response_wire_tools_count(last_error, response, len(wire_tools))
                    route_attempts.append(self._route_attempt(caller, last_error, request_shape=request_shape))
                    continue
                reframe_messages = build_safe_reframe_messages(messages)
                reframe_shape = self._shape_for_call(
                    request_shape,
                    reframe_messages,
                    wire_tools,
                    use_builtin_search,
                )
                try:
                    response = await self._call_provider_with_retry(
                        caller,
                        reframe_messages,
                        wire_tools,
                        use_builtin_search,
                        reframe_shape,
                        reframe=True,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not _is_provider_failure(exc):
                        raise
                    last_error = exc
                    route_attempts.append(self._route_attempt(caller, exc, request_shape=reframe_shape))
                    continue
                _response_wire_tools_count(response, len(wire_tools))
                if detect_route_safety_issue(response):
                    last_error = RuntimeError("provider safety block")
                    last_error.code = "provider_safety_block"
                    _attach_response_wire_tools_count(last_error, response, len(wire_tools))
                    route_attempts.append(self._route_attempt(caller, last_error, request_shape=request_shape))
                    continue
            if response.vision_unavailable:
                saw_vision_unavailable = True
                continue
            if _is_invalid_tool_response(response):
                last_error = RuntimeError("provider returned an empty or invalid response")
                last_error.code = "provider_invalid_response"
                last_error.retryable = True
                _attach_response_wire_tools_count(last_error, response, len(wire_tools))
                route_attempts.append(self._route_attempt(caller, last_error, request_shape=request_shape))
                continue
            try:
                response.route_key = str(self._caller_route_keys.get(id(caller), "") or "")
            except Exception:
                pass
            remember_successful_route(str(getattr(response, "route_key", "") or self._caller_route_keys.get(id(caller), "")))
            self._record_route_success(
                caller,
                tools_declared=bool(wire_tools),
                builtin_search=bool(use_builtin_search),
            )
            return response
        if saw_vision_unavailable:
            return _tool_caller_response_cls()(
                finish_reason="stop",
                content="",
                tool_calls=[],
                raw=None,
                vision_unavailable=True,
            )
        if route_attempts:
            raise RoutedToolCallerError(route_attempts) from last_error
        raise RoutedToolCallerError([
            {
                **_safe_request_shape(messages, tools, use_builtin_search),
                "provider": "routed",
                "api_type": "",
                "model": "",
                "auth_mode": "",
                "request_count": 1,
                "status_code": 0,
                "code": "provider_caller_unavailable",
                "retryable": False,
                "exception_type": "",
            }
        ])

    def build_tool_result_message(
        self,
        tool_call_id: str,
        tool_name: str,
        result: str,
    ) -> dict:
        del tool_call_id, tool_name, result
        raise RuntimeError("routed tool results require the originating response")

    def build_assistant_tool_calls_message(self, response: ToolCallerResponse) -> dict[str, Any]:
        origin = getattr(response, "_routed_origin", None)
        if origin is not None and origin is not self:
            return origin.build_assistant_tool_calls_message(response)
        caller = self._caller_from_response(response)
        if caller is None:
            raise RuntimeError("no routed tool caller available")
        builder = getattr(caller, "build_assistant_tool_calls_message", None)
        if callable(builder):
            return builder(response)
        return _tool_caller_impl().build_assistant_tool_calls_message(response)

    def build_tool_result_messages(
        self,
        response: ToolCallerResponse,
        results: list[tuple[Any, str]],
    ) -> list[dict[str, Any]]:
        origin = getattr(response, "_routed_origin", None)
        if origin is not None and origin is not self:
            return origin.build_tool_result_messages(response, results)
        caller = self._caller_from_response(response)
        if caller is None:
            raise RuntimeError("no routed tool caller available")
        builder = getattr(caller, "build_tool_result_messages", None)
        if callable(builder):
            messages = list(builder(response, results) or [])
        else:
            messages = _tool_caller_impl().build_tool_result_messages(caller, response, results)
        route_key = self._caller_route_keys.get(id(caller), "")
        routed_messages: list[dict[str, Any]] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            cloned = dict(message)
            if route_key:
                cloned["_personification_routed_caller"] = route_key
            routed_messages.append(cloned)
        return routed_messages

    def build_synthetic_tool_evidence_message(
        self,
        response: ToolCallerResponse | None,
        tool_name: str,
        tool_args: dict[str, Any],
        result: str,
    ) -> dict[str, Any]:
        origin = getattr(response, "_routed_origin", None)
        if origin is not None and origin is not self:
            return origin.build_synthetic_tool_evidence_message(response, tool_name, tool_args, result)
        message = _tool_caller_impl().build_synthetic_tool_evidence_message(
            tool_name,
            tool_args,
            result,
        )
        route_key = str(getattr(response, "route_key", "") or "").strip() if response is not None else ""
        if route_key and route_key in self._caller_by_route_key:
            message["_personification_routed_caller"] = route_key
        return message


def build_routed_tool_caller(
    plugin_config: Any,
    logger: Any,
    *,
    thinking_mode_override: str = "",
    model_override: str = "",
    purpose: str = "main",
    _dynamic: bool = True,
) -> ToolCaller:
    from .generation_fence import active_config
    from .provider_router import get_configured_api_providers
    source_config = plugin_config
    build_options = {"purpose": purpose, "thinking_mode_override": thinking_mode_override,
                     "model_override": model_override}
    plugin_config = active_config(plugin_config)
    if purpose == "lite" and bool(getattr(plugin_config, "personification_strict_main_model", False)):
        purpose = "main"
        model_override = ""
    if normalize_purpose_bindings(getattr(plugin_config, "personification_model_purpose_bindings", {})).get(purpose):
        model_override = ""
    providers = (get_configured_api_providers(plugin_config, logger, purpose=purpose)
                 if purpose != "main" else _get_primary_provider_list(plugin_config, logger))
    if not providers and normalize_purpose_bindings(getattr(plugin_config, "personification_model_purpose_bindings", {})).get(purpose):
        raise ValueError("model_purpose_binding_unavailable")
    primary_callers = [
        _build_tool_caller(
            _ProviderConfigProxy(
                plugin_config,
                provider,
                thinking_mode_override=thinking_mode_override,
                model_override=model_override,
            )
        )
        for provider in providers
    ]
    fallback_resolution = resolve_global_fallback_provider(plugin_config, logger, warn=True)
    fallback_caller = None
    route_descriptors = list(providers)
    if fallback_resolution is not None:
        fallback_signature = _provider_signature(fallback_resolution.provider)
        primary_signatures = {_provider_signature(provider) for provider in providers}
        if fallback_signature not in primary_signatures:
            fallback_caller = _build_tool_caller(
                _ProviderConfigProxy(
                    plugin_config,
                    fallback_resolution.provider,
                    thinking_mode_override=thinking_mode_override,
                    model_override=model_override,
                )
            )
            route_descriptors.append(fallback_resolution.provider)
    if not primary_callers and fallback_caller is None:
        legacy_caller = _build_tool_caller(plugin_config)
        result = RoutedToolCaller(
            primary_callers=[legacy_caller],
            fallback_caller=None,
            logger=logger,
            route_descriptors=[get_primary_provider_config(plugin_config, logger)],
        )
    else:
        result = RoutedToolCaller(
            primary_callers=primary_callers,
            fallback_caller=fallback_caller,
            logger=logger,
            route_descriptors=route_descriptors,
        )
    if _dynamic:
        result._dynamic_source_config = source_config
        result._dynamic_build_options = build_options
    return result


def build_fallback_vision_caller(
    plugin_config: Any,
    logger: Any = None,
    *,
    warn: bool = False,
    model_override: str = "",
    purpose: str = "vision",
) -> Any:
    # This caller is also consumed directly by legacy/image tools.  Resolve
    # the configured visual purpose here rather than only in the newer
    # primary-route path.  The generation snapshot freezes it for an active
    # supplement/retry chain.
    from .generation_fence import active_config
    from .provider_catalog import normalize_purpose_bindings
    from .provider_router import get_configured_api_providers

    config = active_config(plugin_config)
    normalized_purpose = str(purpose or "vision").strip().lower() or "vision"
    bindings = normalize_purpose_bindings(
        getattr(config, "personification_model_purpose_bindings", {}) or {}
    )
    explicit_binding = bindings.get(normalized_purpose)
    if explicit_binding:
        providers = get_configured_api_providers(config, logger, purpose=normalized_purpose)
        # get_configured_api_providers returns [] for an unavailable explicit
        # pair.  Do not fall back across suppliers in that case.
        if not providers:
            return None
        resolution = ProviderResolution(provider=dict(providers[0]), source=f"catalog_{normalized_purpose}")
        model_override = ""
    else:
        resolution = resolve_global_fallback_provider(config, logger, warn=warn)
        if resolution is None:
            return None

    class _FallbackVisionConfig:
        def __init__(self, original: Any, provider: dict[str, Any]) -> None:
            self._original = original
            self._provider = dict(provider or {})
            self._model_override = str(model_override or "").strip()

        def __getattr__(self, name: str) -> Any:
            if name == "personification_proxy":
                return self._provider.get("proxy", "")
            if name == "personification_provider_timeout":
                return self._provider.get("timeout", 200)
            if name == "personification_labeler_api_type":
                return self._provider.get("api_type", "openai")
            if name == "personification_labeler_api_url":
                return self._provider.get("api_url", "")
            if name == "personification_labeler_api_key":
                return self._provider.get("api_key", "")
            if name == "personification_labeler_model":
                if self._model_override:
                    return self._model_override
                return self._provider.get("model", "")
            if name == "personification_api_type":
                return self._provider.get("api_type", "openai")
            if name == "personification_api_url":
                return self._provider.get("api_url", "")
            if name == "personification_api_key":
                return self._provider.get("api_key", "")
            if name == "personification_model":
                return self._provider.get("model", "")
            if name == "personification_gemini_auth_mode":
                return self._provider.get("gemini_auth_mode", "auto")
            if name == "personification_codex_auth_path":
                return self._provider.get("auth_path", "")
            if name == "personification_vision_fallback_enabled":
                return False
            return getattr(self._original, name)

    return _build_vision_caller(_FallbackVisionConfig(config, resolution.provider))


__all__ = [
    "ProviderResolution",
    "RoutedToolCaller",
    "build_fallback_vision_caller",
    "build_routed_tool_caller",
    "format_provider_summary",
    "get_primary_provider_config",
    "resolve_global_fallback_provider",
    "resolve_video_fallback_provider",
    "summarize_provider_route_attempts",
    "summarize_route_state",
]
