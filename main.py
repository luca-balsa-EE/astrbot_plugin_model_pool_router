"""AstrBot Plugin: Model Pool Group Auto-Router (with WebUI Standalone Plugin Page).

Allows admins to define named model groups (e.g., deepseek, gemini) with ordered
provider pools and optional per-group extra prompts (without altering native personas),
both via AstrBot WebUI graphical management page and chat commands.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Node, Nodes
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register

from .router import (
    GroupRouter,
    HealthTracker,
    RunnerHookPatcher,
    _TimeoutGuardedProvider,
    _TurnFallbackState,
    inject_group_extra_prompt,
    resolve_provider_map,
)
from .storage import SessionGroupStore

PLUGIN_NAME = "astrbot_plugin_model_pool_router"

PROMPT_MODE_LABELS = {
    "system_append": "系统提示词追加",
    "temp_user_part": "临时用户上下文块",
}



_BUBBLE_PALETTE = [
    ("#e0f2fe", "#0369a1", "#7dd3fc"),  # sky
    ("#dcfce7", "#15803d", "#86efac"),  # emerald
    ("#fef3c7", "#b45309", "#fcd34d"),  # amber
    ("#f3e8ff", "#7e22ce", "#d8b4fe"),  # purple
    ("#ffe4e6", "#be123c", "#fda4af"),  # rose
    ("#e0e7ff", "#4338ca", "#a5b4fc"),  # indigo
    ("#ccfbf1", "#0f766e", "#5eead4"),  # teal
    ("#ffedd5", "#c2410c", "#fdba74"),  # orange
]


def _pick_bubble_style_idx(order_idx: int, key: str) -> Dict[str, str]:
    idx = order_idx % len(_BUBBLE_PALETTE)
    bg, fg, border = _BUBBLE_PALETTE[idx]
    return {"bg": bg, "fg": fg, "border": border}


def _load_pil_fonts():
    from PIL import ImageFont

    reg_path = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
    bold_path = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
    try:
        return {
            "title": ImageFont.truetype(bold_path, 26),
            "group": ImageFont.truetype(bold_path, 21),
            "bubble": ImageFont.truetype(bold_path, 16),
            "badge": ImageFont.truetype(bold_path, 14),
            "body": ImageFont.truetype(reg_path, 16),
            "chip": ImageFont.truetype(reg_path, 15),
            "small": ImageFont.truetype(reg_path, 14),
        }
    except Exception:
        default_font = ImageFont.load_default()
        return {k: default_font for k in ("title", "group", "bubble", "badge", "body", "chip", "small")}


def _text_size(draw, text: str, font) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1])


def _wrap_text(draw, text: str, font, max_w: int) -> List[str]:
    if not text:
        return []
    lines: List[str] = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        w, _ = _text_size(draw, cur + ch, font)
        if w > max_w and cur:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines


def _render_pool_list_pages(
    items: List[Dict[str, Any]], out_dir: str, max_page_height: int = 1050
) -> List[str]:
    import os
    import time
    from PIL import Image as PILImage, ImageDraw

    os.makedirs(out_dir, exist_ok=True)
    fonts = _load_pil_fonts()
    dummy_img = PILImage.new("RGB", (10, 10))
    dummy_draw = ImageDraw.Draw(dummy_img)

    canvas_w = 820
    pad_outer = 24
    card_w = canvas_w - pad_outer * 2
    inner_pad_x = 24
    inner_w = card_w - inner_pad_x * 2
    item_pad_x = 18
    item_inner_w = inner_w - item_pad_x * 2

    # Pre-layout each group block to measure exact height for automatic pagination
    prepared: List[Dict[str, Any]] = []
    for it in items:
        desc_lines = _wrap_text(
            dummy_draw,
            f"简介：{it['description']}" if it["description"] else "",
            fonts["body"],
            item_inner_w,
        )
        # Wrap model chips into rows
        chip_rows: List[List[Dict[str, Any]]] = []
        cur_row: List[Dict[str, Any]] = []
        cur_x = 0
        models = it["models"] or [{"role": "提示", "pid": "未配置模型", "status": "无", "cls": "none"}]
        for m in models:
            label = (
                "未配置模型"
                if m["cls"] == "none"
                else f"[{m['role']}] {m['pid']} ({m['status']})"
            )
            tw, _ = _text_size(dummy_draw, label, fonts["chip"])
            chip_w = tw + 20
            if cur_row and cur_x + chip_w > item_inner_w:
                chip_rows.append(cur_row)
                cur_row = []
                cur_x = 0
            cur_row.append({"label": label, "w": chip_w, "cls": m["cls"]})
            cur_x += chip_w + 8
        if cur_row:
            chip_rows.append(cur_row)

        block_h = 16 + 34 + 10  # top pad + header row + gap
        if desc_lines:
            block_h += len(desc_lines) * 23 + 8
        block_h += len(chip_rows) * 34 + max(0, len(chip_rows) - 1) * 6 + 14
        prepared.append({**it, "desc_lines": desc_lines, "chip_rows": chip_rows, "block_h": block_h})

    # Split into pages so no image exceeds max_page_height
    header_h = 66
    footer_h = 44
    chrome_h = pad_outer * 2 + 24 + header_h + footer_h
    pages: List[List[Dict[str, Any]]] = []
    cur_page: List[Dict[str, Any]] = []
    cur_h = chrome_h
    for block in prepared:
        add_h = block["block_h"] + (12 if cur_page else 0)
        if cur_page and cur_h + add_h > max_page_height:
            pages.append(cur_page)
            cur_page = [block]
            cur_h = chrome_h + block["block_h"]
        else:
            cur_page.append(block)
            cur_h += add_h
    if cur_page:
        pages.append(cur_page)

    ts = int(time.time() * 1000)
    total_pages = len(pages)
    out_paths: List[str] = []

    for page_idx, page_blocks in enumerate(pages, start=1):
        blocks_total_h = sum(b["block_h"] for b in page_blocks) + max(0, len(page_blocks) - 1) * 12
        card_h = 22 + header_h + blocks_total_h + footer_h
        canvas_h = pad_outer * 2 + card_h

        img = PILImage.new("RGB", (canvas_w, canvas_h), "#f1f5f9")
        draw = ImageDraw.Draw(img)

        # Card container
        card_box = (pad_outer, pad_outer, canvas_w - pad_outer, canvas_h - pad_outer)
        draw.rounded_rectangle(card_box, radius=18, fill="#ffffff", outline="#e2e8f0", width=2)

        # Header
        hx = pad_outer + inner_pad_x
        hy = pad_outer + 22
        draw.text((hx, hy), "可用模型分组列表", fill="#0f172a", font=fonts["title"])

        page_tag = f"第 {page_idx}/{total_pages} 页 · 共 {len(items)} 组"
        ptw, pth = _text_size(draw, page_tag, fonts["small"])
        pt_w = ptw + 22
        pt_x = canvas_w - pad_outer - inner_pad_x - pt_w
        draw.rounded_rectangle((pt_x, hy + 2, pt_x + pt_w, hy + 30), radius=14, fill="#f1f5f9", outline="#cbd5e1", width=1)
        draw.text((pt_x + 11, hy + 6), page_tag, fill="#475569", font=fonts["small"])

        div_y = hy + 46
        draw.line((hx, div_y, canvas_w - pad_outer - inner_pad_x, div_y), fill="#e2e8f0", width=2)

        cy = div_y + 16
        for b in page_blocks:
            bx1 = hx
            bx2 = hx + inner_w
            by2 = cy + b["block_h"]
            bg_fill = "#f0f9ff" if b["is_current"] else "#f8fafc"
            bd_col = "#38bdf8" if b["is_current"] else "#e2e8f0"
            draw.rounded_rectangle((bx1, cy, bx2, by2), radius=14, fill=bg_fill, outline=bd_col, width=2)

            # Row 1: Display Name + Colored Bubble for unique group_name + Badges
            tx = bx1 + item_pad_x
            ty = cy + 14
            dn = b["display_name"]
            draw.text((tx, ty), dn, fill="#0f172a", font=fonts["group"])
            dn_w, _ = _text_size(draw, dn, fonts["group"])
            tx += dn_w + 12

            # Colored bubble emphasizing unique group_name
            bub = b["bubble"]
            g_id_text = f"#{b['group_name']}"
            gw, _ = _text_size(draw, g_id_text, fonts["bubble"])
            bub_w = gw + 22
            draw.rounded_rectangle(
                (tx, ty + 1, tx + bub_w, ty + 29),
                radius=14,
                fill=bub["bg"],
                outline=bub["border"],
                width=2,
            )
            draw.text((tx + 11, ty + 4), g_id_text, fill=bub["fg"], font=fonts["bubble"])
            tx += bub_w + 10

            if b["is_current"]:
                cur_txt = "当前使用"
                cw, _ = _text_size(draw, cur_txt, fonts["badge"])
                cw_box = cw + 16
                draw.rounded_rectangle((tx, ty + 3, tx + cw_box, ty + 27), radius=12, fill="#dcfce7", outline="#4ade80", width=1)
                draw.text((tx + 8, ty + 6), cur_txt, fill="#15803d", font=fonts["badge"])
                tx += cw_box + 8

            if b["has_prompt"]:
                pr_txt = "含附加提示词"
                pw, _ = _text_size(draw, pr_txt, fonts["badge"])
                pw_box = pw + 16
                draw.rounded_rectangle((tx, ty + 3, tx + pw_box, ty + 27), radius=12, fill="#fef3c7", outline="#fbbf24", width=1)
                draw.text((tx + 8, ty + 6), pr_txt, fill="#b45309", font=fonts["badge"])

            iy = ty + 38
            for dl in b["desc_lines"]:
                draw.text((bx1 + item_pad_x, iy), dl, fill="#475569", font=fonts["body"])
                iy += 23
            if b["desc_lines"]:
                iy += 6

            for row in b["chip_rows"]:
                rx = bx1 + item_pad_x
                for chip in row:
                    cls = chip["cls"]
                    if cls == "ok":
                        c_bg, c_bd, c_fg = "#f0fdf4", "#86efac", "#166534"
                    elif cls == "cd":
                        c_bg, c_bd, c_fg = "#fffbeb", "#fcd34d", "#92400e"
                    elif cls == "down":
                        c_bg, c_bd, c_fg = "#fef2f2", "#fca5a5", "#991b1b"
                    else:
                        c_bg, c_bd, c_fg = "#ffffff", "#cbd5e1", "#475569"
                    draw.rounded_rectangle((rx, iy, rx + chip["w"], iy + 28), radius=8, fill=c_bg, outline=c_bd, width=1)
                    draw.text((rx + 10, iy + 4), chip["label"], fill=c_fg, font=fonts["chip"])
                    rx += chip["w"] + 8
                iy += 34

            cy = by2 + 12

        # Footer
        footer_text = "使用 /pool use <唯一分组标识> 切换当前会话的模型分组"
        fw, _ = _text_size(draw, footer_text, fonts["small"])
        draw.text((canvas_w - pad_outer - inner_pad_x - fw, cy + 8), footer_text, fill="#64748b", font=fonts["small"])

        out_path = os.path.join(out_dir, f"pool_list_{ts}_{page_idx}.png")
        img.save(out_path, format="PNG")
        out_paths.append(out_path)

    return out_paths


def _web_json(data: Any, status_code: int = 200) -> Any:
    try:
        from astrbot.api.web import json_response

        return json_response(data, status_code=status_code)
    except Exception:
        return (data, status_code) if status_code != 200 else data


def _web_error(message: str, status_code: int = 400) -> Any:
    try:
        from astrbot.api.web import error_response

        return error_response(message, status_code=status_code)
    except Exception:
        return {"status": "error", "message": message}, status_code


async def _web_read_json() -> Dict[str, Any]:
    try:
        from astrbot.api.web import request

        payload = await request.json(default={})
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


@register(
    PLUGIN_NAME,
    "custom",
    "支持 WebUI 图形界面管理模型分组与附加提示词，用户按分组切换，超时/报错优先组内自动转移",
    "1.2.0",
)
class ModelPoolRouterPlugin(Star):
    """Main AstrBot Star plugin for group-scoped model pool routing."""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self.store = SessionGroupStore(StarTools.get_data_dir())
        self.health = HealthTracker()
        self.router = GroupRouter(self.config, self.health)
        self._patcher = RunnerHookPatcher(self, logger)
        self._patcher.install()
        self._register_web_apis()

    async def terminate(self) -> None:
        """Cleanly restore AstrBot core hooks when the plugin is unloaded/reloaded."""
        self._patcher.uninstall()

    def is_enabled(self) -> bool:
        return bool(self.config.get("enabled", True))

    # ------------------------------------------------------------------
    # WebUI Plugin Page Backend APIs (AstrBot >= 4.26)
    # ------------------------------------------------------------------

    def _register_web_apis(self) -> None:
        register_fn = getattr(self.context, "register_web_api", None)
        if not callable(register_fn):
            logger.debug(
                "[ModelPoolRouter] context.register_web_api not available; "
                "WebUI standalone page APIs skipped."
            )
            return

        routes = [
            (f"/{PLUGIN_NAME}/state", self.api_get_state, ["GET"], "Get model pool state"),
            (f"/{PLUGIN_NAME}/settings", self.api_save_settings, ["POST"], "Save global settings"),
            (f"/{PLUGIN_NAME}/groups/save", self.api_save_group, ["POST"], "Save model group"),
            (f"/{PLUGIN_NAME}/groups/delete", self.api_delete_group, ["POST"], "Delete model group"),
            (f"/{PLUGIN_NAME}/health/recover", self.api_recover_health, ["POST"], "Recover provider cooldown"),
            (f"/{PLUGIN_NAME}/sessions/set", self.api_set_session, ["POST"], "Update session group binding"),
        ]
        for route, handler, methods, desc in routes:
            try:
                register_fn(route, handler, methods, desc)
            except Exception as exc:
                logger.warning(
                    "[ModelPoolRouter] Failed to register Web API %s: %s", route, exc
                )

    def _build_state_payload(self) -> Dict[str, Any]:
        prov_map = resolve_provider_map(self.context)
        providers_payload: List[Dict[str, Any]] = []
        for pid, prov in sorted(prov_map.items()):
            model_name = ""
            get_model = getattr(prov, "get_model", None)
            if callable(get_model):
                try:
                    model_name = str(get_model() or "")
                except Exception:
                    model_name = ""
            st = self.health.get(pid)
            providers_payload.append(
                {
                    "id": pid,
                    "model": model_name,
                    "healthy": not st.is_in_cooldown(),
                    "remaining_cooldown": round(st.remaining_cooldown(), 1),
                    "total_successes": st.total_successes,
                    "total_failures": st.total_failures,
                    "last_error": st.last_error,
                }
            )

        groups = self.router.get_groups(include_disabled=True)
        groups_payload: List[Dict[str, Any]] = []
        for g in groups.values():
            groups_payload.append(
                {
                    "group_name": g.group_name,
                    "display_name": g.display_name,
                    "description": g.description,
                    "provider_ids": g.provider_ids,
                    "extra_prompt": g.extra_prompt,
                    "extra_prompt_mode": g.extra_prompt_mode,
                    "timeout_seconds": g.timeout_seconds,
                    "allow_cross_group_fallback": g.allow_cross_group_fallback,
                    "enabled": g.enabled,
                    "session_count": self.store.count_by_group(g.group_name),
                }
            )

        sessions_payload = [
            {"umo": umo, "group_name": grp}
            for umo, grp in sorted(self.store.snapshot().items())
        ]

        return {
            "config": {
                "enabled": bool(self.config.get("enabled", True)),
                "default_group": str(self.config.get("default_group") or "").strip().lower(),
                "allow_user_switch": bool(self.config.get("allow_user_switch", True)),
                "routing_strategy": str(self.config.get("routing_strategy") or "priority"),
                "default_timeout_seconds": float(self.config.get("default_timeout_seconds") or 45.0),
                "cooldown_seconds": int(self.config.get("cooldown_seconds") or 120),
                "notify_on_fallback": bool(self.config.get("notify_on_fallback", True)),
                "global_fallback_providers": GroupRouter._normalize_id_list(
                    self.config.get("global_fallback_providers")
                ),
            },
            "groups": groups_payload,
            "providers": providers_payload,
            "sessions": sessions_payload,
            "stats": {
                "total_failovers": self.health.total_failovers,
                "intra_group_failovers": self.health.intra_group_failovers,
                "cross_group_failovers": self.health.cross_group_failovers,
            },
        }

    async def api_get_state(self):
        return _web_json(self._build_state_payload())

    async def api_save_settings(self):
        payload = await _web_read_json()
        self.config["enabled"] = bool(payload.get("enabled", True))
        self.config["default_group"] = str(payload.get("default_group") or "").strip().lower()
        self.config["allow_user_switch"] = bool(payload.get("allow_user_switch", True))
        self.config["notify_on_fallback"] = bool(payload.get("notify_on_fallback", True))

        strategy = str(payload.get("routing_strategy") or "priority").strip()
        self.config["routing_strategy"] = (
            strategy if strategy in ("priority", "round_robin") else "priority"
        )
        try:
            timeout_val = max(5.0, min(300.0, float(payload.get("default_timeout_seconds", 45.0))))
        except (TypeError, ValueError):
            timeout_val = 45.0
        try:
            cooldown_val = max(0, min(1800, int(payload.get("cooldown_seconds", 120))))
        except (TypeError, ValueError):
            cooldown_val = 120

        self.config["default_timeout_seconds"] = timeout_val
        self.config["cooldown_seconds"] = cooldown_val
        self.config["global_fallback_providers"] = GroupRouter._normalize_id_list(
            payload.get("global_fallback_providers")
        )
        self.config.save_config()
        return _web_json({"saved": True})

    async def api_save_group(self):
        payload = await _web_read_json()
        group_name = str(payload.get("group_name") or "").strip().lower()
        if not group_name:
            return _web_error("分组标识 group_name 不能为空", status_code=400)

        original_name = str(payload.get("original_group_name") or "").strip().lower()
        provider_ids = GroupRouter._normalize_id_list(payload.get("provider_ids"))
        display_name = str(payload.get("display_name") or "").strip() or group_name
        description = str(payload.get("description") or "").strip()
        extra_prompt = str(payload.get("extra_prompt") or "").strip()
        extra_prompt_mode = str(payload.get("extra_prompt_mode") or "system_append").strip().lower()
        if extra_prompt_mode not in ("system_append", "temp_user_part"):
            extra_prompt_mode = "system_append"
        try:
            timeout_seconds = max(0.0, float(payload.get("timeout_seconds") or 0.0))
        except (TypeError, ValueError):
            timeout_seconds = 0.0

        entry = {
            "__template_key": "model_group",
            "group_name": group_name,
            "display_name": display_name,
            "description": description,
            "provider_ids": provider_ids,
            "extra_prompt": extra_prompt,
            "extra_prompt_mode": extra_prompt_mode,
            "timeout_seconds": timeout_seconds,
            "allow_cross_group_fallback": bool(payload.get("allow_cross_group_fallback", True)),
            "enabled": bool(payload.get("enabled", True)),
        }

        raw_groups = list(self.config.get("model_groups") or [])
        match_key = original_name or group_name
        replaced = False
        new_groups: List[Dict[str, Any]] = []
        for item in raw_groups:
            if not isinstance(item, dict):
                continue
            item_key = str(item.get("group_name") or "").strip().lower()
            if item_key == match_key:
                new_groups.append(entry)
                replaced = True
            elif item_key == group_name and original_name and original_name != group_name:
                return _web_error(f"分组标识「{group_name}」已存在", status_code=409)
            else:
                new_groups.append(item)
        if not replaced:
            new_groups.append(entry)

        self.config["model_groups"] = new_groups
        # If renamed and was default_group, keep default_group in sync.
        if original_name and original_name != group_name:
            if str(self.config.get("default_group") or "").strip().lower() == original_name:
                self.config["default_group"] = group_name
            for umo, bound in list(self.store.snapshot().items()):
                if bound == original_name:
                    await self.store.set(umo, group_name)
        self.config.save_config()
        return _web_json({"saved": True, "group_name": group_name})

    async def api_delete_group(self):
        payload = await _web_read_json()
        target = str(payload.get("group_name") or "").strip().lower()
        if not target:
            return _web_error("缺少 group_name", status_code=400)

        raw_groups = list(self.config.get("model_groups") or [])
        new_groups = [
            item
            for item in raw_groups
            if not (
                isinstance(item, dict)
                and str(item.get("group_name") or "").strip().lower() == target
            )
        ]
        if len(new_groups) == len(raw_groups):
            return _web_error(f"未找到分组「{target}」", status_code=404)

        self.config["model_groups"] = new_groups
        if str(self.config.get("default_group") or "").strip().lower() == target:
            self.config["default_group"] = ""
        self.config.save_config()
        cleared = await self.store.remove_group_references(target)
        return _web_json({"deleted": True, "cleared_sessions": cleared})

    async def api_recover_health(self):
        payload = await _web_read_json()
        pid = str(payload.get("provider_id") or "").strip() or None
        recovered = self.health.recover(pid)
        return _web_json({"recovered": recovered})

    async def api_set_session(self):
        payload = await _web_read_json()
        umo = str(payload.get("umo") or "").strip()
        group_name = str(payload.get("group_name") or "").strip().lower()
        if not umo:
            return _web_error("缺少会话标识 umo", status_code=400)
        if not group_name:
            await self.store.remove(umo)
            return _web_json({"unbound": True})
        if group_name not in self.router.get_groups(include_disabled=False):
            return _web_error(f"分组「{group_name}」不存在或未启用", status_code=400)
        await self.store.set(umo, group_name)
        await self._sync_session_primary_provider(umo, group_name)
        return _web_json({"saved": True, "umo": umo, "group_name": group_name})

    # ------------------------------------------------------------------
    # Routing & LLM Hooks
    # ------------------------------------------------------------------

    def build_wrapped_providers_for_event(
        self, umo: str, event: Optional[AstrMessageEvent]
    ) -> Optional[List[_TimeoutGuardedProvider]]:
        """Build ordered timeout-guarded providers for the session's active group."""
        bound = self.store.get(umo)
        group_name = self.router.resolve_group_name(bound)
        if not group_name:
            return None

        prov_map = resolve_provider_map(self.context)
        if not prov_map:
            return None

        plan = self.router.build_route_plan(
            group_name=group_name,
            available_provider_ids=set(prov_map.keys()),
            advance_rr=True,
        )
        if plan is None or not plan.all_candidate_ids:
            return None

        turn_state = _TurnFallbackState(
            group_name=plan.group_name,
            group_display_name=plan.group_display_name,
            intra_group_set=set(plan.intra_group_ids),
            primary_id=plan.all_candidate_ids[0],
        )

        notify_cb = None
        if event is not None:
            notify_user = bool(self.config.get("notify_on_fallback", True))

            async def _notify(
                group_label: str,
                failed_pid: str,
                active_pid: str,
                is_cross_group: bool,
                reason: str,
                is_refusal: bool,
            ) -> None:
                scope = "跨组兜底" if is_cross_group else "组内自动转移"
                if is_refusal:
                    # 响应被拒绝时对当前会话静默切换，报错统一通知管理员
                    admin_msg = (
                        f"⚠️ [模型路由静默转移] 会话 {umo}\n"
                        f"分组：{group_label} | 原模型：{failed_pid} 拒绝回复（{reason}）\n"
                        f"已静默{scope}至：{active_pid}"
                    )
                    await self._notify_admins(admin_msg, event=event)
                    return

                if notify_user:
                    msg = (
                        f"⚠️ [{group_label}] 模型 {failed_pid} 异常（{reason}），"
                        f"已{scope}至 {active_pid}。"
                    )
                    await event.send(event.plain_result(msg))
                else:
                    admin_msg = (
                        f"⚠️ [模型路由故障转移] 会话 {umo}\n"
                        f"分组：{group_label} | 原模型：{failed_pid} 异常（{reason}）\n"
                        f"已{scope}至：{active_pid}"
                    )
                    await self._notify_admins(admin_msg, event=event)

            notify_cb = _notify

        wrapped: List[_TimeoutGuardedProvider] = []
        for pid in plan.all_candidate_ids:
            prov = prov_map.get(pid)
            if prov is None:
                continue
            wrapped.append(
                _TimeoutGuardedProvider(
                    provider=prov,
                    provider_id=pid,
                    timeout_seconds=plan.timeout_seconds,
                    cooldown_seconds=plan.cooldown_seconds,
                    health=self.health,
                    turn_state=turn_state,
                    notify_cb=notify_cb,
                    logger=logger,
                )
            )

        return wrapped or None

    async def _sync_session_primary_provider(
        self, umo: str, group_name: str
    ) -> Optional[str]:
        """Sync AstrBot's native session provider to the current healthy primary in group."""
        prov_map = resolve_provider_map(self.context)
        plan = self.router.build_route_plan(
            group_name=group_name,
            available_provider_ids=set(prov_map.keys()),
            advance_rr=False,
        )
        if plan is None or not plan.intra_group_ids:
            return None

        primary_pid = plan.intra_group_ids[0]
        try:
            from astrbot.core.provider.entities import ProviderType

            await self.context.provider_manager.set_provider(
                primary_pid, ProviderType.CHAT_COMPLETION, umo
            )
        except Exception as exc:
            logger.debug(
                "[ModelPoolRouter] Syncing native session provider to %s skipped: %s",
                primary_pid,
                exc,
            )
        return primary_pid

    async def _notify_admins(
        self, text: str, event: Optional[AstrMessageEvent] = None
    ) -> None:
        """Send error/failover notifications to AstrBot admins."""
        try:
            from astrbot.core.message.message_event_result import MessageChain

            cfg = self.context.get_config() or {}
            admins = [
                str(uid).strip()
                for uid in (cfg.get("admins_id") or [])
                if str(uid).strip() and str(uid).strip().lower() != "astrbot"
            ]
            if not admins:
                logger.warning("[ModelPoolRouter] 未配置有效管理员 ID，无法推送报错：%s", text)
                return

            platform_id = "default"
            if event is not None:
                pid = getattr(event, "get_platform_id", lambda: None)()
                if pid:
                    platform_id = str(pid)
            else:
                insts = getattr(getattr(self.context, "platform_manager", None), "platform_insts", None) or []
                if insts:
                    platform_id = str(insts[0].meta().id)

            chain = MessageChain().message(text)
            for admin_uid in admins:
                target_umo = f"{platform_id}:FriendMessage:{admin_uid}"
                try:
                    await self.context.send_message(target_umo, chain)
                except Exception as exc:
                    logger.debug("[ModelPoolRouter] 通知管理员 %s 失败: %s", target_umo, exc)
        except Exception as exc:
            logger.debug("[ModelPoolRouter] _notify_admins error: %s", exc)

    @filter.on_decorating_result(priority=900)
    async def on_decorating_error_forward(self, event: AstrMessageEvent):
        """Intercept LLM/Agent error replies and forward them uniformly to admins."""
        if not self.is_enabled():
            return
        result = event.get_result()
        if result is None or not getattr(result, "chain", None):
            return
        plain = "".join(
            getattr(c, "text", "") for c in result.chain if hasattr(c, "text")
        ).strip()
        if not plain:
            return
        err_markers = (
            "All chat models failed:",
            "All available chat models are unavailable.",
            "Error occurred during AI execution.",
            "Error occurred while processing agent request:",
            "LLM 请求失败：",
            "LLM 响应错误:",
            "LLM response error:",
        )
        if any(plain.startswith(m) or m in plain for m in err_markers):
            umo = getattr(event, "unified_msg_origin", "")
            sender = event.get_sender_id()
            report = (
                f"🚨 [模型路由统一报错]\n"
                f"会话：{umo}\n"
                f"触发者：{sender}\n"
                f"详情：{plain[:600]}"
            )
            await self._notify_admins(report, event=event)
            # 统一发给管理员后，拦截掉当前会话里的原始报错气泡，避免在群聊/普通用户侧刷屏报错
            result.chain.clear()
            event.stop_event()

    @filter.on_waiting_llm_request()
    async def on_waiting_llm(self, event: AstrMessageEvent) -> None:
        """Keep AstrBot's native session provider aligned with the user's selected group."""
        if not self.is_enabled():
            return
        umo = event.unified_msg_origin
        group_name = self.router.resolve_group_name(self.store.get(umo))
        if not group_name:
            return
        await self._sync_session_primary_provider(umo, group_name)

    @filter.on_llm_request()
    async def on_llm_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """Inject per-group extra prompt without modifying AstrBot's native persona."""
        if not self.is_enabled():
            return
        umo = getattr(event, "unified_msg_origin", "")
        if not umo:
            return
        group_name = self.router.resolve_group_name(self.store.get(umo))
        group = self.router.get_group(group_name)
        if group is None or not group.extra_prompt:
            return
        inject_group_extra_prompt(
            req=req,
            extra_prompt=group.extra_prompt,
            mode=group.extra_prompt_mode,
            logger=logger,
        )

    # ------------------------------------------------------------------
    # Command Group: /pool (alias: /模型组, /模型池)
    # ------------------------------------------------------------------

    @filter.command_group("pool", alias={"模型组", "模型池"})
    def pool(self) -> None:
        """模型池分组路由管理指令组"""

    @pool.command("list", alias={"列表", "ls"})
    async def cmd_list(self, event: AstrMessageEvent):
        """查看所有可用的模型分组及健康状态（图片分页模式）"""
        import os

        groups = self.router.get_groups(include_disabled=False)
        if not groups:
            yield event.plain_result(
                "当前尚未配置任何启用的模型分组。\n"
                "管理员可在 WebUI 插件详情 →「模型池路由管理」中可视化配置，或使用 /pool add 创建。"
            )
            return

        umo = event.unified_msg_origin
        current_group = self.router.resolve_group_name(self.store.get(umo))
        prov_map = resolve_provider_map(self.context)

        items: List[Dict[str, Any]] = []
        for key, grp in groups.items():
            models: List[Dict[str, str]] = []
            for idx, pid in enumerate(grp.provider_ids):
                role = "主" if idx == 0 else f"备{idx}"
                if pid not in prov_map:
                    status, cls = "未加载", "down"
                elif not self.health.is_healthy(pid):
                    rem = int(self.health.get(pid).remaining_cooldown())
                    status, cls = f"冷却{rem}s", "cd"
                else:
                    status, cls = "正常", "ok"
                models.append({"role": role, "pid": pid, "status": status, "cls": cls})
            items.append(
                {
                    "display_name": grp.display_name,
                    "group_name": grp.group_name,
                    "bubble": _pick_bubble_style_idx(len(items), grp.group_name),
                    "is_current": key == current_group,
                    "has_prompt": bool(grp.extra_prompt),
                    "description": grp.description or "",
                    "models": models,
                }
            )

        out_dir = os.path.join(str(StarTools.get_data_dir()), "rendered_lists")
        img_paths: List[str] = []
        try:
            img_paths = _render_pool_list_pages(items, out_dir, max_page_height=1050)
        except Exception as e:
            logger.warning(f"[model_pool_router] 图片渲染失败，回退文本模式: {e}")
            lines = ["📦 可用模型分组列表："]
            for it in items:
                marker = " ✅[当前]" if it["is_current"] else ""
                prompt_badge = " 📝[含附加提示词]" if it["has_prompt"] else ""
                lines.append(f"\n• {it['display_name']} ({it['group_name']}){marker}{prompt_badge}")
                if it["description"]:
                    lines.append(f"  简介：{it['description']}")
                if it["models"]:
                    lines.append("  模型：" + " → ".join(f"[{m['role']}] {m['pid']}({m['status']})" for m in it["models"]))
                else:
                    lines.append("  模型：(未配置)")
            lines.append("\n使用 /pool use <唯一分组标识> 切换当前会话的模型分组。")
            yield event.plain_result("\n".join(lines))
            return

        if len(img_paths) == 1:
            yield event.chain_result([Image.fromFileSystem(img_paths[0])])
        else:
            bot_uin = str(event.get_self_id() or "10000")
            nodes = [
                Node(
                    uin=bot_uin,
                    name="模型池分组列表",
                    content=[Image.fromFileSystem(p)],
                )
                for p in img_paths
            ]
            yield event.chain_result([Nodes(nodes)])

    @pool.command("use", alias={"切换", "选择", "switch"})
    async def cmd_use(self, event: AstrMessageEvent, group_name: str = ""):
        """切换当前会话使用的模型分组"""
        if not self.config.get("allow_user_switch", True) and not event.is_admin():
            yield event.plain_result("❌ 当前仅允许管理员切换模型分组。")
            return

        target = group_name.strip().lower()
        if not target:
            yield event.plain_result(
                "请指定分组名称，例如：/pool use deepseek\n可使用 /pool list 查看全部可用分组。"
            )
            return

        groups = self.router.get_groups(include_disabled=False)
        if target not in groups:
            avail = "、".join(groups.keys()) if groups else "（无）"
            yield event.plain_result(
                f"❌ 未找到已启用的分组「{group_name}」。\n可用分组：{avail}"
            )
            return

        grp = groups[target]
        prov_map = resolve_provider_map(self.context)
        valid_ids = [pid for pid in grp.provider_ids if pid in prov_map]
        if not valid_ids:
            yield event.plain_result(
                f"❌ 分组「{grp.display_name}」内没有已在 AstrBot 中启用的模型，请联系管理员检查配置。"
            )
            return

        umo = event.unified_msg_origin
        await self.store.set(umo, target)
        primary_pid = await self._sync_session_primary_provider(umo, target)
        plan = self.router.build_route_plan(
            target, available_provider_ids=set(prov_map.keys()), advance_rr=False
        )
        chain_text = " → ".join(plan.intra_group_ids) if plan else " → ".join(valid_ids)
        extra_line = ""
        if grp.extra_prompt:
            mode_label = PROMPT_MODE_LABELS.get(
                grp.extra_prompt_mode, grp.extra_prompt_mode
            )
            extra_line = f"\n📝 分组附加提示词：已启用（{mode_label}，保留原生 Persona）"
        yield event.plain_result(
            f"✅ 已切换到模型分组：{grp.display_name} ({grp.group_name})\n"
            f"当前主模型：{primary_pid or valid_ids[0]}\n"
            f"组内转移顺序：{chain_text}{extra_line}"
        )

    @pool.command("current", alias={"当前", "info"})
    async def cmd_current(self, event: AstrMessageEvent):
        """查看当前会话的模型分组与路由链"""
        umo = event.unified_msg_origin
        bound = self.store.get(umo)
        effective = self.router.resolve_group_name(bound)
        if not effective:
            yield event.plain_result(
                "当前会话未绑定任何模型分组（使用 AstrBot 原生模型配置）。\n"
                "可使用 /pool list 查看并切换分组。"
            )
            return

        prov_map = resolve_provider_map(self.context)
        plan = self.router.build_route_plan(
            effective, available_provider_ids=set(prov_map.keys()), advance_rr=False
        )
        if plan is None:
            yield event.plain_result(
                f"⚠️ 当前绑定分组「{effective}」暂无可用模型，请使用 /pool list 切换其他分组。"
            )
            return

        source = "手动选择" if bound == effective else "全局默认分组"
        lines = [
            f"📌 当前会话模型分组：{plan.group_display_name} ({plan.group_name}) [{source}]",
            f"⏱️ 单模型超时阈值：{plan.timeout_seconds:g} 秒 | 熔断冷却：{plan.cooldown_seconds} 秒",
            f"🔁 组内路由顺序：{' → '.join(plan.intra_group_ids)}",
        ]
        if plan.cross_group_ids:
            lines.append(f"🛡️ 跨组兜底顺序：{' → '.join(plan.cross_group_ids)}")
        else:
            lines.append("🛡️ 跨组兜底：未启用或未配置")
        if plan.extra_prompt:
            mode_label = PROMPT_MODE_LABELS.get(
                plan.extra_prompt_mode, plan.extra_prompt_mode
            )
            lines.append(
                f"📝 分组附加提示词：已配置（{len(plan.extra_prompt)} 字，{mode_label}）"
            )
        else:
            lines.append("📝 分组附加提示词：未配置")
        yield event.plain_result("\n".join(lines))

    @pool.command("reset", alias={"重置", "默认"})
    async def cmd_reset(self, event: AstrMessageEvent):
        """重置当前会话的分组选择"""
        umo = event.unified_msg_origin
        removed = await self.store.remove(umo)
        default_group = self.router.resolve_group_name(None)
        if removed:
            if default_group:
                await self._sync_session_primary_provider(umo, default_group)
                yield event.plain_result(
                    f"✅ 已重置分组选择，当前回退至默认分组：{default_group}"
                )
            else:
                yield event.plain_result(
                    "✅ 已取消当前会话的分组绑定，恢复 AstrBot 原生模型配置。"
                )
        else:
            yield event.plain_result("当前会话原本未手动绑定分组。")

    # ------------------------------------------------------------------
    # Admin Commands
    # ------------------------------------------------------------------

    @filter.permission_type(filter.PermissionType.ADMIN)
    @pool.command("providers", alias={"模型列表", "查模型"})
    async def cmd_providers(self, event: AstrMessageEvent):
        """[管理员] 列出 AstrBot 当前已加载的所有对话模型 Provider ID"""
        prov_map = resolve_provider_map(self.context)
        if not prov_map:
            yield event.plain_result("当前未检测到已启用的对话模型 Provider。")
            return
        lines = [f"🧩 AstrBot 已加载的对话模型（共 {len(prov_map)} 个）："]
        for pid, prov in sorted(prov_map.items()):
            model_name = ""
            get_model = getattr(prov, "get_model", None)
            if callable(get_model):
                try:
                    model_name = str(get_model() or "")
                except Exception:
                    model_name = ""
            suffix = f" ({model_name})" if model_name and model_name != pid else ""
            lines.append(f"• {pid}{suffix}")
        lines.append("\n提示：复制上述 ID 填入插件配置或使用 /pool add <分组名> <ID1> <ID2>。")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @pool.command("add", alias={"添加", "设置"})
    async def cmd_add_group(self, event: AstrMessageEvent):
        """[管理员] 创建或更新模型分组：/pool add <分组名> <provider_id1> [provider_id2 ...]"""
        parts = event.message_str.strip().split()
        if len(parts) < 4:
            yield event.plain_result(
                "用法：/pool add <分组名> <ProviderID1> [ProviderID2 ...]\n"
                "示例：/pool add deepseek ds_official ds_siliconflow"
            )
            return

        group_name = parts[2].strip().lower()
        provider_ids = GroupRouter._normalize_id_list(parts[3:])
        if not group_name or not provider_ids:
            yield event.plain_result("❌ 分组名和至少一个 Provider ID 不能为空。")
            return

        prov_map = resolve_provider_map(self.context)
        missing = [pid for pid in provider_ids if pid not in prov_map]

        raw_groups = list(self.config.get("model_groups") or [])
        updated = False
        for item in raw_groups:
            if (
                isinstance(item, dict)
                and str(item.get("group_name", "")).strip().lower() == group_name
            ):
                item["provider_ids"] = provider_ids
                item["enabled"] = True
                updated = True
                break
        if not updated:
            raw_groups.append(
                {
                    "__template_key": "model_group",
                    "group_name": group_name,
                    "display_name": group_name,
                    "description": "",
                    "provider_ids": provider_ids,
                    "extra_prompt": "",
                    "extra_prompt_mode": "system_append",
                    "timeout_seconds": 0,
                    "allow_cross_group_fallback": True,
                    "enabled": True,
                }
            )

        self.config["model_groups"] = raw_groups
        self.config.save_config()

        action = "更新" if updated else "创建"
        msg = f"✅ 已{action}模型分组「{group_name}」：\n{' → '.join(provider_ids)}"
        if missing:
            msg += f"\n⚠️ 注意：以下 ID 当前未在 AstrBot 中加载：{', '.join(missing)}"
        yield event.plain_result(msg)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @pool.command("prompt", alias={"提示词", "setprompt"})
    async def cmd_set_prompt(self, event: AstrMessageEvent):
        """[管理员] 查看、设置或清空分组附加提示词：/pool prompt <分组名> [提示词内容 | clear]"""
        raw = event.message_str.strip()
        parts = raw.split(maxsplit=3)
        if len(parts) < 3:
            yield event.plain_result(
                "用法：\n"
                "• 查看：/pool prompt <分组名>\n"
                "• 设置：/pool prompt <分组名> <附加提示词内容>\n"
                "• 清空：/pool prompt <分组名> clear"
            )
            return

        group_name = parts[2].strip().lower()
        raw_groups = list(self.config.get("model_groups") or [])
        target_item = None
        for item in raw_groups:
            if (
                isinstance(item, dict)
                and str(item.get("group_name", "")).strip().lower() == group_name
            ):
                target_item = item
                break

        if target_item is None:
            yield event.plain_result(f"❌ 未找到分组「{group_name}」。")
            return

        if len(parts) == 3:
            cur = str(target_item.get("extra_prompt") or "").strip()
            mode = str(target_item.get("extra_prompt_mode") or "system_append")
            mode_label = PROMPT_MODE_LABELS.get(mode, mode)
            if not cur:
                yield event.plain_result(f"分组「{group_name}」当前未配置附加提示词。")
            else:
                yield event.plain_result(
                    f"📝 分组「{group_name}」附加提示词（{mode_label}）：\n{cur}"
                )
            return

        new_prompt = parts[3].strip()
        if new_prompt.lower() in ("clear", "none", "清空", "删除"):
            target_item["extra_prompt"] = ""
            self.config["model_groups"] = raw_groups
            self.config.save_config()
            yield event.plain_result(f"✅ 已清空分组「{group_name}」的附加提示词。")
            return

        target_item["extra_prompt"] = new_prompt
        self.config["model_groups"] = raw_groups
        self.config.save_config()
        mode = str(target_item.get("extra_prompt_mode") or "system_append")
        mode_label = PROMPT_MODE_LABELS.get(mode, mode)
        yield event.plain_result(
            f"✅ 已更新分组「{group_name}」的附加提示词（{mode_label}，不影响原生 Persona）。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @pool.command("del", alias={"删除", "rm"})
    async def cmd_del_group(self, event: AstrMessageEvent, group_name: str = ""):
        """[管理员] 删除指定模型分组"""
        target = group_name.strip().lower()
        if not target:
            yield event.plain_result("用法：/pool del <分组名>")
            return

        raw_groups = list(self.config.get("model_groups") or [])
        new_groups = [
            item
            for item in raw_groups
            if not (
                isinstance(item, dict)
                and str(item.get("group_name", "")).strip().lower() == target
            )
        ]
        if len(new_groups) == len(raw_groups):
            yield event.plain_result(f"❌ 未找到分组「{group_name}」。")
            return

        self.config["model_groups"] = new_groups
        self.config.save_config()
        cleared = await self.store.remove_group_references(target)
        yield event.plain_result(
            f"✅ 已删除模型分组「{target}」（同时解绑了 {cleared} 个会话）。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @pool.command("health", alias={"状态", "status"})
    async def cmd_health(self, event: AstrMessageEvent):
        """[管理员] 查看模型健康度、熔断冷却与故障转移统计"""
        states = self.health.all_states()
        lines = [
            "📊 模型池路由健康状态：",
            f"总故障转移：{self.health.total_failovers} 次"
            f"（组内：{self.health.intra_group_failovers}，跨组：{self.health.cross_group_failovers}）",
        ]
        if not states:
            lines.append("\n暂无调用记录。")
            yield event.plain_result("\n".join(lines))
            return

        lines.append("")
        for pid, st in sorted(states.items()):
            if st.is_in_cooldown():
                badge = f"🟡冷却中(剩{int(st.remaining_cooldown())}s)"
            else:
                badge = "🟢健康"
            err_info = f" | 最近错误：{st.last_error[:60]}" if st.last_error else ""
            lines.append(
                f"• {pid}: {badge} | 成功 {st.total_successes} / 失败 {st.total_failures}{err_info}"
            )
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @pool.command("recover", alias={"恢复", "解封"})
    async def cmd_recover(self, event: AstrMessageEvent, provider_id: str = ""):
        """[管理员] 手动解除指定模型或全部模型的熔断冷却"""
        target = provider_id.strip() or None
        count = self.health.recover(target)
        if target:
            if count:
                yield event.plain_result(f"✅ 已立即解除模型 {target} 的熔断冷却。")
            else:
                yield event.plain_result(f"模型 {target} 当前不在冷却记录中。")
        else:
            yield event.plain_result(f"✅ 已重置 {count} 个模型的熔断冷却状态。")
