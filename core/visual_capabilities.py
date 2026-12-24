from __future__ import annotations

import asyncio
import math
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from .provider_types import PROVIDER_TYPE_REMOVED, is_removed_provider_type, normalize_removed_provider_type

VISUAL_ROUTE_REPLY_PLAIN = "reply_plain"
VISUAL_ROUTE_REPLY_YAML = "reply_yaml"
VISUAL_ROUTE_AGENT = "agent"
VISUAL_ROUTE_VISION = "vision"

_VISION_ERROR_HINTS = (
    "unsupported image",
    "image input not supported",
    "invalid image_url",
    "content type image_url",
    "vision not supported",
    "multimodal not supported",
    "image input",
    "input_image",
)
_PROBE_IMAGE_DATA_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAACgAAAAoCAIAAAADnC86AAAAWUlEQVR4nO3WIQ4AMQwDQcf//3MOpzAnbUG93Brqau2rH2PrUg5MZUw6CoxljpoFxjJHzQJjmaNeh0vaH6fuWm+tSzkwlTHpKDCWOWoWGMscNQuMZY7S4/AHSyEFTD7iBgAAAAAASUVORK5CYII="
)
_PROBE_TIMEOUT_SECONDS = 45.0
_PROBE_TIMEOUT_MIN_SECONDS = 5.0
_PROBE_TIMEOUT_MAX_SECONDS = 120.0
_PROBE_EXPECTED_COLOR_ORDER = "红绿蓝黄"
_PROBE_PROMPT = (
    "这是一张 4 宫格纯色图片。"
    "请只按“左上、右上、左下、右下”的顺序回答颜色。"
    "只能输出四个汉字，不要解释，不要标点。"
)
_VIDEO_CAPABILITY_CACHE: Dict[tuple[str, str, str], VisualCapabilityRecord] = {}


@dataclass
class VisualCapabilityRecord:
    supported: bool
    source: str
    checked_at: float
    detail: str = ""


_VISUAL_CAPABILITY_CACHE: Dict[tuple[str, str, str], VisualCapabilityRecord] = {}
_VISUAL_CAPABILITY_LOCK = threading.RLock()


def _normalize_signature(route_name: str, api_type: str, model: str | None = None) -> tuple[str, str, str]:
    return (
        str(route_name or "").strip().lower(),
        str(api_type or "").strip().lower().replace("-", "_"),
        str(model or "").strip().lower(),
    )


def set_visual_capability(
    route_name: str,
    api_type: str,
    model: str | None,
    supported: bool,
    *,
    source: str,
    detail: str = "",
) -> None:
    with _VISUAL_CAPABILITY_LOCK:
        _VISUAL_CAPABILITY_CACHE[_normalize_signature(route_name, api_type, model)] = VisualCapabilityRecord(
            supported=bool(supported),
            source=str(source or "").strip() or "unknown",
            checked_at=time.time(),
            detail=str(detail or "").strip(),
        )


def get_visual_capability(route_name: str, api_type: str, model: str | None = None) -> bool | None:
    with _VISUAL_CAPABILITY_LOCK:
        record = _VISUAL_CAPABILITY_CACHE.get(_normalize_signature(route_name, api_type, model))
    if record is None:
        return None
    return bool(record.supported)


def get_visual_capability_record(
    route_name: str,
    api_type: str,
    model: str | None = None,
) -> VisualCapabilityRecord | None:
    with _VISUAL_CAPABILITY_LOCK:
        return _VISUAL_CAPABILITY_CACHE.get(_normalize_signature(route_name, api_type, model))


def set_video_capability(
    route_name: str,
    api_type: str,
    model: str | None,
    supported: bool,
    *,
    source: str,
    detail: str = "",
) -> None:
    with _VISUAL_CAPABILITY_LOCK:
        _VIDEO_CAPABILITY_CACHE[_normalize_signature(route_name, api_type, model)] = VisualCapabilityRecord(
            supported=bool(supported),
            source=str(source or "").strip() or "unknown",
            checked_at=time.time(),
            detail=str(detail or "").strip(),
        )


def get_video_capability(route_name: str, api_type: str, model: str | None = None) -> bool | None:
    with _VISUAL_CAPABILITY_LOCK:
        record = _VIDEO_CAPABILITY_CACHE.get(_normalize_signature(route_name, api_type, model))
    if record is None:
        return None
    return bool(record.supported)


def error_indicates_vision_unavailable(error: Any) -> bool:
    text = str(error or "").strip().lower()
    if not text:
        return False
    return any(hint in text for hint in _VISION_ERROR_HINTS)


def _mimo_heuristic_supports_vision(model_text: str) -> bool | None:
    normalized_model = str(model_text or "").strip().lower().replace("_", "-")
    compact_model = re.sub(r"[^a-z0-9]+", "", normalized_model)
    if not compact_model.startswith("mimo"):
        return None
    if any(token in normalized_model for token in ("tts", "asr", "embedding", "embed")):
        return False
    if compact_model.startswith(("mimo25", "mimov25", "mimov2omni")):
        return True
    if "vision" in normalized_model or "-vl" in normalized_model:
        return True
    return False


def heuristic_supports_vision(api_type: str, model: str | None = None) -> bool:
    """判断 provider 是否支持视觉输入（接收 image_url 类型 content）。

    api_type 仅描述协议格式（openai/anthropic/gemini 等），不代表上游模型一定支持视觉。
    例如 api_type=openai + model=deepseek-v4-flash（第三方网关）协议是 OpenAI 但模型不
    支持视觉。**必须 api_type + model 双重判定。**

    注意：antigravity_cli 不在硬编码白名单中，因为其底层走的是 OAuth 转发，
    不同账号 / 路由配置下视觉能力差异较大。它的视觉能力**只信任探测结果**，
    探测未通过时这里返回 False，让 provider_router 提前剥离 image parts。
    """
    api = normalize_removed_provider_type(api_type)
    if api == PROVIDER_TYPE_REMOVED:
        return False
    model_text = str(model or "").strip().lower()
    if any(token in model_text for token in ("tts", "asr", "embedding", "embed")):
        return False
    normalized_model = model_text.replace("_", "-")
    mimo_support = _mimo_heuristic_supports_vision(normalized_model)
    if mimo_support is not None:
        return mimo_support
    if api == "openai_codex":
        return "codex" in model_text
    # 官方 Anthropic / Gemini API：所有当前模型都支持视觉
    if api in {"anthropic", "gemini", "gemini_official", "gemini_cli"}:
        return True
    # 显式视觉模型关键字
    if "vision" in model_text:
        return True
    # 已知支持视觉的官方模型家族（按 model 名匹配，不看 api_type）
    if any(token in model_text for token in ("gpt-4o", "gpt-4-turbo", "gpt-5", "gpt-image", "gemini", "claude")):
        return True
    # api_type=openai/antigravity_cli 但 model 名不在已知视觉列表（如 deepseek、qwen、kimi、yi、glm
    # 等第三方网关）→ 默认不支持视觉，避免把 image_url 直接发过去 400
    return False


def _probe_response_matches_expected(content: str) -> bool:
    normalized = "".join(re.findall(r"[红绿蓝黄]", str(content or "").strip()))
    return normalized == _PROBE_EXPECTED_COLOR_ORDER


def _normalize_probe_timeout_seconds(value: Any = None) -> float:
    try:
        timeout = float(_PROBE_TIMEOUT_SECONDS if value is None else value)
    except (TypeError, ValueError):
        timeout = _PROBE_TIMEOUT_SECONDS
    if not math.isfinite(timeout):
        timeout = _PROBE_TIMEOUT_SECONDS
    return max(_PROBE_TIMEOUT_MIN_SECONDS, min(_PROBE_TIMEOUT_MAX_SECONDS, timeout))


def heuristic_supports_video(api_type: str, model: str | None = None) -> bool:
    from .media_provider_adapters import resolve_media_provider_adapter

    if is_removed_provider_type(api_type):
        return False
    return resolve_media_provider_adapter(
        {
            "api_type": str(api_type or ""),
            "api_url": "",
            "model": str(model or ""),
            "media_protocol": "auto",
        }
    ).supports_video


def provider_supports_vision(
    api_type: str,
    model: str | None = None,
    *,
    route_name: str = "",
) -> bool:
    if is_removed_provider_type(api_type):
        return False
    if route_name:
        cached = get_visual_capability(route_name, api_type, model)
        if cached is not None:
            return cached
    return heuristic_supports_vision(api_type, model)


def catalog_supports_vision(provider: dict, *, route_name: str = "") -> bool:
    """Use the selected model's capability, preserving explicit negative probe results."""
    api_type = str(provider.get("api_type") or "")
    model = str(provider.get("model") or "")
    if is_removed_provider_type(api_type):
        return False
    capabilities = provider.get("capabilities")
    declared = capabilities.get("vision") if isinstance(capabilities, dict) else None
    if isinstance(declared, bool):
        if not declared:
            return False
        return not route_name or get_visual_capability(route_name, api_type, model) is not False
    return provider_supports_vision(api_type, model, route_name=route_name)


def provider_supports_video(
    api_type: str,
    model: str | None = None,
    *,
    route_name: str = "",
) -> bool:
    if is_removed_provider_type(api_type):
        return False
    if route_name:
        cached = get_video_capability(route_name, api_type, model)
        if cached is not None:
            return cached
    return heuristic_supports_video(api_type, model)


def _clone_provider_config(original: Any, provider: Dict[str, Any]) -> Any:
    class _ConfigProxy:
        def __init__(self, base: Any, selected: Dict[str, Any]) -> None:
            self._base = base
            self._selected = selected

        def __getattr__(self, name: str) -> Any:
            if name == "personification_api_type":
                return self._selected.get("api_type", "openai")
            if name == "personification_api_url":
                return self._selected.get("api_url", "")
            if name == "personification_api_key":
                return self._selected.get("api_key", "")
            if name == "personification_model":
                return self._selected.get("model", "")
            if name == "personification_codex_auth_path":
                return self._selected.get("auth_path", "")
            if name == "personification_gemini_cli_auth_path":
                return self._selected.get("auth_path", "")
            if name == "personification_gemini_cli_project":
                return self._selected.get("project", "")
            if name == "personification_antigravity_cli_auth_path":
                return self._selected.get("auth_path", "")
            if name == "personification_antigravity_cli_project":
                return self._selected.get("project", "")
            return getattr(self._base, name)

    return _ConfigProxy(original, provider)


def build_primary_route_probe_caller(
    *,
    plugin_config: Any,
    get_configured_api_providers: Callable[[], list[dict[str, Any]]],
) -> tuple[Any | None, str, str]:
    from ..skills.skillpacks.tool_caller.scripts.impl import build_tool_caller

    providers = list(get_configured_api_providers() or [])
    if providers:
        primary = providers[0]
        if is_removed_provider_type(primary.get("api_type", "")):
            return None, PROVIDER_TYPE_REMOVED, ""
        caller = build_tool_caller(_clone_provider_config(plugin_config, primary))
        return caller, str(primary.get("api_type", "") or ""), str(primary.get("model", "") or "")

    api_type = str(getattr(plugin_config, "personification_api_type", "") or "")
    model = str(getattr(plugin_config, "personification_model", "") or "")
    if is_removed_provider_type(api_type):
        return None, PROVIDER_TYPE_REMOVED, ""
    if not api_type and not model:
        return None, "", ""
    return build_tool_caller(plugin_config), api_type, model


async def probe_tool_caller_vision(
    *,
    route_name: str,
    caller: Any,
    api_type: str,
    model: str,
    logger: Any,
    timeout_seconds: float | None = None,
) -> bool | None:
    if caller is None or not api_type:
        return None

    from .message_parts import build_user_message_content

    messages = [
        {
            "role": "user",
            "content": build_user_message_content(
                text=_PROBE_PROMPT,
                image_urls=[_PROBE_IMAGE_DATA_URL],
                image_detail="low",
            ),
        }
    ]
    try:
        response = await asyncio.wait_for(
            caller.chat_with_tools(messages, [], False),
            timeout=_normalize_probe_timeout_seconds(timeout_seconds),
        )
    except Exception as exc:
        if error_indicates_vision_unavailable(exc):
            set_visual_capability(
                route_name,
                api_type,
                model,
                False,
                source="startup_probe",
                detail="vision_input_explicitly_unsupported",
            )
            return False
        logger.warning(
            f"[vision] startup probe failed route={route_name} type={api_type} "
            f"model={model} error_type={type(exc).__name__}"
        )
        return None

    content = str(getattr(response, "content", "") or "").strip()
    if bool(getattr(response, "vision_unavailable", False)):
        set_visual_capability(
            route_name,
            api_type,
            model,
            False,
            source="startup_probe",
            detail="vision_unavailable",
        )
        return False
    if _probe_response_matches_expected(content):
        set_visual_capability(
            route_name,
            api_type,
            model,
            True,
            source="startup_probe",
            detail="vision_content_verified",
        )
        return True
    logger.warning(
        f"[vision] startup probe returned an unverified response "
        f"route={route_name} type={api_type} model={model}"
    )
    return None


async def probe_vision_caller(
    *,
    route_name: str,
    caller: Any,
    api_type: str,
    model: str,
    logger: Any,
    timeout_seconds: float | None = None,
) -> bool | None:
    if caller is None or not api_type:
        return None
    try:
        result = await asyncio.wait_for(
            caller.describe(_PROBE_PROMPT, _PROBE_IMAGE_DATA_URL),
            timeout=_normalize_probe_timeout_seconds(timeout_seconds),
        )
    except Exception as exc:
        if error_indicates_vision_unavailable(exc):
            set_visual_capability(
                route_name,
                api_type,
                model,
                False,
                source="startup_probe",
                detail="vision_input_explicitly_unsupported",
            )
            return False
        logger.warning(
            f"[vision] startup probe failed route={route_name} type={api_type} "
            f"model={model} error_type={type(exc).__name__}"
        )
        return None

    content = str(result or "").strip()
    if not content:
        logger.warning(
            f"[vision] startup probe returned an empty response "
            f"route={route_name} type={api_type} model={model}"
        )
        return None
    if _probe_response_matches_expected(content):
        set_visual_capability(
            route_name,
            api_type,
            model,
            True,
            source="startup_probe",
            detail="vision_content_verified",
        )
        return True
    logger.warning(
        f"[vision] startup probe returned an unverified response "
        f"route={route_name} type={api_type} model={model}"
    )
    return None
