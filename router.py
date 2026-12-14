"""Core model-pool group routing, health circuit-breaking, timeout failover, and prompt injection."""

from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple


@dataclass
class ModelGroup:
    """Normalized definition of an admin-configured model group."""

    group_name: str
    display_name: str
    description: str
    provider_ids: List[str]
    extra_prompt: str = ""
    extra_prompt_mode: str = "system_append"
    timeout_seconds: float = 0.0
    allow_cross_group_fallback: bool = True
    enabled: bool = True


@dataclass
class ProviderHealth:
    """Runtime health & cooldown state for a single provider ID."""

    provider_id: str
    consecutive_failures: int = 0
    total_failures: int = 0
    total_successes: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""
    last_failure_ts: float = 0.0
    last_success_ts: float = 0.0

    def is_in_cooldown(self, now: Optional[float] = None) -> bool:
        t = time.monotonic() if now is None else now
        return self.cooldown_until > t

    def remaining_cooldown(self, now: Optional[float] = None) -> float:
        t = time.monotonic() if now is None else now
        return max(0.0, self.cooldown_until - t)


class HealthTracker:
    """Tracks per-provider health, cooldowns, and failover counters."""

    def __init__(self) -> None:
        self._states: Dict[str, ProviderHealth] = {}
        self.total_failovers: int = 0
        self.intra_group_failovers: int = 0
        self.cross_group_failovers: int = 0

    def get(self, provider_id: str) -> ProviderHealth:
        if provider_id not in self._states:
            self._states[provider_id] = ProviderHealth(provider_id=provider_id)
        return self._states[provider_id]

    def record_success(self, provider_id: str) -> None:
        st = self.get(provider_id)
        st.consecutive_failures = 0
        st.cooldown_until = 0.0
        st.total_successes += 1
        st.last_success_ts = time.time()

    def record_failure(
        self, provider_id: str, error: Exception | str, cooldown_seconds: int
    ) -> None:
        st = self.get(provider_id)
        st.consecutive_failures += 1
        st.total_failures += 1
        st.last_error = str(error)[:240]
        st.last_failure_ts = time.time()
        if cooldown_seconds > 0:
            st.cooldown_until = time.monotonic() + float(cooldown_seconds)

    def record_failover(self, is_cross_group: bool) -> None:
        self.total_failovers += 1
        if is_cross_group:
            self.cross_group_failovers += 1
        else:
            self.intra_group_failovers += 1

    def is_healthy(self, provider_id: str) -> bool:
        st = self._states.get(provider_id)
        if st is None:
            return True
        return not st.is_in_cooldown()

    def recover(self, provider_id: Optional[str] = None) -> int:
        if provider_id:
            st = self._states.get(provider_id)
            if st is None:
                return 0
            st.cooldown_until = 0.0
            st.consecutive_failures = 0
            return 1
        count = 0
        for st in self._states.values():
            if st.cooldown_until > 0 or st.consecutive_failures > 0:
                st.cooldown_until = 0.0
                st.consecutive_failures = 0
                count += 1
        return count

    def all_states(self) -> Dict[str, ProviderHealth]:
        return dict(self._states)


@dataclass
class RoutePlan:
    """Resolved ordered provider candidates for a single LLM turn."""

    group_name: str
    group_display_name: str
    intra_group_ids: List[str]
    cross_group_ids: List[str]
    timeout_seconds: float
    cooldown_seconds: int
    extra_prompt: str = ""
    extra_prompt_mode: str = "system_append"

    @property
    def all_candidate_ids(self) -> List[str]:
        return list(self.intra_group_ids) + list(self.cross_group_ids)


def inject_group_extra_prompt(
    req: Any,
    extra_prompt: str,
    mode: str = "system_append",
    logger: Any = None,
) -> bool:
    """Inject a group-specific prompt without modifying AstrBot's native persona.

    Supports two modes:
    - `system_append`: Appends `extra_prompt` after the existing `req.system_prompt`
      for this request only (native persona remains intact and prompt caching stays stable).
    - `temp_user_part`: Appends a temporary `TextPart` to `req.extra_user_content_parts`
      (AstrBot >= v4.24) so `req.system_prompt` is untouched and the snippet is not
      persisted into conversation history. Automatically falls back to `system_append`
      if the runtime AstrBot version lacks `extra_user_content_parts` or `TextPart`.
    """
    prompt_text = (extra_prompt or "").strip()
    if not prompt_text or req is None:
        return False

    # Prevent duplicate injection if hooks run more than once on the same request object.
    if getattr(req, "_model_pool_prompt_injected", False):
        return False

    normalized_mode = (mode or "system_append").strip().lower()

    if normalized_mode == "temp_user_part":
        parts = getattr(req, "extra_user_content_parts", None)
        text_part_cls = _import_text_part_cls()
        if isinstance(parts, list) and text_part_cls is not None:
            part = text_part_cls(text=prompt_text)
            mark_temp = getattr(part, "mark_as_temp", None)
            if callable(mark_temp):
                part = mark_temp() or part
            parts.append(part)
            try:
                setattr(req, "_model_pool_prompt_injected", True)
            except Exception:
                pass
            return True
        if logger:
            logger.debug(
                "[ModelPoolRouter] temp_user_part unavailable in current AstrBot version; "
                "falling back to system_append."
            )

    current_sys = getattr(req, "system_prompt", None) or ""
    if prompt_text not in current_sys:
        req.system_prompt = (
            f"{current_sys.rstrip()}\n\n{prompt_text}"
            if current_sys.strip()
            else prompt_text
        )
    try:
        setattr(req, "_model_pool_prompt_injected", True)
    except Exception:
        pass
    return True


def _import_text_part_cls() -> Any:
    for mod_path in ("astrbot.api.agents", "astrbot.core.agent.message"):
        try:
            mod = __import__(mod_path, fromlist=["TextPart"])
            cls = getattr(mod, "TextPart", None)
            if cls is not None:
                return cls
        except Exception:
            continue
    return None



_REFUSAL_ERROR_PATTERNS = (
    "safety",
    "prohibited",
    "content_filter",
    "content filter",
    "moderation",
    "policy",
    "blocked",
    "violates",
    "refusal",
    "refused",
    "内容安全",
    "安全过滤",
    "被拒绝",
    "违规",
    "敏感内容",
)

_REFUSAL_TEXT_PATTERNS = (
    "i cannot fulfill this request",
    "i can't fulfill this request",
    "i cannot assist with that",
    "i can't assist with that",
    "i'm sorry, but i can't",
    "i'm sorry, i cannot",
    "as an ai, i cannot",
    "violates our safety",
    "against my safety guidelines",
    "内容安全",
    "无法回答该问题",
    "我无法满足这个请求",
    "抱歉，我无法回答",
    "抱歉，我不能",
)


def _is_refusal_reason(text: str) -> bool:
    low = (text or "").lower()
    return any(p in low for p in _REFUSAL_ERROR_PATTERNS)


def _is_refusal_response(resp: Any) -> Optional[str]:
    if resp is None:
        return None
    role = getattr(resp, "role", None)
    text = str(getattr(resp, "completion_text", "") or "").strip()
    if role == "err":
        return f"模型返回错误: {text[:120]}" if text else "模型返回错误响应"
    raw = getattr(resp, "raw_completion", None)
    if raw is not None:
        try:
            choices = getattr(raw, "choices", None) or []
            if choices:
                fr = str(getattr(choices[0], "finish_reason", "") or "").lower()
                if fr in ("content_filter", "safety", "refusal"):
                    return f"响应被拒绝 (finish_reason={fr})"
                msg = getattr(choices[0], "message", None)
                if msg is not None and getattr(msg, "refusal", None):
                    return f"响应被拒绝 (refusal): {str(msg.refusal)[:100]}"
        except Exception:
            pass
    # Only flag short refusal text when there are no tool calls
    tools = getattr(resp, "tools_call_name", None) or getattr(resp, "tools_call_args", None)
    if not tools and text and len(text) <= 300:
        low = text.lower()
        for pat in _REFUSAL_TEXT_PATTERNS:
            if pat in low:
                return f"模型拒绝回复: {text[:100]}"
    return None


class RefusalError(RuntimeError):
    """Raised when a model refuses to reply so runner fails over silently."""


@dataclass
class _TurnFallbackState:
    """Tracks whether failover happened within a single agent turn."""

    group_name: str
    group_display_name: str
    intra_group_set: set[str]
    primary_id: str
    failed_ids: List[Tuple[str, str, bool]] = field(default_factory=list)
    notified: bool = False


NotifyCallback = Callable[[str, str, str, bool, str, bool], Awaitable[None]]


class _TimeoutGuardedProvider:
    """Transparent proxy around an AstrBot Provider enforcing timeouts and health tracking."""

    def __init__(
        self,
        provider: Any,
        provider_id: str,
        timeout_seconds: float,
        cooldown_seconds: int,
        health: HealthTracker,
        turn_state: _TurnFallbackState,
        notify_cb: Optional[NotifyCallback] = None,
        logger: Any = None,
    ) -> None:
        self._provider = provider
        self._provider_id = provider_id
        self._timeout_seconds = max(1.0, float(timeout_seconds))
        self._cooldown_seconds = int(cooldown_seconds)
        self._health = health
        self._turn_state = turn_state
        self._notify_cb = notify_cb
        self._logger = logger

    def __getattr__(self, name: str) -> Any:
        return getattr(self._provider, name)

    async def _maybe_notify_failover(self) -> None:
        if (
            self._turn_state.notified
            or self._provider_id == self._turn_state.primary_id
            or not self._turn_state.failed_ids
        ):
            return
        self._turn_state.notified = True
        is_cross_group = self._provider_id not in self._turn_state.intra_group_set
        self._health.record_failover(is_cross_group=is_cross_group)
        if self._notify_cb is not None:
            first_failed_id, first_reason, any_refusal = (
                self._turn_state.failed_ids[0][0],
                self._turn_state.failed_ids[0][1],
                any(item[2] for item in self._turn_state.failed_ids),
            )
            try:
                await self._notify_cb(
                    self._turn_state.group_display_name,
                    first_failed_id,
                    self._provider_id,
                    is_cross_group,
                    first_reason,
                    any_refusal,
                )
            except Exception as exc:
                if self._logger:
                    self._logger.debug(
                        "[ModelPoolRouter] Failed to send failover notice: %s", exc
                    )

    async def text_chat(self, *args: Any, **kwargs: Any) -> Any:
        try:
            resp = await asyncio.wait_for(
                self._provider.text_chat(*args, **kwargs),
                timeout=self._timeout_seconds,
            )
            refusal_reason = _is_refusal_response(resp)
            if refusal_reason is not None:
                raise RefusalError(refusal_reason)
            self._health.record_success(self._provider_id)
            await self._maybe_notify_failover()
            return resp
        except asyncio.TimeoutError as exc:
            reason = f"响应超时 (>{self._timeout_seconds:g}s)"
            self._health.record_failure(
                self._provider_id, reason, self._cooldown_seconds
            )
            self._turn_state.failed_ids.append((self._provider_id, reason, False))
            if self._logger:
                self._logger.warning(
                    "[ModelPoolRouter] Provider %s timed out after %.1fs (group=%s)",
                    self._provider_id,
                    self._timeout_seconds,
                    self._turn_state.group_name,
                )
            raise TimeoutError(
                f"Provider {self._provider_id} timed out after {self._timeout_seconds:g}s"
            ) from exc
        except Exception as exc:
            reason = f"{type(exc).__name__}: {str(exc)[:120]}"
            is_refusal = isinstance(exc, RefusalError) or _is_refusal_reason(reason)
            self._health.record_failure(
                self._provider_id, reason, self._cooldown_seconds
            )
            self._turn_state.failed_ids.append((self._provider_id, reason, is_refusal))
            if self._logger:
                self._logger.warning(
                    "[ModelPoolRouter] Provider %s failed (group=%s, refusal=%s): %s",
                    self._provider_id,
                    self._turn_state.group_name,
                    is_refusal,
                    reason,
                )
            raise

    async def text_chat_stream(self, *args: Any, **kwargs: Any):
        stream = self._provider.text_chat_stream(*args, **kwargs)
        aiter = stream.__aiter__()
        first_chunk_received = False
        chunk_timeout = max(self._timeout_seconds, 60.0)
        try:
            while True:
                wait_timeout = (
                    chunk_timeout if first_chunk_received else self._timeout_seconds
                )
                try:
                    chunk = await asyncio.wait_for(
                        aiter.__anext__(), timeout=wait_timeout
                    )
                except StopAsyncIteration:
                    break
                if not getattr(chunk, "is_chunk", True):
                    refusal_reason = _is_refusal_response(chunk)
                    if refusal_reason is not None and not first_chunk_received:
                        raise RefusalError(refusal_reason)
                if not first_chunk_received:
                    first_chunk_received = True
                    self._health.record_success(self._provider_id)
                    await self._maybe_notify_failover()
                yield chunk
        except asyncio.TimeoutError as exc:
            stage = "流式首字" if not first_chunk_received else "流式输出"
            reason = f"{stage}超时 (>{wait_timeout:g}s)"
            self._health.record_failure(
                self._provider_id, reason, self._cooldown_seconds
            )
            self._turn_state.failed_ids.append((self._provider_id, reason, False))
            if self._logger:
                self._logger.warning(
                    "[ModelPoolRouter] Provider %s %s (group=%s)",
                    self._provider_id,
                    reason,
                    self._turn_state.group_name,
                )
            raise TimeoutError(f"Provider {self._provider_id} {reason}") from exc
        except Exception as exc:
            reason = f"{type(exc).__name__}: {str(exc)[:120]}"
            is_refusal = isinstance(exc, RefusalError) or _is_refusal_reason(reason)
            self._health.record_failure(
                self._provider_id, reason, self._cooldown_seconds
            )
            self._turn_state.failed_ids.append((self._provider_id, reason, is_refusal))
            if self._logger:
                self._logger.warning(
                    "[ModelPoolRouter] Provider %s stream failed (group=%s, refusal=%s): %s",
                    self._provider_id,
                    self._turn_state.group_name,
                    is_refusal,
                    reason,
                )
            raise


class _RoutedGroupProvider:
    """Self-contained failover provider proxy (compatibility fallback for older AstrBot)."""

    def __init__(self, candidates: List[_TimeoutGuardedProvider]) -> None:
        if not candidates:
            raise ValueError("candidates must not be empty")
        self._candidates = candidates
        self._active = candidates[0]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._active, name)

    async def text_chat(self, *args: Any, **kwargs: Any) -> Any:
        last_exc: Optional[Exception] = None
        for cand in self._candidates:
            self._active = cand
            try:
                return await cand.text_chat(*args, **kwargs)
            except Exception as exc:
                last_exc = exc
                continue
        assert last_exc is not None
        raise last_exc

    async def text_chat_stream(self, *args: Any, **kwargs: Any):
        last_exc: Optional[Exception] = None
        for cand in self._candidates:
            self._active = cand
            yielded_any = False
            try:
                async for chunk in cand.text_chat_stream(*args, **kwargs):
                    yielded_any = True
                    yield chunk
                return
            except Exception as exc:
                last_exc = exc
                if yielded_any:
                    raise
                continue
        assert last_exc is not None
        raise last_exc


class GroupRouter:
    """Parses model groups, computes health-aware failover chains, and resolves providers."""

    def __init__(self, config: Dict[str, Any], health: HealthTracker) -> None:
        self._config = config
        self._health = health
        self._rr_cursors: Dict[str, int] = {}

    def get_groups(self, include_disabled: bool = False) -> Dict[str, ModelGroup]:
        raw_groups = self._config.get("model_groups") or []
        result: Dict[str, ModelGroup] = {}
        for item in raw_groups:
            if not isinstance(item, dict):
                continue
            raw_name = str(item.get("group_name", "")).strip()
            if not raw_name:
                continue
            key = raw_name.lower()
            enabled = bool(item.get("enabled", True))
            if not enabled and not include_disabled:
                continue
            pids = self._normalize_id_list(item.get("provider_ids"))
            display_name = str(item.get("display_name", "")).strip() or raw_name
            description = str(item.get("description", "")).strip()
            extra_prompt = str(item.get("extra_prompt") or "").strip()
            extra_prompt_mode = (
                str(item.get("extra_prompt_mode") or "system_append").strip().lower()
            )
            if extra_prompt_mode not in ("system_append", "temp_user_part"):
                extra_prompt_mode = "system_append"
            timeout_val = float(item.get("timeout_seconds") or 0.0)
            allow_cross = bool(item.get("allow_cross_group_fallback", True))
            result[key] = ModelGroup(
                group_name=key,
                display_name=display_name,
                description=description,
                provider_ids=pids,
                extra_prompt=extra_prompt,
                extra_prompt_mode=extra_prompt_mode,
                timeout_seconds=timeout_val,
                allow_cross_group_fallback=allow_cross,
                enabled=enabled,
            )
        return result

    @staticmethod
    def _normalize_id_list(value: Any) -> List[str]:
        if isinstance(value, str):
            raw_items = [x.strip() for x in value.replace("，", ",").split(",")]
        elif isinstance(value, list):
            raw_items = [str(x).strip() for x in value]
        else:
            raw_items = []
        seen: set[str] = set()
        out: List[str] = []
        for pid in raw_items:
            if pid and pid not in seen:
                seen.add(pid)
                out.append(pid)
        return out

    def resolve_group_name(self, bound_group: Optional[str]) -> Optional[str]:
        groups = self.get_groups(include_disabled=False)
        if bound_group and bound_group.lower() in groups:
            return bound_group.lower()
        default_group = str(self._config.get("default_group") or "").strip().lower()
        if default_group and default_group in groups:
            return default_group
        return None

    def get_group(self, group_name: Optional[str]) -> Optional[ModelGroup]:
        if not group_name:
            return None
        return self.get_groups(include_disabled=False).get(group_name.lower())

    def build_route_plan(
        self,
        group_name: str,
        available_provider_ids: Optional[set[str]] = None,
        advance_rr: bool = True,
    ) -> Optional[RoutePlan]:
        groups = self.get_groups(include_disabled=False)
        group = groups.get(group_name.lower())
        if group is None:
            return None

        candidate_ids = list(group.provider_ids)
        if available_provider_ids is not None:
            candidate_ids = [
                pid for pid in candidate_ids if pid in available_provider_ids
            ]
        if not candidate_ids:
            return None

        healthy = [pid for pid in candidate_ids if self._health.is_healthy(pid)]
        cooling = [pid for pid in candidate_ids if not self._health.is_healthy(pid)]

        strategy = str(self._config.get("routing_strategy") or "priority").strip()
        if strategy == "round_robin" and len(healthy) > 1:
            cursor = self._rr_cursors.get(group.group_name, 0) % len(healthy)
            healthy = healthy[cursor:] + healthy[:cursor]
            if advance_rr:
                self._rr_cursors[group.group_name] = (cursor + 1) % len(healthy)

        cooling.sort(key=lambda pid: self._health.get(pid).cooldown_until)
        intra_ordered = healthy + cooling

        cross_ordered: List[str] = []
        if group.allow_cross_group_fallback:
            global_fb = self._normalize_id_list(
                self._config.get("global_fallback_providers")
            )
            intra_set = set(intra_ordered)
            for pid in global_fb:
                if pid in intra_set:
                    continue
                if available_provider_ids is not None and pid not in available_provider_ids:
                    continue
                cross_ordered.append(pid)
            cross_healthy = [p for p in cross_ordered if self._health.is_healthy(p)]
            cross_cooling = [p for p in cross_ordered if not self._health.is_healthy(p)]
            cross_ordered = cross_healthy + cross_cooling

        default_timeout = float(self._config.get("default_timeout_seconds") or 45.0)
        timeout_seconds = (
            group.timeout_seconds if group.timeout_seconds > 0 else default_timeout
        )
        cooldown_seconds = int(self._config.get("cooldown_seconds") or 0)

        return RoutePlan(
            group_name=group.group_name,
            group_display_name=group.display_name,
            intra_group_ids=intra_ordered,
            cross_group_ids=cross_ordered,
            timeout_seconds=max(1.0, timeout_seconds),
            cooldown_seconds=max(0, cooldown_seconds),
            extra_prompt=group.extra_prompt,
            extra_prompt_mode=group.extra_prompt_mode,
        )


def resolve_provider_map(context: Any) -> Dict[str, Any]:
    """Collect all loaded chat completion Provider instances keyed by provider ID."""
    providers: Dict[str, Any] = {}
    getter = getattr(context, "get_all_providers", None)
    if callable(getter):
        try:
            for prov in getter() or []:
                pid = _extract_provider_id(prov)
                if pid:
                    providers[pid] = prov
        except Exception:
            pass

    pm = getattr(context, "provider_manager", None)
    if pm is not None:
        inst_map = getattr(pm, "inst_map", None)
        if isinstance(inst_map, dict):
            for pid, prov in inst_map.items():
                if pid and pid not in providers and hasattr(prov, "text_chat"):
                    providers[str(pid)] = prov
        for prov in getattr(pm, "provider_insts", None) or []:
            pid = _extract_provider_id(prov)
            if pid and pid not in providers:
                providers[pid] = prov
    return providers


def _extract_provider_id(provider: Any) -> str:
    meta_fn = getattr(provider, "meta", None)
    if callable(meta_fn):
        try:
            meta = meta_fn()
            pid = getattr(meta, "id", "")
            if pid:
                return str(pid)
        except Exception:
            pass
    cfg = getattr(provider, "provider_config", None)
    if isinstance(cfg, dict) and cfg.get("id"):
        return str(cfg["id"])
    return ""


class RunnerHookPatcher:
    """Safely patches ToolLoopAgentRunner.reset to inject group-scoped fallback chains."""

    def __init__(self, plugin_ref: Any, logger: Any) -> None:
        self._plugin = plugin_ref
        self._logger = logger
        self._target_cls: Any = None
        self._orig_reset: Any = None
        self._supports_fallback_kwarg: bool = False

    def install(self) -> bool:
        try:
            from astrbot.core.agent.runners.tool_loop_agent_runner import (
                ToolLoopAgentRunner,
            )
        except Exception as exc:
            self._logger.warning(
                "[ModelPoolRouter] Unable to import ToolLoopAgentRunner (%s); "
                "runner-level fallback injection disabled.",
                exc,
            )
            return False

        if self._orig_reset is not None:
            return True

        orig_reset = ToolLoopAgentRunner.reset
        sig = inspect.signature(orig_reset)
        self._supports_fallback_kwarg = "fallback_providers" in sig.parameters
        self._target_cls = ToolLoopAgentRunner
        self._orig_reset = orig_reset

        patcher = self

        async def _patched_reset(runner_self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                args, kwargs = patcher._apply_group_routing(args, kwargs)
            except Exception as exc:
                patcher._logger.warning(
                    "[ModelPoolRouter] Error while injecting group route, "
                    "falling back to AstrBot default behavior: %s",
                    exc,
                )
            return await orig_reset(runner_self, *args, **kwargs)

        setattr(_patched_reset, "_model_pool_router_patched", True)
        ToolLoopAgentRunner.reset = _patched_reset  # type: ignore[assignment]
        self._logger.info(
            "[ModelPoolRouter] Hooked ToolLoopAgentRunner.reset "
            "(native_fallback_providers=%s)",
            self._supports_fallback_kwarg,
        )
        return True

    def uninstall(self) -> None:
        if self._target_cls is not None and self._orig_reset is not None:
            self._target_cls.reset = self._orig_reset
            self._orig_reset = None
            self._target_cls = None
            self._logger.info("[ModelPoolRouter] Restored ToolLoopAgentRunner.reset")

    def _apply_group_routing(
        self, args: Tuple[Any, ...], kwargs: Dict[str, Any]
    ) -> Tuple[Tuple[Any, ...], Dict[str, Any]]:
        if not self._plugin.is_enabled():
            return args, kwargs

        run_context = kwargs.get("run_context")
        if run_context is None and len(args) >= 3:
            run_context = args[2]

        inner_ctx = getattr(run_context, "context", None)
        if inner_ctx is None:
            return args, kwargs

        # Never hijack delegated subagents.
        if getattr(inner_ctx, "is_subagent", False):
            return args, kwargs

        event = getattr(inner_ctx, "event", None)
        umo = getattr(event, "unified_msg_origin", "") if event is not None else ""
        if not umo:
            return args, kwargs

        wrapped_chain = self._plugin.build_wrapped_providers_for_event(umo, event)
        if not wrapped_chain:
            return args, kwargs

        new_kwargs = dict(kwargs)
        new_args = list(args)

        if self._supports_fallback_kwarg:
            primary = wrapped_chain[0]
            fallbacks = wrapped_chain[1:]
            if "provider" in new_kwargs or len(new_args) == 0:
                new_kwargs["provider"] = primary
            else:
                new_args[0] = primary
            new_kwargs["fallback_providers"] = fallbacks
        else:
            routed = _RoutedGroupProvider(wrapped_chain)
            if "provider" in new_kwargs or len(new_args) == 0:
                new_kwargs["provider"] = routed
            else:
                new_args[0] = routed

        return tuple(new_args), new_kwargs
