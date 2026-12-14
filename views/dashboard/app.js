const bridge = window.AstrBotPluginView;

const state = {
  data: null,
  editingProviders: [],
  globalFallbacks: [],
};

const $ = (id) => document.getElementById(id);

function showToast(msg, isError = false) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.toggle("error", isError);
  el.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), 2800);
}

function applyTheme(ctx) {
  const raw = (ctx && (ctx.theme || ctx.colorScheme)) || "";
  const isDark =
    String(raw).toLowerCase().includes("dark") ||
    (!raw && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.setAttribute("data-theme", isDark ? "dark" : "light");
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function providerIndex() {
  const map = new Map();
  for (const p of state.data?.providers || []) {
    map.set(p.id, p);
  }
  return map;
}

async function apiGet(endpoint) {
  if (!bridge) throw new Error("AstrBotPluginView Bridge 不可用");
  const res = await bridge.apiGet(endpoint);
  if (res && res.status === "error") throw new Error(res.message || "请求失败");
  return res?.data ?? res;
}

async function apiPost(endpoint, body) {
  if (!bridge) throw new Error("AstrBotPluginView Bridge 不可用");
  const res = await bridge.apiPost(endpoint, body);
  if (res && res.status === "error") throw new Error(res.message || "操作失败");
  return res?.data ?? res;
}

async function loadState() {
  try {
    const data = await apiGet("state");
    state.data = data;
    state.globalFallbacks = [...(data.config?.global_fallback_providers || [])];
    renderAll();
  } catch (err) {
    showToast(`加载失败：${err.message || err}`, true);
  }
}

function renderAll() {
  const d = state.data;
  if (!d) return;

  const enabled = Boolean(d.config?.enabled);
  const badge = $("statusBadge");
  badge.textContent = enabled ? "路由已启用" : "路由已暂停";
  badge.className = `badge ${enabled ? "badge-ok" : "badge-warn"}`;

  $("kpiGroups").textContent = String((d.groups || []).length);
  $("kpiProviders").textContent = String((d.providers || []).length);
  $("kpiIntraFailovers").textContent = String(d.stats?.intra_group_failovers ?? 0);
  $("kpiCrossFailovers").textContent = String(d.stats?.cross_group_failovers ?? 0);

  renderGroups();
  renderHealthTable();
  renderSessionsTable();
  renderSettingsForm();
}

function renderGroups() {
  const groups = state.data?.groups || [];
  const pMap = providerIndex();
  const grid = $("groupsGrid");
  const empty = $("groupsEmpty");

  if (!groups.length) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  const defaultGrp = (state.data?.config?.default_group || "").toLowerCase();
  grid.innerHTML = groups
    .map((g) => {
      const isDefault = g.group_name === defaultGrp;
      const pills = (g.provider_ids || []).length
        ? g.provider_ids
            .map((pid, idx) => {
              const info = pMap.get(pid);
              let dot = "dot-ok";
              let title = "正常";
              if (!info) {
                dot = "dot-danger";
                title = "未在 AstrBot 中加载";
              } else if (!info.healthy) {
                dot = "dot-warn";
                title = `冷却中 (${Math.ceil(info.remaining_cooldown)}s)`;
              }
              const role = idx === 0 ? "主" : `备${idx}`;
              const arrow = idx > 0 ? '<span class="chain-arrow">→</span>' : "";
              return `${arrow}<span class="chain-pill" title="${escapeHtml(title)}"><span class="dot ${dot}"></span>[${role}] ${escapeHtml(pid)}</span>`;
            })
            .join("")
        : '<span class="hint-text">尚未添加模型，请点击编辑配置</span>';

      const promptHtml = g.extra_prompt
        ? `<div class="prompt-preview">${escapeHtml(g.extra_prompt)}</div>`
        : "";

      const timeoutText = g.timeout_seconds > 0 ? `${g.timeout_seconds}s（专属）` : `${state.data.config.default_timeout_seconds}s（全局）`;
      const modeLabel = g.extra_prompt_mode === "temp_user_part" ? "临时上下文块" : "系统提示词追加";

      return `
        <article class="group-card ${g.enabled ? "" : "disabled"}">
          <div class="group-card-head">
            <div>
              <h3 class="group-title">${escapeHtml(g.display_name || g.group_name)}</h3>
              <div class="group-key">${escapeHtml(g.group_name)}</div>
            </div>
            <div class="group-badges">
              ${isDefault ? '<span class="badge badge-ok">默认分组</span>' : ""}
              ${g.enabled ? '<span class="badge badge-ok">已启用</span>' : '<span class="badge badge-neutral">已停用</span>'}
              ${g.extra_prompt ? `<span class="badge badge-neutral">📝 ${escapeHtml(modeLabel)}</span>` : ""}
            </div>
          </div>
          ${g.description ? `<p class="group-desc">${escapeHtml(g.description)}</p>` : ""}
          <div class="chain-list">${pills}</div>
          ${promptHtml}
          <div class="group-meta">
            <span>⏱ 超时: ${escapeHtml(timeoutText)}</span>
            <span>🛡 跨组兜底: ${g.allow_cross_group_fallback ? "开启" : "关闭"}</span>
            <span>💬 绑定会话: ${g.session_count || 0}</span>
          </div>
          <div class="group-actions">
            <button class="btn btn-secondary btn-sm" data-action="edit" data-group="${escapeHtml(g.group_name)}" type="button">编辑</button>
            <button class="btn btn-danger btn-sm" data-action="delete" data-group="${escapeHtml(g.group_name)}" type="button">删除</button>
          </div>
        </article>
      `;
    })
    .join("");
}

function renderHealthTable() {
  const providers = state.data?.providers || [];
  const tbody = $("healthTableBody");
  if (!providers.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="hint-text">当前未检测到已启用的对话模型 Provider。</td></tr>';
    return;
  }

  tbody.innerHTML = providers
    .map((p) => {
      const statusHtml = p.healthy
        ? '<span class="badge badge-ok">🟢 健康</span>'
        : `<span class="badge badge-warn">🟡 冷却中 (${Math.ceil(p.remaining_cooldown)}s)</span>`;
      const recoverBtn = p.healthy
        ? '<span class="hint-text">-</span>'
        : `<button class="btn btn-secondary btn-sm" data-recover="${escapeHtml(p.id)}" type="button">解除冷却</button>`;
      return `
        <tr>
          <td class="mono">${escapeHtml(p.id)}</td>
          <td class="mono">${escapeHtml(p.model || "-")}</td>
          <td>${statusHtml}</td>
          <td>${p.total_successes} / ${p.total_failures}</td>
          <td class="hint-text">${escapeHtml(p.last_error || "-")}</td>
          <td>${recoverBtn}</td>
        </tr>
      `;
    })
    .join("");
}

function renderSessionsTable() {
  const sessions = state.data?.sessions || [];
  const groups = (state.data?.groups || []).filter((g) => g.enabled);
  const tbody = $("sessionsTableBody");
  if (!sessions.length) {
    tbody.innerHTML = '<tr><td colspan="3" class="hint-text">暂无手动绑定模型分组的会话。</td></tr>';
    return;
  }

  tbody.innerHTML = sessions
    .map((s) => {
      const options = [
        '<option value="">（取消绑定）</option>',
        ...groups.map(
          (g) =>
            `<option value="${escapeHtml(g.group_name)}" ${
              g.group_name === s.group_name ? "selected" : ""
            }>${escapeHtml(g.display_name || g.group_name)} (${escapeHtml(g.group_name)})</option>`
        ),
      ].join("");

      return `
        <tr>
          <td class="mono">${escapeHtml(s.umo)}</td>
          <td>
            <select class="session-group-select" data-umo="${escapeHtml(s.umo)}">${options}</select>
          </td>
          <td>
            <button class="btn btn-danger btn-sm" data-unbind="${escapeHtml(s.umo)}" type="button">解绑</button>
          </td>
        </tr>
      `;
    })
    .join("");
}

function renderSettingsForm() {
  const cfg = state.data?.config || {};
  $("cfgEnabled").checked = Boolean(cfg.enabled);
  $("cfgAllowUserSwitch").checked = Boolean(cfg.allow_user_switch);
  $("cfgNotifyFallback").checked = Boolean(cfg.notify_on_fallback);
  $("cfgRoutingStrategy").value = cfg.routing_strategy || "priority";
  $("cfgTimeout").value = String(cfg.default_timeout_seconds ?? 45);
  $("cfgCooldown").value = String(cfg.cooldown_seconds ?? 120);

  const groups = (state.data?.groups || []).filter((g) => g.enabled);
  const defSelect = $("cfgDefaultGroup");
  defSelect.innerHTML = [
    '<option value="">不接管（沿用 AstrBot 原生配置）</option>',
    ...groups.map(
      (g) =>
        `<option value="${escapeHtml(g.group_name)}" ${
          g.group_name === (cfg.default_group || "").toLowerCase() ? "selected" : ""
        }>${escapeHtml(g.display_name || g.group_name)} (${escapeHtml(g.group_name)})</option>`
    ),
  ].join("");

  populateProviderSelect($("globalFallbackSelect"));
  renderOrderedList($("globalFallbackList"), state.globalFallbacks, "global");
}

function populateProviderSelect(selectEl) {
  const providers = state.data?.providers || [];
  if (!providers.length) {
    selectEl.innerHTML = '<option value="">（暂无已加载模型）</option>';
    return;
  }
  selectEl.innerHTML = providers
    .map((p) => {
      const label = p.model && p.model !== p.id ? `${p.id} (${p.model})` : p.id;
      return `<option value="${escapeHtml(p.id)}">${escapeHtml(label)}</option>`;
    })
    .join("");
}

function renderOrderedList(container, items, listType) {
  if (!items.length) {
    container.innerHTML = '<div class="hint-text">暂无已选模型</div>';
    return;
  }
  const pMap = providerIndex();
  container.innerHTML = items
    .map((pid, idx) => {
      const role = listType === "group" ? (idx === 0 ? "主模型" : `备用 ${idx}`) : `兜底 ${idx + 1}`;
      const loaded = pMap.has(pid);
      const badge = loaded
        ? '<span class="badge badge-ok">已加载</span>'
        : '<span class="badge badge-danger">未加载</span>';
      return `
        <div class="ordered-item">
          <div class="ordered-item-left">
            <span class="badge badge-neutral">${role}</span>
            <span class="mono">${escapeHtml(pid)}</span>
            ${badge}
          </div>
          <div class="ordered-item-actions">
            <button class="btn btn-secondary btn-sm" data-list="${listType}" data-move="up" data-idx="${idx}" ${idx === 0 ? "disabled" : ""} type="button">↑</button>
            <button class="btn btn-secondary btn-sm" data-list="${listType}" data-move="down" data-idx="${idx}" ${idx === items.length - 1 ? "disabled" : ""} type="button">↓</button>
            <button class="btn btn-danger btn-sm" data-list="${listType}" data-move="remove" data-idx="${idx}" type="button">移除</button>
          </div>
        </div>
      `;
    })
    .join("");
}

function openGroupModal(groupObj = null) {
  $("modalTitle").textContent = groupObj ? `编辑分组：${groupObj.group_name}` : "新建模型分组";
  $("grpOriginalName").value = groupObj ? groupObj.group_name : "";
  $("grpName").value = groupObj ? groupObj.group_name : "";
  $("grpDisplayName").value = groupObj ? groupObj.display_name || "" : "";
  $("grpDesc").value = groupObj ? groupObj.description || "" : "";
  $("grpExtraPrompt").value = groupObj ? groupObj.extra_prompt || "" : "";
  $("grpPromptMode").value = groupObj ? groupObj.extra_prompt_mode || "system_append" : "system_append";
  $("grpTimeout").value = String(groupObj ? groupObj.timeout_seconds ?? 0 : 0);
  $("grpAllowCross").checked = groupObj ? Boolean(groupObj.allow_cross_group_fallback) : true;
  $("grpEnabled").checked = groupObj ? Boolean(groupObj.enabled) : true;
  $("grpManualProvider").value = "";

  state.editingProviders = groupObj ? [...(groupObj.provider_ids || [])] : [];
  populateProviderSelect($("grpProviderSelect"));
  renderOrderedList($("grpProviderList"), state.editingProviders, "group");
  $("groupModal").classList.remove("hidden");
}

function closeGroupModal() {
  $("groupModal").classList.add("hidden");
}

function handleOrderedListClick(ev) {
  const btn = ev.target.closest("button[data-list]");
  if (!btn) return;
  const listType = btn.dataset.list;
  const action = btn.dataset.move;
  const idx = Number(btn.dataset.idx);
  const arr = listType === "group" ? state.editingProviders : state.globalFallbacks;
  if (action === "up" && idx > 0) {
    [arr[idx - 1], arr[idx]] = [arr[idx], arr[idx - 1]];
  } else if (action === "down" && idx < arr.length - 1) {
    [arr[idx + 1], arr[idx]] = [arr[idx], arr[idx + 1]];
  } else if (action === "remove") {
    arr.splice(idx, 1);
  }
  const container = listType === "group" ? $("grpProviderList") : $("globalFallbackList");
  renderOrderedList(container, arr, listType);
}

function bindEvents() {
  document.querySelectorAll(".tab").forEach((tabBtn) => {
    tabBtn.addEventListener("click", () => {
      const target = tabBtn.dataset.tab;
      document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === tabBtn));
      document.querySelectorAll(".tab-panel").forEach((p) =>
        p.classList.toggle("active", p.id === `tab-${target}`)
      );
    });
  });

  $("btnRefresh").addEventListener("click", loadState);
  $("btnNewGroup").addEventListener("click", () => openGroupModal(null));
  $("btnNewGroupEmpty").addEventListener("click", () => openGroupModal(null));
  $("btnCloseModal").addEventListener("click", closeGroupModal);
  $("btnCancelModal").addEventListener("click", closeGroupModal);

  $("grpProviderList").addEventListener("click", handleOrderedListClick);
  $("globalFallbackList").addEventListener("click", handleOrderedListClick);

  $("btnAddGroupProvider").addEventListener("click", () => {
    const pid = $("grpProviderSelect").value.trim();
    if (!pid) return;
    if (!state.editingProviders.includes(pid)) {
      state.editingProviders.push(pid);
      renderOrderedList($("grpProviderList"), state.editingProviders, "group");
    }
  });

  $("btnAddManualProvider").addEventListener("click", () => {
    const pid = $("grpManualProvider").value.trim();
    if (!pid) return;
    if (!state.editingProviders.includes(pid)) {
      state.editingProviders.push(pid);
      renderOrderedList($("grpProviderList"), state.editingProviders, "group");
    }
    $("grpManualProvider").value = "";
  });

  $("btnAddGlobalFallback").addEventListener("click", () => {
    const pid = $("globalFallbackSelect").value.trim();
    if (!pid) return;
    if (!state.globalFallbacks.includes(pid)) {
      state.globalFallbacks.push(pid);
      renderOrderedList($("globalFallbackList"), state.globalFallbacks, "global");
    }
  });

  $("groupForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const groupName = $("grpName").value.trim().toLowerCase();
    if (!groupName) {
      showToast("请输入分组标识", true);
      return;
    }
    try {
      await apiPost("groups/save", {
        original_group_name: $("grpOriginalName").value.trim().toLowerCase(),
        group_name: groupName,
        display_name: $("grpDisplayName").value.trim() || groupName,
        description: $("grpDesc").value.trim(),
        provider_ids: state.editingProviders,
        extra_prompt: $("grpExtraPrompt").value.trim(),
        extra_prompt_mode: $("grpPromptMode").value,
        timeout_seconds: Number($("grpTimeout").value || 0),
        allow_cross_group_fallback: $("grpAllowCross").checked,
        enabled: $("grpEnabled").checked,
      });
      closeGroupModal();
      showToast(`已保存分组「${groupName}」`);
      await loadState();
    } catch (err) {
      showToast(`保存失败：${err.message || err}`, true);
    }
  });

  $("groupsGrid").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-action]");
    if (!btn) return;
    const gName = btn.dataset.group;
    if (btn.dataset.action === "edit") {
      const grp = (state.data?.groups || []).find((g) => g.group_name === gName);
      if (grp) openGroupModal(grp);
    } else if (btn.dataset.action === "delete") {
      if (!confirm(`确定删除模型分组「${gName}」吗？已绑定该分组的会话将自动解绑。`)) return;
      try {
        await apiPost("groups/delete", { group_name: gName });
        showToast(`已删除分组「${gName}」`);
        await loadState();
      } catch (err) {
        showToast(`删除失败：${err.message || err}`, true);
      }
    }
  });

  $("btnRecoverAll").addEventListener("click", async () => {
    try {
      const res = await apiPost("health/recover", {});
      showToast(`已解除 ${res.recovered ?? 0} 个模型的冷却状态`);
      await loadState();
    } catch (err) {
      showToast(`操作失败：${err.message || err}`, true);
    }
  });

  $("healthTableBody").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-recover]");
    if (!btn) return;
    const pid = btn.dataset.recover;
    try {
      await apiPost("health/recover", { provider_id: pid });
      showToast(`已解除模型 ${pid} 的冷却`);
      await loadState();
    } catch (err) {
      showToast(`操作失败：${err.message || err}`, true);
    }
  });

  $("sessionsTableBody").addEventListener("change", async (ev) => {
    const sel = ev.target.closest("select.session-group-select");
    if (!sel) return;
    try {
      await apiPost("sessions/set", { umo: sel.dataset.umo, group_name: sel.value });
      showToast(sel.value ? `已切换会话分组至 ${sel.value}` : "已解绑该会话");
      await loadState();
    } catch (err) {
      showToast(`切换失败：${err.message || err}`, true);
    }
  });

  $("sessionsTableBody").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-unbind]");
    if (!btn) return;
    try {
      await apiPost("sessions/set", { umo: btn.dataset.unbind, group_name: "" });
      showToast("已解绑该会话");
      await loadState();
    } catch (err) {
      showToast(`解绑失败：${err.message || err}`, true);
    }
  });

  $("settingsForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try {
      await apiPost("settings", {
        enabled: $("cfgEnabled").checked,
        default_group: $("cfgDefaultGroup").value.trim().toLowerCase(),
        allow_user_switch: $("cfgAllowUserSwitch").checked,
        notify_on_fallback: $("cfgNotifyFallback").checked,
        routing_strategy: $("cfgRoutingStrategy").value,
        default_timeout_seconds: Number($("cfgTimeout").value || 45),
        cooldown_seconds: Number($("cfgCooldown").value || 120),
        global_fallback_providers: state.globalFallbacks,
      });
      showToast("全局设置已保存");
      await loadState();
    } catch (err) {
      showToast(`保存失败：${err.message || err}`, true);
    }
  });
}

async function init() {
  bindEvents();
  if (bridge && typeof bridge.ready === "function") {
    const ctx = await bridge.ready();
    applyTheme(ctx);
    if (typeof bridge.onContext === "function") {
      bridge.onContext((nextCtx) => applyTheme(nextCtx));
    }
  } else {
    applyTheme(null);
  }
  await loadState();
}

init();
