/* 地图双 PVC 快照演练页前端（原生 JS，无外部依赖） */
"use strict";

const $ = (id) => document.getElementById(id);
const state = { data: null, selectedGid: null, expandedGid: null, liveMosaicKey: null, trialKey: null };

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}
function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}
function fmtMs(ms) {
  if (ms == null) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}
function shortTime(iso) {
  if (!iso) return "—";
  const m = iso.match(/T(\d\d:\d\d:\d\d)/);
  return m ? m[1] : iso;
}
function toast(msg, kind = "info", ttl = 4200) {
  const wrap = $("toast-wrap");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .3s"; setTimeout(() => el.remove(), 320); }, ttl);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let body = null;
  try { body = await resp.json(); } catch (_) { /* non-json */ }
  if (!resp.ok || (body && body.ok === false)) {
    const err = new Error((body && body.error) || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.code = body && body.error_code;
    err.body = body;
    throw err;
  }
  return body;
}

// ---------------------------------------------------------------------------
// 渲染：卷卡片
// ---------------------------------------------------------------------------
function renderVolumes(d) {
  const t = d.volumes.tiles, ix = d.volumes.index;
  $("tiles-path").textContent = `${t.path} （独立挂载卷）`;
  $("index-path").textContent = `${ix.path} （独立挂载卷）`;

  $("tiles-current").textContent = t.current ? t.current.version : "—";
  $("tiles-count").textContent = t.current ? `${t.current.tile_count} 张` : "—";
  $("tiles-bytes").textContent = t.current ? fmtBytes(t.current.tiles_bytes) : "—";

  $("index-current").textContent = ix.current ? ix.current.version : "—";
  $("index-count").textContent = ix.current ? `${ix.current.tile_count} 条` : "—";
  const pub = d.publishes.find((p) => p.version === (ix.current && ix.current.version));
  $("index-bytes").textContent = pub ? fmtBytes(pub.index_bytes) : "—";
  $("index-sha").textContent = ix.current && ix.current.index_sha256 ? ix.current.index_sha256.slice(0, 12) : "—";
  $("index-pointer-preview").textContent = ix.current ? JSON.stringify(ix.current, null, 2) : "尚未发布";

  // 在线瓦片马赛克：z=2 的 4×4
  const key = `live-${t.current ? t.current.version : "none"}`;
  if (state.liveMosaicKey !== key) {
    state.liveMosaicKey = key;
    const box = $("live-mosaic-tiles");
    box.innerHTML = "";
    if (!t.current) { box.innerHTML = '<span class="muted" style="grid-column:1/-1;padding:10px">暂无瓦片</span>'; return; }
    for (let x = 0; x < 4; x++) for (let y = 0; y < 4; y++) {
      const img = document.createElement("img");
      img.loading = "lazy";
      img.title = `${t.current.version} · 2/${x}/${y}.png`;
      img.src = `/api/live/tiles/2/${x}/${y}.png?v=${encodeURIComponent(t.current.version)}`;
      box.appendChild(img);
    }
  }
}

// ---------------------------------------------------------------------------
// 渲染：发布历史
// ---------------------------------------------------------------------------
function renderPublishes(d) {
  const rows = $("publish-rows");
  const pubs = [...d.publishes].reverse().slice(0, 30);
  if (!pubs.length) {
    rows.innerHTML = '<tr><td colspan="5" class="muted">尚无发布</td></tr>';
    return;
  }
  rows.innerHTML = pubs.map((p) => `
    <tr>
      <td class="mono"><b>${esc(p.version)}</b></td>
      <td class="mono muted">${esc(shortTime(p.published_at))}</td>
      <td>${p.tile_count}</td>
      <td>${fmtBytes(p.total_bytes)}</td>
      <td class="mono muted" title="${esc(p.index_sha256)}">${esc(p.index_sha256.slice(0, 12))}…</td>
    </tr>`).join("");
}

// ---------------------------------------------------------------------------
// 渲染：快照组列表
// ---------------------------------------------------------------------------
function volCell(v) {
  if (!v) return '<span class="vol-wait">等待中…</span>';
  if (v.ok) return `<span class="vol-ok">✓ ${fmtMs(v.duration_ms)} · ${fmtBytes(v.bytes)}</span>`;
  return `<span class="vol-fail">✗ ${esc(v.error_code || "失败")}</span>`;
}
function stopCell(g) {
  const s = g.stop || {};
  const ms = s.duration_ms != null ? s.duration_ms : s.duration_ms_live;
  if (ms == null) return '<span class="muted">—</span>';
  const cap = s.capped ? ' <span class="status-pill st-failed">到点</span>' : "";
  return `<span class="mono">${fmtMs(ms)}</span>${cap}`;
}
function statusPill(g) {
  if (g.status === "completed") return '<span class="status-pill st-completed">● 已完成</span>';
  if (g.status === "failed") return `<span class="status-pill st-failed" title="${esc(g.error || "")}">● 失败</span>`;
  return '<span class="status-pill st-running">● 进行中</span>';
}

function renderGroups(d) {
  const rows = $("group-rows");
  const groups = d.groups;
  if (!groups.length) {
    rows.innerHTML = '<tr><td colspan="8" class="muted">还没有快照组</td></tr>';
  } else {
    rows.innerHTML = groups.map((g) => {
      const canRead = g.status === "completed" && g.readable;
      const detailOpen = state.expandedGid === g.id;
      const row = `
        <tr>
          <td class="mono"><a href="#" data-expand="${esc(g.id)}" style="color:var(--info);text-decoration:none"><b>${esc(g.id)}</b></a><br>
              <span class="muted" style="font-size:11px">${esc(shortTime(g.created_at))}</span></td>
          <td>${statusPill(g)}</td>
          <td class="mono">${g.pinned_version ? `<b>${esc(g.pinned_version)}</b>` : `<span class="muted">目标 ${esc(g.target_version || "—")}</span>`}</td>
          <td>${stopCell(g)}</td>
          <td>${volCell(g.volumes.tiles)}</td>
          <td>${volCell(g.volumes.index)}</td>
          <td class="mono">${fmtBytes(g.bytes ? g.bytes.copied_total : 0)}</td>
          <td style="white-space:nowrap">
            <button class="btn btn-secondary btn-sm" data-read="${esc(g.id)}" ${canRead ? "" : "disabled"}>试读</button>
            <button class="btn btn-ghost btn-sm" data-expand="${esc(g.id)}">日志</button>
          </td>
        </tr>`;
      const detail = detailOpen ? `
        <tr class="detail-row"><td colspan="8" style="background:rgba(11,15,26,.6)">
          <div class="group-detail">${renderGroupDetail(g)}</div>
        </td></tr>` : "";
      return row + detail;
    }).join("");
  }

  // 试读下拉：仅在选项集合变化时重建，避免打断选择
  const sel = $("read-group-select");
  const sig = groups.map((g) => `${g.id}:${g.status}:${g.readable ? 1 : 0}`).join("|");
  if (sel.dataset.sig !== sig) {
    sel.dataset.sig = sig;
    sel.innerHTML = groups.map((g) => {
      const label = `${g.id} · ${g.pinned_version || g.target_version || "—"} · ${
        g.status === "completed" ? "可试读" : g.status === "failed" ? `失败(${g.error_code || ""})` : "进行中"}`;
      return `<option value="${esc(g.id)}">${esc(label)}</option>`;
    }).join("");
    if (state.selectedGid && groups.some((g) => g.id === state.selectedGid)) sel.value = state.selectedGid;
    else if (groups.length) { state.selectedGid = groups[0].id; sel.value = state.selectedGid; }
  }
  if (state.selectedGid) sel.value = state.selectedGid;

  $("stat-peak").textContent = `中间副本峰值：${fmtBytes(d.stats.peak_intermediate_bytes)}`;
  $("stat-current").textContent = `当前中间副本：${fmtBytes(d.stats.current_intermediate_bytes)}`;
}

function renderGroupDetail(g) {
  const events = (g.events || []).map((e) =>
    `<div class="event-item ${esc(e.level)}"><span class="t">${esc(shortTime(e.t))}</span><span>${esc(e.msg)}</span></div>`
  ).join("");
  let ver = "";
  if (g.verification) {
    const v = g.verification;
    ver = `<pre class="json-preview" style="max-height:180px;margin-top:8px">${esc(JSON.stringify(v, null, 2))}</pre>`;
  }
  const err = g.error ? `<div class="reason-box ${g.status === "failed" ? "reason-fail" : "reason-ok"}">${esc(g.error)}</div>` : "";
  return `${err}<div class="event-log" style="max-height:220px">${events}</div>${ver}`;
}

// ---------------------------------------------------------------------------
// 渲染：事件流 / 顶部状态
// ---------------------------------------------------------------------------
function renderEvents(d) {
  $("event-log").innerHTML = d.events.slice().reverse().map((e) => `
    <div class="event-item ${esc(e.level)}">
      <span class="t">${esc(shortTime(e.t))}</span><span>${esc(e.msg)}</span>
    </div>`).join("");
}
function renderTopStatus(d) {
  const hb = $("health-badge");
  const r = d.readiness;
  if (r && r.state === "ready") {
    hb.className = "badge badge-ok";
    hb.textContent = `就绪 · ${r.version} 核验通过（${Math.round(r.verified_age_ms || 0)}ms 前）`;
  } else if (r && (r.state === "publish_in_progress" || r.state === "verification_running")) {
    hb.className = "badge badge-warn";
    hb.textContent = `未就绪 · ${r.message}`;
  } else if (r) {
    hb.className = "badge badge-err";
    hb.textContent = `未就绪 · ${r.message}`;
  } else {
    hb.className = "badge badge-ok"; hb.textContent = "服务在线";
  }
  const sb = $("stop-badge");
  if (d.stop && d.stop.active) {
    sb.className = "badge badge-stop";
    sb.textContent = `停写中 ${fmtMs(d.stop.duration_ms_live)} · 上限 ${d.stop.limit_s}s`;
  } else if (d.stop && d.stop.forced) {
    sb.className = "badge badge-warn";
    sb.textContent = `上次停写到点恢复（${fmtMs(d.stop.duration_ms)}）`;
  } else {
    sb.className = "badge badge-idle";
    sb.textContent = "写入正常";
  }
}

// ---------------------------------------------------------------------------
// 渲染：就绪探针核验
// ---------------------------------------------------------------------------
function renderReadiness(d) {
  const r = d.readiness;
  if (!r) return;

  const tag = $("ready-tag");
  const ready = r.state === "ready";
  tag.className = `tag ${ready ? "st-ready" : "st-notready"}`;
  tag.textContent = ready ? "就绪 200" : "未就绪 503";

  $("ready-version").textContent = `受检版本：${r.version || "—"}`;
  const age = r.verified_age_ms;
  $("ready-age").textContent = `核验龄：${
    age == null ? "—" : `${age.toFixed(0)}ms / ${r.fresh_window_s}s`}`;

  const reason = $("ready-reason");
  reason.className = `reason-box ${
    ready ? "reason-ok" : (r.state === "verification_running" || r.state === "publish_in_progress") ? "reason-warn" : "reason-fail"}`;
  reason.innerHTML = `<b>${esc(r.state)}</b> · ${esc(r.message)}` +
    (r.publishing ? ' <span class="status-pill st-running">发布进行中</span>' : "");

  const latest = r.latest;
  $("ready-round").textContent = latest
    ? `#${latest.round_id} · ${latest.version} · ${latest.ok ? "通过" : "未通过"}${
        latest.finished_at ? ` · ${shortTime(latest.finished_at)}` : " · 进行中"}`
    : "—";
  $("ready-duration").textContent = latest && latest.duration_ms != null
    ? `核验 ${fmtMs(latest.duration_ms)}` : "—";

  const c = latest ? (latest.checks || {}) : {};
  $("ready-index").textContent = c.index_sha256
    ? `${c.index_sha256.slice(0, 12)}… ${c.index_sha_match ? "= 台账" : "≠ 台账"}${
        c.index_present ? "" : "（缺失）"}`
    : "—";
  $("ready-tiles").textContent = c.tiles_total
    ? `${c.tiles_ok || 0}/${c.tiles_total} 通过${
        (c.mismatches || []).length ? ` · ${c.mismatches.length} 处不符` : ""}`
    : "—";

  const ps = r.stats || {};
  $("ready-probes").textContent =
    `探针 ${ps.probes_total || 0}（200 ${ps.probes_ready || 0} / 503 ${ps.probes_not_ready || 0}）` +
    ` · 共用轮次 ${ps.probes_shared_round || 0} · 轮次 ${ps.rounds_started || 0}`;
  const lp = r.last_probe;
  $("ready-last-probe").textContent = lp
    ? `${lp.status} · ${lp.reason} · ${fmtMs(lp.elapsed_ms)} · 轮 #${lp.round_id ?? "—"}`
    : "—";

  const checksPreview = latest && latest.finished_at
    ? {
        round_id: latest.round_id,
        version: latest.version,
        ok: latest.ok,
        error_code: latest.error_code,
        error: latest.error,
        pointers: { tiles: c.tiles_pointer_version, index: c.index_pointer_version },
        index_sha256: c.index_sha256,
        index_sha_match: c.index_sha_match,
        tiles_ok: c.tiles_ok,
        tiles_total: c.tiles_total,
        mismatches: c.mismatches,
        injection: latest.injection,
      }
    : { note: "尚无已完成的核验轮次" };
  $("ready-checks-preview").textContent = JSON.stringify(checksPreview, null, 2);

  const pending = r.pending_injection || {};
  const applied = r.last_applied_injection;
  $("ready-inject-hint").innerHTML = pending.delay_ms || pending.tile_read_fault
    ? `已挂起：延时 <b>${Math.round(pending.delay_ms)}ms</b>，读故障 <b>${pending.tile_read_fault ? "开" : "关"}</b>（等待下一轮消费）`
    : applied
      ? `上一轮注入：延时 <b>${Math.round(applied.delay_ms || 0)}ms</b>，读故障 <b>${applied.tile_read_fault ? "开" : "关"}</b>（轮 #${applied.round_id}，已清空）`
      : "注入只作用于下一轮核验，轮次结束即清空；失败轮次结束后，后续探针会自动触发新一轮并恢复。";
}

function render(d) {
  state.data = d;
  renderTopStatus(d);
  renderReadiness(d);
  renderVolumes(d);
  renderPublishes(d);
  renderGroups(d);
  renderEvents(d);
}

async function poll() {
  try {
    const d = await api("/api/state");
    render(d);
  } catch (e) {
    const hb = $("health-badge");
    hb.className = "badge badge-err"; hb.textContent = "服务不可达";
  }
}

// ---------------------------------------------------------------------------
// 试读
// ---------------------------------------------------------------------------
async function trialRead(gid) {
  const box = $("trial-result");
  box.innerHTML = '<div class="trial-empty">正在从快照组副本读取索引与瓦片…</div>';
  try {
    const { trial_read: tr } = await api(`/api/groups/${encodeURIComponent(gid)}/trial-read`);
    state.trialKey = `${gid}:${tr.pinned_version}`;
    const v = tr.verification || {};
    const checks = [
      [v.index_present, "组副本中存在索引文件"],
      [v.index_version_match, `索引版本 = 固定版本 ${tr.pinned_version}`],
      [v.index_sha_match !== false, "索引 SHA256 与发布台账一致"],
      [v.tiles_checked === v.tiles_total && v.tiles_ok === v.tiles_total,
        `瓦片校验 ${v.tiles_ok || 0}/${v.tiles_total}（大小 + SHA256）`],
    ];
    const groupTiles = tr.tiles.map((t) =>
      `<img loading="lazy" title="${esc(t.path)}" src="${esc(t.url)}">`).join("");
    const liveTiles = tr.tiles.map((t) =>
      `<img loading="lazy" title="在线当前 ${esc(t.path)}" src="/api/live/tiles/${t.path}">`).join("");
    box.innerHTML = `
      <div class="trial-head">
        <span class="status-pill st-completed">${esc(tr.group_id)} 可试读</span>
        <span class="stat-pill">固定版本 <b class="mono">${esc(tr.pinned_version)}</b></span>
        <span class="stat-pill">停写时长 ${fmtMs(tr.stop.duration_ms)}${tr.stop.capped ? "（到点）" : ""}</span>
        <span class="stat-pill">组副本 ${fmtBytes(tr.bytes.snapshot_total)}</span>
      </div>
      <div class="reason-box reason-ok">✅ 本次试读的索引与全部瓦片均只来自快照组 <b>${esc(tr.group_id)}</b> 的副本，且同属快照发起时最后一次完成的发布 <b>${esc(tr.pinned_version)}</b>。</div>
      <ul class="check-list">
        ${checks.map(([ok, label]) => `<li><span class="${ok ? "check-ok" : "check-bad"}">${ok ? "✓" : "✗"}</span><span>${esc(label)}</span></li>`).join("")}
      </ul>
      <div class="trial-cols">
        <div class="trial-col">
          <h3>快照组副本（${esc(tr.pinned_version)}，${tr.tiles.length} 张）</h3>
          <div class="trial-mosaic-wrap">${groupTiles}</div>
        </div>
        <div class="trial-col">
          <h3>在线卷当前版本（对照；若期间有新发布，颜色/内容不同）</h3>
          <div class="trial-mosaic-wrap">${liveTiles}</div>
        </div>
      </div>
      <h3 style="font-size:13px;color:var(--muted);margin:10px 0 4px">索引清单摘要</h3>
      <pre class="json-preview">${esc(JSON.stringify({
        version: tr.index.version,
        published_at: tr.index.published_at,
        tile_count: tr.index.tile_count,
        tiles_bytes: tr.index.tiles_bytes,
        max_zoom: tr.index.max_zoom,
        index_sha256: v.index_sha256,
      }, null, 2))}</pre>`;
  } catch (e) {
    box.innerHTML = `
      <div class="reason-box reason-fail">
        <b>快照组 ${esc(gid)} 不可试读</b><br>${esc(e.message)}
        <div style="margin-top:6px;color:#fecaca">旧的已完成快照组仍可在上方下拉中选择并正常试读，不受失败组影响。</div>
      </div>`;
    toast(`${gid} 不可试读：${e.message}`, "err", 6000);
  }
}

// ---------------------------------------------------------------------------
// 事件绑定
// ---------------------------------------------------------------------------
$("btn-publish").addEventListener("click", async () => {
  const btn = $("btn-publish");
  btn.disabled = true;
  try {
    const slow = Number($("publish-slow").value) || 0;
    const { publish } = await api("/api/publish", { method: "POST", body: JSON.stringify({ slow_ms: slow }) });
    toast(`已发布 ${publish.version}（${publish.tile_count} 张瓦片，${fmtBytes(publish.total_bytes)}）`, "ok");
    await poll();
  } catch (e) {
    toast(`发布被拒绝：${e.message}`, e.code === "write_stopped" ? "warn" : "err", 6000);
  } finally { btn.disabled = false; }
});

$("btn-snapshot").addEventListener("click", async () => {
  const btn = $("btn-snapshot");
  const payload = {
    stop_limit_s: Number($("stop-limit").value) || 8,
    pin_delay_s: Number($("pin-delay").value) || 0,
    volumes: {
      tiles: { duration_s: Number($("tiles-duration").value) || 0, fail: $("tiles-fail").checked },
      index: { duration_s: Number($("index-duration").value) || 0, fail: $("index-fail").checked },
    },
  };
  btn.disabled = true;
  try {
    const { group } = await api("/api/groups", { method: "POST", body: JSON.stringify(payload) });
    state.selectedGid = group.id;
    toast(`快照组 ${group.id} 已发起：固定目标 ${group.target_version}，停写上限 ${payload.stop_limit_s}s`, "ok");
    await poll();
  } catch (e) {
    toast(`发起快照失败：${e.message}`, "err", 6000);
  } finally { btn.disabled = false; }
});

$("btn-trial-read").addEventListener("click", () => {
  const gid = $("read-group-select").value;
  if (gid) { state.selectedGid = gid; trialRead(gid); }
});
$("read-group-select").addEventListener("change", (e) => { state.selectedGid = e.target.value; });
$("btn-refresh").addEventListener("click", poll);

// 就绪核验的一次性注入 / 立即核验
$("btn-ready-apply").addEventListener("click", async () => {
  try {
    const pending = await api("/api/readiness/injection", {
      method: "POST",
      body: JSON.stringify({
        delay_ms: Number($("ready-delay").value) || 0,
        tile_read_fault: $("ready-fault").checked,
      }),
    });
    toast(
      `已设置下一轮核验：延时 ${Math.round(pending.pending_injection.delay_ms)}ms，` +
      `读故障 ${pending.pending_injection.tile_read_fault ? "开" : "关"}`,
      "warn",
    );
    await poll();
  } catch (e) {
    toast(`设置注入失败：${e.message}`, "err", 6000);
  }
});
$("btn-ready-clear").addEventListener("click", async () => {
  try {
    await api("/api/readiness/injection", { method: "POST", body: JSON.stringify({ clear: true }) });
    $("ready-delay").value = 0;
    $("ready-fault").checked = false;
    toast("已清除下一轮核验的注入", "ok");
    await poll();
  } catch (e) {
    toast(`清除注入失败：${e.message}`, "err", 6000);
  }
});
$("btn-ready-verify").addEventListener("click", async () => {
  const btn = $("btn-ready-verify");
  btn.disabled = true;
  try {
    const { verification } = await api("/api/readiness/verify", {
      method: "POST", body: JSON.stringify({ wait_ms: 5000 }),
    });
    const round = verification.round || {};
    toast(
      `核验轮 #${round.round_id} ${round.ok ? "通过" : `未通过（${round.error_code || "未知"}）`}`,
      round.ok ? "ok" : "err", 6000,
    );
    await poll();
  } catch (e) {
    toast(`核验失败：${e.message}`, "err", 6000);
  } finally { btn.disabled = false; }
});

document.addEventListener("click", (e) => {
  const readBtn = e.target.closest("[data-read]");
  if (readBtn) {
    const gid = readBtn.getAttribute("data-read");
    state.selectedGid = gid;
    $("read-group-select").value = gid;
    trialRead(gid);
    document.querySelector(".card:has(#trial-result)")?.scrollIntoView({ behavior: "smooth", block: "start" });
    return;
  }
  const exp = e.target.closest("[data-expand]");
  if (exp) {
    const gid = exp.getAttribute("data-expand");
    state.expandedGid = state.expandedGid === gid ? null : gid;
    poll();
  }
});

// 停写上限输入变化时同步服务端默认值（快照请求仍显式携带输入值）
let settingsTimer = null;
["stop-limit", "pin-delay"].forEach((id) => {
  $(id).addEventListener("change", () => {
    clearTimeout(settingsTimer);
    settingsTimer = setTimeout(() => {
      api("/api/settings", {
        method: "POST",
        body: JSON.stringify({
          stop_limit_s: Number($("stop-limit").value),
          pin_delay_s: Number($("pin-delay").value),
        }),
      }).catch(() => {});
    }, 300);
  });
});

poll();
setInterval(poll, 1000);
