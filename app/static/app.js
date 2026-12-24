/* WeChat Vision Bot Web Console Logic (Zero external dependencies) */

const state = {
  config: null,
  presets: null,
  calibrationTarget: null, // 'session_list' | 'chat_header' | 'chat_messages' | 'input_box' | 'search_box'
  dragging: false,
  dragStart: null,
  previewTimer: null,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function showToast(msg, isError = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.style.borderColor = isError ? "#ef4444" : "#07c160";
  el.classList.remove("hidden");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.add("hidden"), 3200);
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json();
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || `请求失败 (${res.status})`);
  }
  return data;
}

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString("zh-CN", { hour12: false });
}

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

// ---------- Navigation ----------
function setupTabs() {
  $$(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".nav-item").forEach((b) => b.classList.remove("active"));
      $$(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(`#tab-${btn.dataset.tab}`).classList.add("active");
    });
  });
}

// ---------- Load Presets & Config ----------
async function loadPresets() {
  state.presets = await api("/api/presets");
  const vSel = $("#visionPreset");
  vSel.innerHTML = Object.entries(state.presets.vision_providers)
    .map(([k, v]) => `<option value="${k}">${esc(v.name)}</option>`)
    .join("");
  const cSel = $("#chatPreset");
  cSel.innerHTML = Object.entries(state.presets.chat_providers)
    .map(([k, v]) => `<option value="${k}">${esc(v.name)}</option>`)
    .join("");

  vSel.addEventListener("change", () => {
    const p = state.presets.vision_providers[vSel.value];
    if (p) {
      $("#visionBaseUrl").value = p.base_url;
      if (p.model) $("#visionModel").value = p.model;
      $("#visionPresetNote").textContent = p.notes || "";
    }
  });
  cSel.addEventListener("change", () => {
    const p = state.presets.chat_providers[cSel.value];
    if (p) {
      $("#chatBaseUrl").value = p.base_url;
      if (p.model) $("#chatModel").value = p.model;
      $("#chatPresetNote").textContent = p.notes || "";
    }
  });
}

async function loadConfig() {
  const cfg = await api("/api/config");
  state.config = cfg;
  renderConfigToUI(cfg);
}

function renderConfigToUI(cfg) {
  // Topbar switches
  $("#dryRunToggle").checked = cfg.safety.dry_run;
  $("#dryRunLabel").textContent = cfg.safety.dry_run ? "演练模式（只看不发）" : "真实自动发送";
  const mBtn = $("#masterToggleBtn");
  if (cfg.safety.enabled) {
    mBtn.textContent = "暂停自动托管";
    mBtn.className = "btn btn-danger";
  } else {
    mBtn.textContent = "开启自动托管";
    mBtn.className = "btn btn-primary";
  }

  // Screen source
  $("#sourceModeSelect").value = cfg.screen.source_mode;
  $("#customRegionRow").classList.toggle("hidden", cfg.screen.source_mode !== "custom_region");
  const reg = cfg.screen.custom_region || [100, 80, 1180, 820];
  $("#regLeft").value = reg[0];
  $("#regTop").value = reg[1];
  $("#regRight").value = reg[2];
  $("#regBottom").value = reg[3];

  // Models
  $("#visionPreset").value = cfg.ai.vision.preset || "custom";
  $("#visionBaseUrl").value = cfg.ai.vision.base_url || "";
  $("#visionModel").value = cfg.ai.vision.model || "";
  $("#visionApiKey").value = cfg.ai.vision.api_key || "";
  $("#visionTemp").value = cfg.ai.vision.temperature;
  $("#visionMaxWidth").value = cfg.screen.vision_max_width;
  $("#singlePassVisionReply").checked = cfg.ai.single_pass_vision_reply !== false;
  const vp = state.presets?.vision_providers?.[cfg.ai.vision.preset];
  $("#visionPresetNote").textContent = vp?.notes || "";

  $("#useSeparateChat").checked = cfg.ai.use_separate_chat_model;
  $("#separateChatFields").style.opacity = cfg.ai.use_separate_chat_model ? "1" : "0.45";
  $("#chatPreset").value = cfg.ai.chat.preset || "custom";
  $("#chatBaseUrl").value = cfg.ai.chat.base_url || "";
  $("#chatModel").value = cfg.ai.chat.model || "";
  $("#chatApiKey").value = cfg.ai.chat.api_key || "";
  const cp = state.presets?.chat_providers?.[cfg.ai.chat.preset];
  $("#chatPresetNote").textContent = cp?.notes || "";

  $("#globalSystemPrompt").value = cfg.ai.system_prompt || "";
  $("#myNicknames").value = (cfg.ai.my_nicknames || []).join(", ");
  $("#historyTurns").value = cfg.ai.history_turns;
  $("#enableKnowledgeRag").checked = cfg.ai.enable_knowledge_rag;

  // Access lists
  $$('input[name="accessMode"]').forEach((r) => {
    r.checked = r.value === cfg.safety.access_mode;
  });
  $("#whitelistInput").value = (cfg.safety.whitelist || []).join("\n");
  $("#blacklistInput").value = (cfg.safety.blacklist || []).join("\n");

  // Safety & screen timing
  $("#debounceSec").value = cfg.safety.debounce_sec;
  $("#pollIntervalSec").value = cfg.screen.poll_interval_sec;
  $("#minDelaySec").value = cfg.safety.min_delay_sec;
  $("#maxDelaySec").value = cfg.safety.max_delay_sec;
  $("#maxPerMin").value = cfg.safety.max_replies_per_minute_per_chat;
  $("#maxPerDay").value = cfg.safety.max_replies_per_day_global;
  $("#takeoverMin").value = cfg.safety.human_takeover_pause_min;
  $("#userIdleGuardSec").value = cfg.screen.user_idle_guard_sec;
  $("#blockedKeywords").value = (cfg.safety.blocked_keywords || []).join(", ");

  $("#diffThreshold").value = cfg.screen.diff_threshold;
  $("#sendHotkey").value = cfg.screen.send_hotkey;
  $("#autoClickUnread").checked = cfg.screen.auto_click_unread;
  $("#splitLongReply").checked = cfg.safety.split_long_reply;
  $("#groupRequireMention").checked = cfg.safety.group_require_mention;
  $("#groupTriggerKeywords").value = (cfg.safety.group_trigger_keywords || []).join(", ");
  $("#cornerFailsafe").checked = cfg.screen.corner_failsafe;
  $("#quietHoursEnabled").checked = cfg.safety.quiet_hours_enabled;
  $("#quietStart").value = cfg.safety.quiet_start;
  $("#quietEnd").value = cfg.safety.quiet_end;
  $("#proactiveEnabled").checked = !!cfg.safety.proactive_enabled;
  $("#proactiveTarget").value = cfg.safety.proactive_target_chat || "文件传输助手";
  $("#proactiveInterval").value = cfg.safety.proactive_interval_sec ?? 35;
  $("#proactiveMaxConsec").value = cfg.safety.proactive_max_consecutive ?? 8;
  $("#proactivePrompt").value = cfg.safety.proactive_prompt || "";
}

// ---------- Environment Detection ----------
async function refreshEnv() {
  const banner = $("#envBanner");
  try {
    const env = await api("/api/env");
    const mode = state.config?.screen?.source_mode || $("#sourceModeSelect").value;
    if (mode === "wechat_uia" && env.uia) {
      if (env.uia.uia_ready) {
        banner.className = "banner ok";
        banner.innerHTML = esc(env.uia.hint);
      } else {
        banner.className = "banner warn";
        banner.innerHTML = esc(env.uia.hint);
      }
      return;
    }
    if (env.window_found && env.primary_window) {
      const w = env.primary_window;
      if (w.is_minimized) {
        banner.className = "banner warn";
        banner.innerHTML = `检测到 <b>${esc(w.process_name)}</b>，但微信窗口当前被<b>最小化</b>了。请点击任务栏把微信窗口恢复到桌面，实时截屏即可生效。`;
      } else if (w.capture_protected) {
        banner.className = "banner warn";
        banner.innerHTML = `⚠️ 检测到 <b>${esc(w.process_name)}</b>（${w.width}×${w.height}px）开启了 Windows 防截屏保护（<code>WDA_EXCLUDEFROMCAPTURE / affinity=${w.display_affinity}</code>），系统会令截屏画面中微信自动隐身！建议改用：① 官方微信 PC 3.9.x；② 安卓手机 <code>scrcpy</code> 投屏窗口 + 自定义区域；③ 硬件采集卡视频源；或先切至「内置仿真微信」测试。`;
      } else {
        banner.className = "banner ok";
        banner.innerHTML = `✅ 已锁定本机微信窗口：<b>${esc(w.process_name)}</b>（${w.width}×${w.height}px，坐标 [${w.bbox.join(", ")}]）。可直接截屏识别！`;
      }
    } else if (env.installed && env.installed.length > 0) {
      const first = env.installed[0];
      banner.className = "banner warn";
      banner.innerHTML = `检测到已安装 <b>${esc(first.edition)}</b>（<code>${esc(first.path)}</code>），但当前未找到打开的微信主窗口。请登录电脑版微信并保持窗口打开，或先切换右上角为「内置仿真微信」体验全流程。`;
    } else {
      banner.className = "banner info";
      banner.innerHTML = `当前未检测到微信 PC 窗口，你可以先选择「内置仿真微信」或「自定义屏幕区域」进行体验与调试。`;
    }
  } catch (e) {
    banner.className = "banner warn";
    banner.textContent = `环境检测提示：${e.message}`;
  }
}

// ---------- Status & Live Screen Preview ----------
async function refreshStatus() {
  try {
    const st = await api("/api/status");
    const pill = $("#statusPill");
    $("#statusText").textContent = st.state_label || "待机";
    pill.className = "status-pill " + (st.last_error ? "error" : st.enabled ? (st.dry_run ? "dry" : "live") : "idle");

    $("#diffBadge").textContent = `Δ=${st.latest_diff}`;
    const respStr = st.last_reply_latency_ms ? `${st.last_reply_latency_ms}ms` : "-";
    $("#latencyBadge").textContent = `⚡ 截屏: ${st.last_capture_ms || 0}ms · 响应: ${respStr}`;
    $("#unreadBadge").textContent = `未读红点: ${st.unread_count}`;
    $("#statIncoming").textContent = st.stats.today_incoming;
    $("#statReplied").textContent = st.stats.today_replied;
    $("#statDry").textContent = st.stats.today_dry_runs;
    $("#statVision").textContent = st.vision_calls;

    if (st.latest_snapshot) {
      renderVisionSnapshot(st.latest_snapshot, null, null);
    }
  } catch (_) {}
}

async function refreshPreviewImage() {
  const img = $("#screenPreviewImg");
  const errBox = $("#screenErrorOverlay");
  const overlay = $("#showOverlayToggle").checked ? "1" : "0";
  const url = `/api/screen/preview.jpg?overlay=${overlay}&refresh=1&t=${Date.now()}`;
  try {
    const resp = await fetch(url);
    if (!resp.ok) {
      const j = await resp.json().catch(() => ({ error: `HTTP ${resp.status}` }));
      errBox.textContent = j.error || "无法捕获微信画面";
      errBox.classList.remove("hidden");
      return;
    }
    const blob = await resp.blob();
    const objUrl = URL.createObjectURL(blob);
    const oldUrl = img.dataset.blobUrl;
    img.src = objUrl;
    img.dataset.blobUrl = objUrl;
    if (oldUrl) URL.revokeObjectURL(oldUrl);
    errBox.classList.add("hidden");
  } catch (e) {
    errBox.textContent = `画面刷新失败：${e.message}`;
    errBox.classList.remove("hidden");
  }
}

function startPreviewLoop() {
  clearInterval(state.previewTimer);
  state.previewTimer = setInterval(() => {
    const activeScreenTab = $("#tab-screen").classList.contains("active");
    if (activeScreenTab && $("#autoRefreshPreview").checked && !state.dragging) {
      refreshPreviewImage();
    }
    refreshStatus();
  }, 1000);
}

function renderVisionSnapshot(snap, guard, draft) {
  const modeMap = {
    simulator_ground_truth: "仿真直读",
    uia_native: "⚡ UIA 无障碍直读",
    vision_single_pass: "⚡ 视觉单次直出",
    vision_llm: "视觉大模型",
  };
  $("#visionParserMode").textContent = modeMap[snap.parser_mode] || snap.parser_mode || "-";
  const box = $("#visionResultBox");
  let html = `
    <div style="margin-bottom:8px;">
      <b>当前会话：</b>${esc(snap.chat_title || "（未识别）")}
      <span class="badge">${snap.is_group ? "群聊" : "私聊"}</span>
      <span class="badge ${snap.last_bubble_side === "left" ? "ok" : "warn"}">最新气泡：${
        snap.last_bubble_side === "left" ? "对方(左侧)" : snap.last_bubble_side === "right" ? "自己(右侧)" : "无"
      }</span>
    </div>
  `;
  (snap.messages || []).forEach((m) => {
    html += `<div class="bubble-item ${esc(m.side)}"><b>${esc(m.sender)}：</b>${esc(m.text)}</div>`;
  });
  if (guard) {
    html += `<div class="mt-sm"><b>风控判定：</b><span class="badge ${guard.allowed ? "ok" : "warn"}">${
      guard.allowed ? "允许回复" : "已拦截"
    }</span> ${esc(guard.reason)}</div>`;
  }
  if (draft) {
    html += `<div class="mt-sm" style="padding:8px;border-radius:8px;background:rgba(7,193,96,0.12);border:1px solid rgba(7,193,96,0.35);">
      <b>AI 回复草稿 (${esc(draft.source)})：</b><div style="margin-top:4px;">${esc(draft.reply)}</div>
    </div>`;
  }
  box.innerHTML = html;
}

// ---------- Interactive Visual ROI Calibration ----------
function setupCalibration() {
  const stage = $("#screenStage");
  const img = $("#screenPreviewImg");
  const dragRect = $("#dragRect");
  const hint = $("#calHint");

  const labels = {
    session_list: "在下方画面中「按住鼠标左键拖拽」框选左侧会话列表区域（含头像红点）",
    chat_header: "在下方画面中「按住鼠标左键拖拽」框选右侧顶部联系人/群名标题栏",
    chat_messages: "在下方画面中「按住鼠标左键拖拽」框选右侧聊天气泡滚动区域",
    input_box: "在下方画面中「单击一次」微信底部打字输入框中央位置",
    search_box: "在下方画面中「单击一次」微信左上角搜索框中央位置",
  };

  function cancelCal() {
    state.calibrationTarget = null;
    state.dragging = false;
    stage.classList.remove("calibrating");
    dragRect.classList.add("hidden");
    hint.classList.add("hidden");
    $$(".calibration-bar [data-cal]").forEach((b) => b.classList.remove("active-cal"));
  }

  $$(".calibration-bar [data-cal]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.cal;
      if (state.calibrationTarget === target) {
        cancelCal();
        return;
      }
      cancelCal();
      state.calibrationTarget = target;
      btn.classList.add("active-cal");
      stage.classList.add("calibrating");
      hint.textContent = labels[target] + "（再次点击按钮取消）";
      hint.classList.remove("hidden");
    });
  });

  function relCoords(e) {
    const rect = img.getBoundingClientRect();
    const x = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const y = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
    return { x, y, px: e.clientX - rect.left, py: e.clientY - rect.top, rect };
  }

  stage.addEventListener("mousedown", async (e) => {
    if (!state.calibrationTarget || !img.complete || img.naturalWidth === 0) return;
    e.preventDefault();
    const pt = relCoords(e);
    if (state.calibrationTarget === "input_box" || state.calibrationTarget === "search_box") {
      const target = state.calibrationTarget;
      await api("/api/config", {
        method: "PUT",
        body: JSON.stringify({ screen: { roi: { [target]: { x: +pt.x.toFixed(4), y: +pt.y.toFixed(4) } } } }),
      });
      showToast(`已校准「${target === "input_box" ? "输入框" : "搜索框"}」坐标`);
      cancelCal();
      refreshPreviewImage();
      return;
    }
    state.dragging = true;
    state.dragStart = pt;
    dragRect.style.left = `${pt.px}px`;
    dragRect.style.top = `${pt.py}px`;
    dragRect.style.width = "0px";
    dragRect.style.height = "0px";
    dragRect.classList.remove("hidden");
  });

  window.addEventListener("mousemove", (e) => {
    if (!state.dragging || !state.dragStart) return;
    const cur = relCoords(e);
    const x = Math.min(state.dragStart.px, cur.px);
    const y = Math.min(state.dragStart.py, cur.py);
    const w = Math.abs(cur.px - state.dragStart.px);
    const h = Math.abs(cur.py - state.dragStart.py);
    dragRect.style.left = `${x}px`;
    dragRect.style.top = `${y}px`;
    dragRect.style.width = `${w}px`;
    dragRect.style.height = `${h}px`;
  });

  window.addEventListener("mouseup", async (e) => {
    if (!state.dragging || !state.dragStart) return;
    const cur = relCoords(e);
    const x1 = Math.min(state.dragStart.x, cur.x);
    const y1 = Math.min(state.dragStart.y, cur.y);
    const w = Math.abs(cur.x - state.dragStart.x);
    const h = Math.abs(cur.y - state.dragStart.y);
    const target = state.calibrationTarget;
    cancelCal();
    if (w < 0.03 || h < 0.02) {
      showToast("框选区域太小，已忽略", true);
      return;
    }
    try {
      await api("/api/config", {
        method: "PUT",
        body: JSON.stringify({
          screen: {
            roi: {
              [target]: {
                x: +x1.toFixed(4),
                y: +y1.toFixed(4),
                w: +w.toFixed(4),
                h: +h.toFixed(4),
              },
            },
          },
        }),
      });
      showToast("识别区域已保存！");
      refreshPreviewImage();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("#applyPreset4x").addEventListener("click", async () => {
    await api("/api/config", { method: "PUT", body: JSON.stringify({ screen: { roi: state.presets.roi_presets.wechat_4x.roi } }) });
    showToast("已恢复微信 4.x 默认布局");
    refreshPreviewImage();
  });
  $("#applyPreset39").addEventListener("click", async () => {
    await api("/api/config", { method: "PUT", body: JSON.stringify({ screen: { roi: state.presets.roi_presets.wechat_39.roi } }) });
    showToast("已恢复微信 3.9.x 经典布局");
    refreshPreviewImage();
  });
}

// ---------- Live Logs & Messages ----------
async function refreshFeed() {
  try {
    const [msgs, logs] = await Promise.all([api("/api/messages?limit=30"), api("/api/logs?limit=30")]);
    const combined = [
      ...msgs.items.map((m) => ({
        ts: m.created_at,
        level: m.dry_run ? "warn" : "info",
        tag: m.role === "user" ? `收到 · ${m.chat_name}` : `${m.dry_run ? "演练草稿" : "已回复"} · ${m.chat_name}`,
        text: `${m.sender}: ${m.content}`,
      })),
      ...logs.items.map((l) => ({
        ts: l.created_at,
        level: l.level,
        tag: `日志 · ${l.category}${l.chat_name ? " · " + l.chat_name : ""}`,
        text: l.detail,
      })),
    ]
      .sort((a, b) => b.ts - a.ts)
      .slice(0, 45);

    const box = $("#liveFeedList");
    if (!combined.length) {
      box.innerHTML = `<div class="muted small">暂无消息或日志记录。</div>`;
      return;
    }
    box.innerHTML = combined
      .map(
        (it) => `<div class="feed-item ${esc(it.level)}">
          <div class="meta"><span>${esc(it.tag)}</span><span>${fmtTime(it.ts)}</span></div>
          <div>${esc(it.text)}</div>
        </div>`
      )
      .join("");
  } catch (_) {}
}

function setupSSE() {
  const es = new EventSource("/api/events");
  es.addEventListener("message", () => {
    refreshFeed();
    refreshStatus();
  });
  es.addEventListener("log", () => refreshFeed());
  es.addEventListener("snapshot", (e) => {
    try {
      renderVisionSnapshot(JSON.parse(e.data), null, null);
    } catch (_) {}
  });
  es.addEventListener("config_updated", () => {
    loadConfig();
    refreshStatus();
  });
  es.addEventListener("failsafe", (e) => {
    const d = JSON.parse(e.data || "{}");
    showToast(d.error || "已触发紧急安全熔断！", true);
    loadConfig();
    refreshStatus();
  });
}

// ---------- CRUD Tables ----------
async function loadRules() {
  const data = await api("/api/rules");
  const tb = $("#rulesTableBody");
  tb.innerHTML = data.items
    .map(
      (r) => `<tr>
        <td>${esc(r.name)}</td>
        <td><span class="badge">${esc(r.match_type)}</span></td>
        <td><code>${esc(r.pattern)}</code></td>
        <td>${esc(r.reply)}</td>
        <td><button class="btn btn-xs btn-danger" onclick="deleteRule(${r.id})">删除</button></td>
      </tr>`
    )
    .join("") || `<tr><td colspan="5" class="muted">暂无关键词规则</td></tr>`;
}

window.deleteRule = async (id) => {
  await api(`/api/rules/${id}`, { method: "DELETE" });
  showToast("已删除规则");
  loadRules();
};

async function loadContacts() {
  const data = await api("/api/contacts");
  const paused = data.paused_chats || {};
  const tb = $("#contactsTableBody");
  tb.innerHTML = data.items
    .map((c) => {
      const rem = paused[c.chat_name];
      const statusHtml = rem
        ? `<span class="badge warn">人工接管暂停 (${Math.ceil(rem / 60)}分)</span>`
        : c.enabled
        ? `<span class="badge ok">已启用</span>`
        : `<span class="badge">已关闭</span>`;
      const nameJs = encodeURIComponent(c.chat_name);
      return `<tr>
        <td><b>${esc(c.chat_name)}</b><div class="muted small">${esc(c.notes || "")}</div></td>
        <td>${c.is_group ? "群聊" : "私聊"}</td>
        <td style="max-width:320px;">${esc(c.persona || "沿用全局人设")}</td>
        <td>${statusHtml}</td>
        <td>
          <div class="btn-group">
            ${
              rem
                ? `<button class="btn btn-xs btn-primary" onclick="togglePause('${nameJs}', 0)">恢复托管</button>`
                : `<button class="btn btn-xs btn-ghost" onclick="togglePause('${nameJs}', 30)">暂停30分</button>`
            }
            <button class="btn btn-xs btn-ghost" onclick="clearMemory('${nameJs}')">清记忆</button>
            <button class="btn btn-xs btn-danger" onclick="deleteContact('${nameJs}')">删除</button>
          </div>
        </td>
      </tr>`;
    })
    .join("") || `<tr><td colspan="5" class="muted">暂无专属联系人配置</td></tr>`;
}

window.togglePause = async (encName, minutes) => {
  const chat_name = decodeURIComponent(encName);
  await api("/api/takeover/pause", { method: "POST", body: JSON.stringify({ chat_name, minutes }) });
  showToast(minutes > 0 ? `已暂停「${chat_name}」${minutes}分钟` : `已恢复「${chat_name}」`);
  loadContacts();
};

window.clearMemory = async (encName) => {
  const chat_name = decodeURIComponent(encName);
  const r = await api(`/api/messages/${encName}`, { method: "DELETE" });
  showToast(`已清空「${chat_name}」的 ${r.deleted} 条聊天记忆`);
  refreshFeed();
};

window.deleteContact = async (encName) => {
  await api(`/api/contacts/${encName}`, { method: "DELETE" });
  showToast("已删除联系人配置");
  loadContacts();
};

async function loadKnowledge() {
  const data = await api("/api/knowledge");
  const tb = $("#kbTableBody");
  tb.innerHTML = data.items
    .map(
      (d) => `<tr>
        <td><b>${esc(d.title)}</b></td>
        <td>${esc(d.tags || "-")}</td>
        <td style="max-width:440px;">${esc(d.content.slice(0, 140))}${d.content.length > 140 ? "..." : ""}</td>
        <td><button class="btn btn-xs btn-danger" onclick="deleteKb(${d.id})">删除</button></td>
      </tr>`
    )
    .join("") || `<tr><td colspan="4" class="muted">暂无知识库条目</td></tr>`;
}

window.deleteKb = async (id) => {
  await api(`/api/knowledge/${id}`, { method: "DELETE" });
  showToast("已删除知识条目");
  loadKnowledge();
};

async function loadSchedules() {
  const data = await api("/api/schedules");
  const tb = $("#schedTableBody");
  tb.innerHTML = data.items
    .map(
      (s) => `<tr>
        <td>${esc(s.name)}</td>
        <td>${esc(s.chat_name)}</td>
        <td><code>${esc(s.send_time)}</code></td>
        <td>${esc(s.message)} ${s.use_ai_rewrite ? '<span class="badge">AI润色</span>' : ""}</td>
        <td>${esc(s.last_sent_date || "尚未发送")}</td>
        <td>
          <div class="btn-group">
            <button class="btn btn-xs btn-accent" onclick="runSchedNow(${s.id})">立即试发</button>
            <button class="btn btn-xs btn-danger" onclick="deleteSched(${s.id})">删除</button>
          </div>
        </td>
      </tr>`
    )
    .join("") || `<tr><td colspan="6" class="muted">暂无定时任务</td></tr>`;
}

window.runSchedNow = async (id) => {
  try {
    const r = await api(`/api/schedules/${id}/run`, { method: "POST" });
    showToast(r.dry_run ? "演练模式已生成草稿（未实际发送）" : "定时消息已发送！");
    refreshFeed();
  } catch (e) {
    showToast(e.message, true);
  }
};

window.deleteSched = async (id) => {
  await api(`/api/schedules/${id}`, { method: "DELETE" });
  showToast("已删除定时任务");
  loadSchedules();
};

// ---------- Wire All Actions ----------
function bindActions() {
  // Master toggle
  $("#masterToggleBtn").addEventListener("click", async () => {
    const nextEnabled = !state.config.safety.enabled;
    const res = await api("/api/config", { method: "PUT", body: JSON.stringify({ safety: { enabled: nextEnabled } }) });
    state.config = res.config;
    renderConfigToUI(res.config);
    refreshStatus();
    showToast(nextEnabled ? "已开启实时截屏自动托管" : "已暂停自动托管");
  });

  // Dry run toggle
  $("#dryRunToggle").addEventListener("change", async (e) => {
    const dryRun = e.target.checked;
    if (!dryRun) {
      const ok = confirm(
        "确认关闭「演练模式」并启用真实自动发送吗？\n\n开启后程序会在白名单会话收到新消息时自动移动鼠标点击微信输入框并发送回复。\n随时将鼠标甩至屏幕左上角 (0,0) 可紧急熔断！"
      );
      if (!ok) {
        e.target.checked = true;
        return;
      }
    }
    const res = await api("/api/config", { method: "PUT", body: JSON.stringify({ safety: { dry_run: dryRun } }) });
    state.config = res.config;
    renderConfigToUI(res.config);
    refreshStatus();
    showToast(dryRun ? "已切回安全演练模式（只看不发）" : "已切换为真实自动发送模式！");
  });

  // Emergency stop
  $("#emergencyStopBtn").addEventListener("click", async () => {
    const res = await api("/api/emergency-stop", { method: "POST" });
    state.config = res.config;
    renderConfigToUI(res.config);
    refreshStatus();
    showToast("已执行紧急停止！托管关闭并切回演练模式", true);
  });

  // Source mode switch
  $("#sourceModeSelect").addEventListener("change", async (e) => {
    const mode = e.target.value;
    const res = await api("/api/config", { method: "PUT", body: JSON.stringify({ screen: { source_mode: mode } }) });
    state.config = res.config;
    renderConfigToUI(res.config);
    refreshEnv();
    refreshPreviewImage();
    showToast(`模式已切换为：${e.target.options[e.target.selectedIndex].text}`);
  });

  $("#saveCustomRegionBtn").addEventListener("click", async () => {
    const reg = [+$("#regLeft").value, +$("#regTop").value, +$("#regRight").value, +$("#regBottom").value];
    const res = await api("/api/config", { method: "PUT", body: JSON.stringify({ screen: { custom_region: reg } }) });
    state.config = res.config;
    refreshPreviewImage();
    showToast("自定义截屏区域已保存");
  });

  $("#refreshEnvBtn").addEventListener("click", refreshEnv);
  $("#refreshFrameBtn").addEventListener("click", refreshPreviewImage);
  $("#showOverlayToggle").addEventListener("change", refreshPreviewImage);
  $("#refreshLogsBtn").addEventListener("click", refreshFeed);

  // One-shot inspect
  $("#inspectOnceBtn").addEventListener("click", async () => {
    const btn = $("#inspectOnceBtn");
    btn.disabled = true;
    btn.textContent = "视觉识别中...";
    try {
      const r = await api("/api/screen/inspect", {
        method: "POST",
        body: JSON.stringify({ draft_reply: true, send_if_allowed: false }),
      });
      renderVisionSnapshot(r.snapshot, r.guard, r.draft);
      showToast("已完成单次截屏视觉识别！");
      refreshPreviewImage();
    } catch (e) {
      showToast(e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "立即截屏并 AI 识别";
    }
  });

  // Simulator
  $("#switchToSimBtn").addEventListener("click", async () => {
    const res = await api("/api/config", { method: "PUT", body: JSON.stringify({ screen: { source_mode: "simulator" } }) });
    state.config = res.config;
    renderConfigToUI(res.config);
    refreshPreviewImage();
    showToast("已切换至内置仿真微信源！");
  });

  async function runSim(autoReplyNow) {
    try {
      const r = await api("/api/simulator/receive", {
        method: "POST",
        body: JSON.stringify({
          chat_name: $("#simChatName").value,
          sender: $("#simSender").value,
          content: $("#simContent").value,
          is_group: $("#simIsGroup").checked,
          as_unread: $("#simAsUnread").checked,
          auto_reply_now: autoReplyNow,
        }),
      });
      const box = $("#simResultBox");
      box.classList.remove("hidden");
      box.textContent = JSON.stringify(r, null, 2);
      refreshPreviewImage();
      refreshFeed();
      showToast(autoReplyNow ? "已完成仿真消息触发" : "已写入仿真微信画面");
    } catch (e) {
      showToast(e.message, true);
    }
  }
  $("#simSendOnlyBtn").addEventListener("click", () => runSim(false));
  $("#simSendAndReplyBtn").addEventListener("click", () => runSim(true));

  $("#manualSendBtn").addEventListener("click", async () => {
    try {
      const r = await api("/api/manual/send", {
        method: "POST",
        body: JSON.stringify({
          chat_name: $("#manualChatName").value,
          message: $("#manualMessage").value,
          use_search: $("#manualUseSearch").checked,
        }),
      });
      const box = $("#manualResultBox");
      box.classList.remove("hidden");
      box.textContent = JSON.stringify(r, null, 2);
      showToast(r.dry_run ? "演练模式已记录草稿（未实际键鼠发送）" : "已向微信窗口发送测试消息！");
      refreshFeed();
    } catch (e) {
      showToast(e.message, true);
    }
  });

  // Models & Rules
  $("#useSeparateChat").addEventListener("change", (e) => {
    $("#separateChatFields").style.opacity = e.target.checked ? "1" : "0.45";
  });

  $("#saveModelsBtn").addEventListener("click", async () => {
    try {
      const nicks = $("#myNicknames").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
      const res = await api("/api/config", {
        method: "PUT",
        body: JSON.stringify({
          screen: { vision_max_width: +$("#visionMaxWidth").value },
          ai: {
            vision: {
              preset: $("#visionPreset").value,
              base_url: $("#visionBaseUrl").value.trim(),
              model: $("#visionModel").value.trim(),
              api_key: $("#visionApiKey").value.trim(),
              temperature: +$("#visionTemp").value,
            },
            single_pass_vision_reply: $("#singlePassVisionReply").checked,
            use_separate_chat_model: $("#useSeparateChat").checked,
            chat: {
              preset: $("#chatPreset").value,
              base_url: $("#chatBaseUrl").value.trim(),
              model: $("#chatModel").value.trim(),
              api_key: $("#chatApiKey").value.trim(),
            },
            system_prompt: $("#globalSystemPrompt").value.trim(),
            my_nicknames: nicks.length ? nicks : ["我"],
            history_turns: +$("#historyTurns").value,
            enable_knowledge_rag: $("#enableKnowledgeRag").checked,
          },
        }),
      });
      state.config = res.config;
      renderConfigToUI(res.config);
      showToast("模型与人设配置已保存！");
    } catch (e) {
      showToast(e.message, true);
    }
  });

  async function testEndpoint(kind) {
    const out = kind === "vision" ? $("#visionTestResult") : $("#chatTestResult");
    out.textContent = "正在测试连通性...";
    try {
      const payload =
        kind === "vision"
          ? {
              kind: "vision",
              preset: $("#visionPreset").value,
              base_url: $("#visionBaseUrl").value.trim(),
              model: $("#visionModel").value.trim(),
              api_key: $("#visionApiKey").value.trim(),
            }
          : {
              kind: "chat",
              preset: $("#chatPreset").value,
              base_url: $("#chatBaseUrl").value.trim(),
              model: $("#chatModel").value.trim(),
              api_key: $("#chatApiKey").value.trim(),
            };
      const r = await api("/api/llm/test", { method: "POST", body: JSON.stringify(payload) });
      out.style.color = "#86efac";
      out.textContent = `✅ 连接成功 (${r.latency_ms}ms) · 模型回复：${r.reply}`;
    } catch (e) {
      out.style.color = "#fca5a5";
      out.textContent = `❌ 连接失败：${e.message}`;
    }
  }
  $("#testVisionBtn").addEventListener("click", () => testEndpoint("vision"));
  $("#testChatBtn").addEventListener("click", () => testEndpoint("chat"));

  $("#addRuleBtn").addEventListener("click", async () => {
    try {
      await api("/api/rules", {
        method: "POST",
        body: JSON.stringify({
          name: $("#ruleName").value || "快捷规则",
          match_type: $("#ruleMatchType").value,
          pattern: $("#rulePattern").value,
          reply: $("#ruleReply").value,
        }),
      });
      $("#ruleName").value = "";
      $("#rulePattern").value = "";
      $("#ruleReply").value = "";
      showToast("规则已添加");
      loadRules();
    } catch (e) {
      showToast(e.message, true);
    }
  });

  // Contacts & Access
  $("#saveAccessBtn").addEventListener("click", async () => {
    const accessMode = $('input[name="accessMode"]:checked')?.value || "whitelist";
    const whitelist = $("#whitelistInput").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const blacklist = $("#blacklistInput").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const res = await api("/api/config", {
      method: "PUT",
      body: JSON.stringify({ safety: { access_mode: accessMode, whitelist, blacklist } }),
    });
    state.config = res.config;
    showToast("黑白名单设置已保存");
  });

  $("#saveContactBtn").addEventListener("click", async () => {
    try {
      await api("/api/contacts", {
        method: "POST",
        body: JSON.stringify({
          chat_name: $("#contactChatName").value,
          notes: $("#contactNotes").value,
          is_group: $("#contactIsGroup").checked,
          persona: $("#contactPersona").value,
          enabled: true,
        }),
      });
      $("#contactChatName").value = "";
      $("#contactNotes").value = "";
      $("#contactPersona").value = "";
      showToast("联系人专属人设已保存");
      loadContacts();
    } catch (e) {
      showToast(e.message, true);
    }
  });

  // Knowledge base
  $("#addKbBtn").addEventListener("click", async () => {
    try {
      await api("/api/knowledge", {
        method: "POST",
        body: JSON.stringify({
          title: $("#kbTitle").value,
          tags: $("#kbTags").value,
          content: $("#kbContent").value,
        }),
      });
      $("#kbTitle").value = "";
      $("#kbTags").value = "";
      $("#kbContent").value = "";
      showToast("知识条目已存入");
      loadKnowledge();
    } catch (e) {
      showToast(e.message, true);
    }
  });

  $("#kbFileInput").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const text = await file.text();
    await api("/api/knowledge", {
      method: "POST",
      body: JSON.stringify({ title: file.name, tags: "导入文件", content: text }),
    });
    e.target.value = "";
    showToast(`已导入知识文件：${file.name}`);
    loadKnowledge();
  });

  $("#kbSearchBtn").addEventListener("click", async () => {
    const r = await api("/api/knowledge/search", {
      method: "POST",
      body: JSON.stringify({ query: $("#kbSearchQuery").value }),
    });
    const out = $("#kbSearchResults");
    if (!r.hits.length) {
      out.innerHTML = `<div class="muted small">未命中相关知识片段。</div>`;
      return;
    }
    out.innerHTML = r.hits
      .map(
        (h) => `<div class="feed-item">
          <div class="meta"><b>${esc(h.title)}</b><span>相关度 ${h.score}</span></div>
          <div>${esc(h.content)}</div>
        </div>`
      )
      .join("");
  });

  // Speed profile 1-click presets
  async function applySpeedProfile(key) {
    const prof = state.presets?.speed_profiles?.[key];
    if (!prof) return;
    const res = await api("/api/config", { method: "PUT", body: JSON.stringify(prof.patch) });
    state.config = res.config;
    renderConfigToUI(res.config);
    showToast(`已切换为「${prof.name}」：${prof.desc}`);
  }
  $("#speedTurboBtn").addEventListener("click", () => applySpeedProfile("turbo"));
  $("#speedBalancedBtn").addEventListener("click", () => applySpeedProfile("balanced"));
  $("#speedCautiousBtn").addEventListener("click", () => applySpeedProfile("cautious"));

  // Safety & Schedules
  $("#saveSafetyBtn").addEventListener("click", async () => {
    try {
      const blocked = $("#blockedKeywords").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
      const groupKws = $("#groupTriggerKeywords").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
      const res = await api("/api/config", {
        method: "PUT",
        body: JSON.stringify({
          screen: {
            poll_interval_sec: +$("#pollIntervalSec").value,
            diff_threshold: +$("#diffThreshold").value,
            send_hotkey: $("#sendHotkey").value,
            auto_click_unread: $("#autoClickUnread").checked,
            user_idle_guard_sec: +$("#userIdleGuardSec").value,
            corner_failsafe: $("#cornerFailsafe").checked,
          },
          safety: {
            debounce_sec: +$("#debounceSec").value,
            min_delay_sec: +$("#minDelaySec").value,
            max_delay_sec: +$("#maxDelaySec").value,
            max_replies_per_minute_per_chat: +$("#maxPerMin").value,
            max_replies_per_day_global: +$("#maxPerDay").value,
            human_takeover_pause_min: +$("#takeoverMin").value,
            blocked_keywords: blocked,
            split_long_reply: $("#splitLongReply").checked,
            group_require_mention: $("#groupRequireMention").checked,
            group_trigger_keywords: groupKws,
            quiet_hours_enabled: $("#quietHoursEnabled").checked,
            quiet_start: $("#quietStart").value,
            quiet_end: $("#quietEnd").value,
            proactive_enabled: $("#proactiveEnabled").checked,
            proactive_target_chat: $("#proactiveTarget").value.trim() || "文件传输助手",
            proactive_interval_sec: +$("#proactiveInterval").value,
            proactive_max_consecutive: +$("#proactiveMaxConsec").value,
            proactive_prompt: $("#proactivePrompt").value.trim(),
          },
        }),
      });
      state.config = res.config;
      renderConfigToUI(res.config);
      showToast("风控与截屏参数已保存！");
    } catch (e) {
      showToast(e.message, true);
    }
  });

  $("#addSchedBtn").addEventListener("click", async () => {
    try {
      await api("/api/schedules", {
        method: "POST",
        body: JSON.stringify({
          name: $("#schedName").value || "定时消息",
          chat_name: $("#schedChat").value,
          send_time: $("#schedTime").value,
          message: $("#schedMsg").value,
          use_ai_rewrite: $("#schedAiRewrite").checked,
        }),
      });
      $("#schedName").value = "";
      $("#schedChat").value = "";
      $("#schedMsg").value = "";
      showToast("定时任务已添加");
      loadSchedules();
    } catch (e) {
      showToast(e.message, true);
    }
  });
}

// ---------- Boot ----------
async function init() {
  setupTabs();
  setupCalibration();
  bindActions();
  await loadPresets();
  await loadConfig();
  await Promise.all([
    refreshEnv(),
    refreshStatus(),
    refreshPreviewImage(),
    refreshFeed(),
    loadRules(),
    loadContacts(),
    loadKnowledge(),
    loadSchedules(),
  ]);
  setupSSE();
  startPreviewLoop();
}

init();
