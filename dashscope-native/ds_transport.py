"""ProviderTransport for api_mode ``qwen_dashscope``.

The dispatch path is the core's chat-literal route: kwargs arrive already
OpenAI-shaped, the DashScopeNativeClient facade translates them onto the
native wire, and responses come back canonical (the SDK normalizes native
choices itself). So request-side hooks are identity and response-side work
delegates to the core chat_completions transport — same pattern the
advanced_oauth dialect proved in production (advlib/oauth_runtime.py).

Every method the core calls on the registered class per turn is implemented
(validate_response / extract_cache_stats / map_finish_reason /
response_finish_reason) — a missing one is an AttributeError every turn.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger("hermes.dashscope_native.transport")

API_MODE = "aliyun-maas-models"  # 2026-12-05 主人裁定：随 provider 改名让位 dashscope（原 qwen_dashscope→dashscope→此名）


def _chat_transport():
    from agent.transports import get_transport

    return get_transport("chat_completions")


class DashScopeNativeTransport:
    """Dialect registration so ``qwen_dashscope`` survives every api_mode gate."""

    API_MODE = API_MODE

    @property
    def api_mode(self) -> str:
        return API_MODE

    # -- request side: identity (facade owns wire translation) --------------
    def convert_messages(self, messages: List[Dict[str, Any]], **kwargs: Any) -> Any:
        return messages

    def convert_tools(self, tools: List[Dict[str, Any]]) -> Any:
        return tools

    def build_kwargs(self, **kwargs: Any) -> Dict[str, Any]:
        # 宿主 _build_chat_completions_kwargs 喂的是内部构建上下文（provider_profile /
        # max_tokens_param_fn / reasoning_config / request_overrides / session_id /
        # cache_scope_id / base_url / supports_reasoning ... 含对象与绑定方法），不是
        # 干净的 OpenAI wire kwargs。恒等返回会把这些不可 JSON 序列化的内部键泄漏进
        # 原生 parameters=（SDK TypeError / 网关 400）。委托核心 chat_completions
        # transport 重建干净 wire dict（它消化内部键、产出 model/messages/tools/
        # temperature/timeout/extra_body），原生翻译仍由 DashScopeNativeClient  facade
        # 在 create() 时做。与 response 侧委托同一模式。
        t = _chat_transport()
        if t is None:
            return kwargs
        return t.build_kwargs(**kwargs)

    def preflight_kwargs(self, api_kwargs: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
        return api_kwargs

    # -- response side -----------------------------------------------------
    def normalize_response(self, response: Any, **kwargs: Any) -> Any:
        t = _chat_transport()
        if t is None:
            return response
        return t.normalize_response(response, **kwargs)

    def validate_response(self, response: Any) -> bool:
        t = _chat_transport()
        if t is None:
            return response is not None
        try:
            return bool(t.validate_response(response))
        except Exception:  # fail-open: the model already answered
            logger.debug("qwen_dashscope validate_response delegation failed", exc_info=True)
            return response is not None

    def extract_cache_stats(self, response: Any) -> Optional[Dict[str, int]]:
        t = _chat_transport()
        if t is None or not hasattr(t, "extract_cache_stats"):
            return None
        try:
            return t.extract_cache_stats(response)
        except Exception:
            return None

    def map_finish_reason(self, raw_reason: str) -> str:
        return raw_reason  # SDK canonical choices already speak OpenAI vocabulary

    def response_finish_reason(self, response: Any) -> str:
        t = _chat_transport()
        if t is not None and hasattr(t, "response_finish_reason"):
            try:
                return t.response_finish_reason(response)
            except Exception:
                pass
        return "stop"


def register() -> bool:
    """Idempotent registration into the official transport registry."""
    try:
        from agent.transports import register_transport

        register_transport(API_MODE, DashScopeNativeTransport)
        logger.info("dashscope-native: registered transport api_mode %r", API_MODE)
        return True
    except Exception:
        logger.warning("dashscope-native: transport registration failed", exc_info=True)
        return False
