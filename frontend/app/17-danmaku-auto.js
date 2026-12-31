// 17-danmaku-auto.js — 自动弹幕(原独立页 /danmaku 并入 SPA)。
// 链路:AI 写稿(或模板兜底)→ 草稿落库 DanmakuTask → 人工审阅内联编辑 → 按批统一发送。
// 抖音弹幕与 B 站弹幕/评论共用同一套任务表与端点(app/api/danmaku_tasks.py)。

// ─── 状态与本地记忆 ───
// 记住每个「账号+作品」上一次的批次,刷新后仍停在同一个批次,不会把该账号下
// 别的作品的弹幕混进来。localStorage 键沿用旧独立页,历史批次记忆平滑迁移。
let DA_BATCH = "";
let DA_TASKS = [];
let DA_READY = false;
const DA_BATCH_KEY = "creatorhub.danmaku.batch";
const DA_SEL_KEY = "creatorhub.danmaku.selection";
const DA_ST = {
  draft: ["草稿", "skipped"], pending: ["排队中", "pending"], doing: ["发送中", "pending"],
  done: ["已发送", "done"], failed: ["失败", "failed"],
};
const DA_SRC = { ai: "AI 生成", template: "模板兜底" };

// 后端 created_at/done_at 是不带时区的 UTC isoformat,直接切片会差 8 小时;
// 补 Z 按 UTC 解析再走本地时区显示(与 01b-progress-center 的约定一致)。
function daFmtTime(raw, len) {
  if (!raw) return "";
  const date = new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw) ? raw : raw + "Z");
  if (!Number.isFinite(date.getTime())) return String(raw).replace("T", " ").slice(0, len);
  const p = (n) => String(n).padStart(2, "0");
  const s = `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())} ` +
    `${p(date.getHours())}:${p(date.getMinutes())}` +
    (len > 16 ? `:${p(date.getSeconds())}` : "");
  return s.slice(0, len);
}

function daBatchKey(accountId, awemeId) { return DA_BATCH_KEY + ":" + accountId + ":" + awemeId; }
function daSaveBatch(accountId, awemeId, batchId) {
  try {
    if (batchId) localStorage.setItem(daBatchKey(accountId, awemeId), batchId);
    else localStorage.removeItem(daBatchKey(accountId, awemeId));
  } catch (e) { /* 隐私模式下 localStorage 可能不可用 */ }
}
function daLoadBatch(accountId, awemeId) {
  try { return localStorage.getItem(daBatchKey(accountId, awemeId)) || ""; }
  catch (e) { return ""; }
}
function daSaveSelection(accountId, awemeId) {
  try { localStorage.setItem(DA_SEL_KEY, JSON.stringify({ accountId, awemeId })); }
  catch (e) {}
}
function daLoadSelection() {
  try { return JSON.parse(localStorage.getItem(DA_SEL_KEY) || "null"); }
  catch (e) { return null; }
}

function daPlat() { return ($("da-platform") && $("da-platform").value) || "douyin"; }
function daIsBili() { return daPlat() === "bilibili"; }

/** 从 BV 号或完整链接里提取 bvid。 */
function daExtractBvid(raw) {
  const m = String(raw || "").trim().match(/BV[0-9A-Za-z]{10}/);
  return m ? m[0] : "";
}
/** 当前 B 站目标:手填的 BV 号优先(用户明确指定),否则用下拉选中的作品。 */
function daCurrentBvid() {
  return daExtractBvid(($("da-bvid") && $("da-bvid").value) || "")
    || daExtractBvid(($("da-biliwork") && $("da-biliwork").value) || "");
}

function daShow(id, text) {
  const el = $(id);
  if (el) el.textContent = text || "";
}

// ─── 全局自动补弹幕配置(只读提示条) ───
function daFmtInterval(sec) {
  const n = Number(sec) || 0;
  if (n >= 3600 && n % 3600 === 0) return `${n / 3600} 小时`;
  if (n >= 60) return `${Math.round(n / 60)} 分钟`;
  return `${n} 秒`;
}
async function daLoadEngineStrip() {
  const desc = $("da-engine-desc");
  if (!desc) return;
  try {
    const data = await api("/api/settings/engine", { quiet: true });
    const v = (data && data.values) || {};
    const on = v.auto_danmaku_enabled !== false;
    const box = $("da-auto-enabled");
    if (box) box.checked = on;
    daEngineStripDesc(desc, on, v);
  } catch (e) {
    desc.textContent = "读取失败(引擎默认:每批 40–50 条、低于 5 条才补、每 30 分钟检查);可点右侧按钮到「采集与运行」核对。";
  }
}

function daEngineStripDesc(desc, on, v) {
  v = v || {};
  desc.textContent =
    `${on ? "已开启" : "已关闭"} · 每批 ${Number(v.auto_danmaku_batch_min ?? 40)}–${Number(v.auto_danmaku_batch_max ?? 50)} 条` +
    ` · 现有弹幕低于 ${Number(v.auto_danmaku_min_count ?? 5)} 条才补 · 每账号约每 ${daFmtInterval(v.auto_danmaku_interval_seconds ?? 1800)}检查一次当日新作品。` +
    `引擎自动补发的条数与下方「生成条数」相互独立。`;
}

async function daToggleAutoEnabled(box) {
  const desc = $("da-engine-desc");
  try {
    await api("/api/settings/engine", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_danmaku_enabled: box.checked }),
    });
    daEngineStripDesc(desc, box.checked, null);
    toast(box.checked ? "已开启每日自动补弹幕" : "已关闭每日自动补弹幕", "ok");
  } catch (e) {
    box.checked = !box.checked;   // 保存失败:回滚开关
    toast("开关保存失败:" + (e && e.message ? e.message : e), "err");
  }
}

// ─── 平台 / 账号 / 作品三级下拉 ───
async function daLoadAccounts() {
  const platform = daPlat();
  const accs = await api("/api/accounts?platform=" + platform);
  const sel = $("da-account");
  const name = platform === "bilibili" ? "B站" : "抖音";
  sel.innerHTML = accs.map(a =>
    `<option value="${a.id}">${esc(a.nickname)}（${esc(a.status)}）</option>`).join("")
    || `<option value="">没有${name}账号</option>`;
  sel._csSync?.();

  // B 站用 biliwork 下拉;抖音的「作品」下拉在 B 站模式下隐藏,
  // 否则两个下拉都列 B 站作品、选中值还不同,历史会查错作品。
  const isBili = platform === "bilibili";
  ["da-work-wrap", "da-biliwork-wrap", "da-bvid-wrap", "da-bilikind-wrap"].forEach(id => {
    const wrap = $(id);
    const show = id === "da-work-wrap" ? !isBili : isBili;
    wrap.classList.toggle("hidden", !show);
  });

  if (!accs.length) return;
  const prev = daLoadSelection();
  const pick = prev && accs.some(a => String(a.id) === String(prev.accountId))
    ? prev.accountId : accs[0].id;
  sel.value = String(pick);
  sel._csSync?.();
  if (!isBili) {
    await daLoadWorks(pick, prev ? prev.awemeId : "");
  } else {
    await daLoadBiliWorks(pick);
    // 手填框默认留空:空 = 采用下拉选中的作品。只有用户主动输入时才生效,
    // 避免上次残留的 BV 一直盖住下拉,导致标题和实际目标对不上。
    const box = $("da-bvid");
    const selBili = $("da-biliwork");
    const prevBv = daExtractBvid((prev && prev.awemeId) || "");
    if (prevBv && [...selBili.options].some(o => o.value === prevBv)) {
      selBili.value = prevBv;
      selBili._csSync?.();
    }
    if (box) box.value = "";
  }
}

/** B 站作品列表:直接复用本账号管理已同步的作品,不必手填 BV 号。 */
async function daLoadBiliWorks(accountId) {
  const sel = $("da-biliwork");
  try {
    const works = await api("/api/account-works?account_id=" + encodeURIComponent(accountId) + "&limit=50");
    sel.innerHTML = works.map(w =>
      `<option value="${esc(w.item_id)}">${esc((w.desc || w.item_id).slice(0, 42))}</option>`).join("")
      || `<option value="">该账号暂无作品（请先到「本账号管理」同步）</option>`;
  } catch (e) {
    sel.innerHTML = `<option value="">加载失败</option>`;
  }
  sel._csSync?.();
}

async function daLoadWorks(accountId, preferAwemeId) {
  const works = await api("/api/account-works?account_id=" + encodeURIComponent(accountId) + "&limit=50");
  const sel = $("da-work");
  sel.innerHTML = works.map(w =>
    `<option value="${esc(w.item_id)}">${esc((w.desc || w.item_id).slice(0, 46))}</option>`).join("")
    || `<option value="">该账号暂无作品数据</option>`;
  // 刷新后回到上次选中的作品,避免停留在第一条导致批次错配
  if (preferAwemeId && works.some(w => String(w.item_id) === String(preferAwemeId))) {
    sel.value = String(preferAwemeId);
  }
  sel._csSync?.();
  daMarkWorksWithDanmaku(accountId);
}

/** 给作品下拉里「已有弹幕记录」的条目加标记,避免引擎自动补发过的
 *  新作品混在 50 条列表里找不到(用户曾因此以为今日作品没发弹幕)。 */
async function daMarkWorksWithDanmaku(accountId) {
  const sel = $("da-work");
  if (!sel || !sel.options.length) return;
  let counts = {};
  try {
    const tasks = await api("/api/danmaku/tasks?account_id=" + encodeURIComponent(accountId) + "&limit=2000", { quiet: true });
    for (const t of tasks || []) {
      if (t.platform !== "douyin") continue;
      counts[t.aweme_id] = (counts[t.aweme_id] || 0) + 1;
    }
  } catch (e) { return; }
  for (const opt of sel.options) {
    const n = counts[opt.value];
    if (n && !/· 弹幕 \d+$/.test(opt.textContent)) {
      opt.textContent = opt.textContent + ` · 弹幕 ${n}`;
    }
  }
  sel._csSync?.();
}

// ─── 生成草稿 ───
async function daGenerate(useAi) {
  const btn = useAi ? $("da-gen-ai") : $("da-gen-tpl");
  const accountId = Number($("da-account").value);
  await withBusy(btn, useAi ? "AI 写作中" : "生成中", async () => {
    try {
      if (daIsBili()) await daGenerateBili(accountId, useAi);
      else await daGenerateDouyin(accountId, useAi);
    } catch (e) {
      daShow("da-msg-gen", "生成失败：" + e.message);
      toast("生成失败：" + e.message, "err", 7000);
    }
  });
}

async function daGenerateDouyin(accountId, useAi) {
  const awemeId = $("da-work").value;
  if (!accountId || !awemeId) { daShow("da-msg-gen", "请先选择账号和作品"); return; }
  daShow("da-msg-gen", useAi ? "AI 正在写弹幕，请稍候…" : "正在生成…");
  const d = await api("/api/danmaku/tasks/generate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      account_id: accountId, aweme_id: awemeId,
      count: Math.max(1, Math.min(50, Number($("da-count").value) || 10)),
      use_ai: useAi, topic: $("da-topic").value || "",
      spread_over_duration: true,
    }),
  });
  DA_BATCH = d.batch_id;
  daSaveBatch(accountId, awemeId, DA_BATCH);
  daSaveSelection(accountId, awemeId);
  // 明确区分 AI 产出和模板兜底,避免把模板文案当成 AI 结果
  if (d.warning) daShow("da-msg-gen", d.warning);
  else if (useAi && d.ai_count === 0) daShow("da-msg-gen", "全部由模板生成，AI 未产出内容");
  else {
    const mix = useAi && d.template_count
      ? `（AI ${d.ai_count} 条，模板兜底 ${d.template_count} 条）` : "";
    daShow("da-msg-gen", `已生成 ${d.count} 条草稿${mix}，请审阅后发送`);
  }
  toast(`已生成 ${d.count} 条草稿`, "ok");
  await daLoadTasks();
}

/** B 站分支:与抖音同一套链路——先生成草稿落库,再从库里读出来审阅。 */
async function daGenerateBili(accountId, useAi) {
  const bvid = daCurrentBvid();
  if (!accountId) { daShow("da-msg-gen", "请先选择 B 站账号"); return; }
  if (!bvid) { daShow("da-msg-gen", "请选择作品或填写 BV 号"); return; }
  daShow("da-msg-gen", useAi ? "AI 正在写弹幕，请稍候…" : "正在生成…");
  const v = await api("/api/bilibili/video", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ bvid }),
  });
  const count = Math.max(1, Math.min(50, Number($("da-count").value) || 10));
  // 生成走和抖音同一个接口,草稿直接落 DanmakuTask(platform=bilibili)
  const d = await api("/api/danmaku/tasks/generate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      account_id: accountId, aweme_id: bvid, platform: "bilibili",
      count, use_ai: useAi, topic: $("da-topic").value || "",
      spread_over_duration: true,
    }),
  });
  DA_BATCH = d.batch_id;
  daSaveBatch(accountId, bvid, DA_BATCH);
  daSaveSelection(accountId, bvid);
  await daLoadTasks();
  if (!d.count) {
    daShow("da-msg-gen", "AI 未产出内容，请检查「设置 → AI 文案」");
    return;
  }
  daShow("da-msg-gen", `已生成 ${d.count} 条（${(v.title || "").slice(0, 24)}…），审阅后点发送`);
  toast(`已生成 ${d.count} 条草稿`, "ok");
}

// ─── 审阅表 ───
async function daLoadTasks() {
  if (!$("da-task-body")) return;
  const isCurrent = beginViewRequest("danmaku-auto", () => daPlat());
  const accountId = $("da-account") ? $("da-account").value : "";
  if (!accountId) { DA_TASKS = []; daRenderTasks(); return; }
  const isBili = daIsBili();
  const q = new URLSearchParams({ account_id: accountId, limit: "200" });
  if (isBili) {
    // B 站和抖音共用 DanmakuTask,按当前 BV 号过滤
    const bvid = daCurrentBvid();
    if (DA_BATCH) q.set("batch_id", DA_BATCH);
    else if (bvid) q.set("aweme_id", bvid);
  } else {
    const awemeId = $("da-work").value;
    // 一直没有显式批次时(比如刚刷新),按「账号+作品」找回上次用的批次
    if (!DA_BATCH && awemeId) DA_BATCH = daLoadBatch(accountId, awemeId);
    if (DA_BATCH) q.set("batch_id", DA_BATCH);
    // 没有批次记忆时,至少只显示当前作品的弹幕,绝不混入别的作品
    else if (awemeId) q.set("aweme_id", awemeId);
  }
  let tasks;
  try {
    tasks = await api("/api/danmaku/tasks?" + q.toString());
  } catch (e) {
    if (!isCurrent()) return;
    daShow("da-msg-run", "加载失败：" + e.message);
    return;
  }
  if (!isCurrent()) return;
  DA_TASKS = isBili ? tasks.filter(t => t.platform === "bilibili") : tasks;
  daRenderTasks();
  await daLoadHistory(accountId, isBili ? daCurrentBvid() : ($("da-work") ? $("da-work").value : ""));
}

function daRenderTasks() {
  const body = $("da-task-body");
  if (!body) return;
  const failed = DA_TASKS.filter(t => t.status === "failed").length;
  // 待发 = 草稿 + 积压的 pending + 失败。pending 可能因上次中断而卡住,
  // 用户需要能用「继续发送」把它们一起清掉,所以按钮按待发总数判断。
  const sendable = daSendable();
  const stuck = DA_TASKS.filter(t => t.status === "pending").length;
  const bits = [];
  if (failed) bits.push(`失败 ${failed}`);
  if (stuck) bits.push(`待发 ${stuck}`);
  daShow("da-task-count", DA_TASKS.length
    ? `共 ${DA_TASKS.length} 条${bits.length ? " · " + bits.join(" · ") : ""}` : "");
  const btnLabel = failed && !stuck ? "只重发失败" : "继续发送";
  daShow("da-fail-hint", sendable.length
    ? `（${sendable.length} 条待发送，点「${btnLabel}」即可）` : "");
  const retry = $("da-retry-failed");
  if (retry) {
    retry.disabled = !sendable.length;
    retry.textContent = btnLabel;
  }
  if (!DA_TASKS.length) {
    body.innerHTML = empty(5, "还没有生成弹幕", "i-bolt", "点上方「AI 生成草稿」或「用模板生成」开始");
    return;
  }
  // 不同批次用不同底色分组,避免多个任务的弹幕混在一起分不清
  const batches = [...new Set(DA_TASKS.map(t => t.batch_id))];
  body.innerHTML = DA_TASKS.map(t => {
    const [stLabel, stCls] = DA_ST[t.status] || [t.status, "pending"];
    const tint = batches.indexOf(t.batch_id) % 2 === 1;
    return `
    <tr${tint ? ' class="da-batch-tint"' : ""}>
      <td class="mut">#${t.id}</td>
      <td><span class="pill ${stCls}">${esc(stLabel)}</span></td>
      <td class="wrap">
        <textarea data-da-id="${t.id}" aria-label="弹幕 #${t.id} 内容" onchange="daSaveTaskText(this)">${esc(t.text)}</textarea>
        ${t.status === "failed" && t.error
          ? `<div class="mut" style="color:var(--danger);margin-top:3px">${esc(t.error.slice(0, 80))}</div>` : ""}
      </td>
      <td class="mut">${esc(DA_SRC[t.source] || t.source || "—")}<div class="mut" title="${esc(t.batch_id || "")}">${esc((t.batch_id || "").slice(0, 6))}</div></td>
      <td class="acttd"><button type="button" class="ghost sm danger" onclick="daDeleteTask(${t.id})">${ic("i-trash")}删除</button></td>
    </tr>`;
  }).join("");
}

async function daSaveTaskText(el) {
  try {
    await api("/api/danmaku/tasks/" + el.dataset.daId, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: el.value }),
    });
    const t = DA_TASKS.find(x => String(x.id) === String(el.dataset.daId));
    if (t) t.text = el.value;
  } catch (e) { daShow("da-msg-run", "保存失败：" + e.message); }
}

async function daDeleteTask(id) {
  if (!await uiConfirm({ title: "删除草稿", message: `删除弹幕 #${id}？`, okText: "删除", danger: true })) return;
  try {
    await api("/api/danmaku/tasks/" + id, { method: "DELETE" });
    await daLoadTasks();
  } catch (e) { toast("删除失败：" + e.message, "err"); }
}

function daSendable() {
  return DA_TASKS.filter(t =>
    t.status === "draft" || t.status === "pending" || t.status === "failed");
}

// ─── 发送 ───
async function daRunBatch(onlyFailed) {
  const btn = evtBtn();
  const accountId = Number($("da-account").value);
  if (!accountId) { daShow("da-msg-run", "请先选择账号"); return; }
  // 成败与否:只有「只重发失败」才筛 failed;「继续发送」要把 draft/pending/
  // failed 全部带上,否则界面上明明写着待发 N 条却一条都不动。
  const list = onlyFailed
    ? daSendable().filter(t => t.status === "failed")
    : daSendable();
  if (!list.length) {
    daShow("da-msg-run", onlyFailed ? "没有失败的弹幕需要重发" : "没有可发送的弹幕");
    return;
  }
  const label = onlyFailed ? "重发" : "发送";
  if (!await uiConfirm({ title: `${label}弹幕`, message: `将${label} ${list.length} 条弹幕到该作品，确认继续？`, okText: `确认${label}` })) return;
  await withBusy(btn, `${label}中 0/${list.length}`, async () => {
    try {
      const d = await api("/api/danmaku/tasks/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          account_id: accountId,
          task_ids: list.map(t => t.id),
          gap_min_seconds: 15, gap_max_seconds: 30,
          // B 站「发送类型」下拉 → backend kind 参数(biliKind 旧页断线,这里接上)
          ...(daIsBili() && ($("da-bilikind")?.value === "comment")
            ? { kind: "comment" } : {}),
        }),
      });
      daShow("da-msg-run",
        `${label}完成：成功 ${d.sent} / ${d.total} 条` +
        (d.sent < d.total ? "，失败的可点「只重发失败」再试" : ""));
      toast(`${label}完成：成功 ${d.sent} / ${d.total} 条`, d.sent > 0 ? "ok" : "err", 6000);
    } catch (e) {
      daShow("da-msg-run", e.message);
      toast(`${label}失败：` + e.message, "err", 7000);
    } finally {
      await daLoadTasks();
    }
  });
}

async function daClearDrafts() {
  const btn = evtBtn();
  const accountId = Number($("da-account").value);
  const drafts = DA_TASKS.filter(t => t.status === "draft");
  if (!accountId || !drafts.length) { daShow("da-msg-run", "没有可清空的草稿"); return; }
  if (!await uiConfirm({ title: "清空草稿", message: `清空 ${drafts.length} 条草稿？已发送的留在历史里。`, okText: "清空", danger: true })) return;
  await withBusy(btn, "清空中", async () => {
    try {
      // 按批删除(backend 契约):DELETE /api/danmaku/tasks/batch,只删 draft 态;
      // 没有当前批次时按作品缩小范围,语义与旧页逐条删草稿一致。
      const awemeId = daIsBili() ? daCurrentBvid() : (($("da-work") && $("da-work").value) || "");
      await api("/api/danmaku/tasks/batch", {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ account_id: accountId, batch_id: DA_BATCH || "", aweme_id: awemeId }),
      });
      DA_BATCH = "";
      toast(`已清空 ${drafts.length} 条草稿`, "ok");
    } catch (e) { toast("清空失败：" + e.message, "err"); }
    finally { await daLoadTasks(); }
  });
}

// ─── 发送历史(仅当前作品,按批次分组,限高滚动) ───
async function daLoadHistory(accountId, awemeId) {
  const body = $("da-history-body");
  if (!body) return;
  const q = new URLSearchParams({ account_id: accountId, limit: "200" });
  if (awemeId) q.set("aweme_id", awemeId);   // 只显示当前作品的历史
  let all;
  try {
    all = await api("/api/danmaku/tasks?" + q.toString());
  } catch (e) {
    body.innerHTML = empty(4, "历史加载失败：" + e.message, "i-alert");
    return;
  }
  if (daIsBili()) all = all.filter(t => t.platform === "bilibili");
  const rows = all.filter(t => t.status === "done" || t.status === "failed");
  const done = rows.filter(t => t.status === "done").length;
  const failed = rows.length - done;
  daShow("da-history-summary", rows.length ? `已成功 ${done} 条${failed ? ` · 失败 ${failed} 条` : ""}` : "");
  if (!rows.length) {
    body.innerHTML = empty(4, awemeId ? "这个作品还没有发送记录" : "还没有发送记录", "i-clock");
    return;
  }
  // 按批次分组,新批次在前;组头显示批次号、时间与成败统计
  const groups = new Map();
  for (const t of rows) {
    const key = t.batch_id || "(无批次)";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(t);
  }
  let html = "";
  for (const [batchId, items] of [...groups.entries()].reverse()) {
    const first = items[0];
    const ok = items.filter(t => t.status === "done").length;
    const when = daFmtTime(first.created_at || first.done_at, 16);
    html += `<tr class="da-batch-row"><td colspan="4">批次 ${esc(batchId.slice(0, 8))}${when ? " · " + esc(when) : ""} · ${items.length} 条（成功 ${ok} / 失败 ${items.length - ok}）</td></tr>`;
    html += items.map(t => {
      const [stLabel, stCls] = DA_ST[t.status] || [t.status, "pending"];
      return `<tr>
        <td class="mut">#${t.id}</td>
        <td><span class="pill ${stCls}">${esc(stLabel)}</span></td>
        <td class="wrap">${esc(t.text)}${t.status === "failed" && t.error
          ? `<div class="mut" style="color:var(--danger);margin-top:3px">${esc(t.error.slice(0, 80))}</div>` : ""}</td>
        <td class="mut">${esc(daFmtTime(t.done_at || t.created_at, 19))}</td>
      </tr>`;
    }).join("");
  }
  body.innerHTML = html;
}

// ─── 联动事件 ───
// 切换平台:重载该平台的账号,并清空两边的草稿状态
async function onDaPlatformChange() {
  DA_BATCH = "";
  DA_TASKS = [];
  daShow("da-msg-gen", ""); daShow("da-msg-run", ""); daShow("da-task-count", ""); daShow("da-fail-hint", "");
  await daLoadAccounts();
  await daLoadTasks();
}

async function onDaAccountChange(value) {
  DA_BATCH = "";
  await daLoadWorks(value, "");
  if (daIsBili()) await daLoadBiliWorks(value);
  await daLoadTasks();
  daSaveSelection(value, daIsBili() ? daCurrentBvid() : ($("da-work") ? $("da-work").value : ""));
}

// 切换作品时必须清掉内存里的批次,并按新作品找回它自己的批次
async function onDaWorkChange() {
  DA_BATCH = "";
  await daLoadTasks();
  daSaveSelection($("da-account").value, $("da-work").value);
}
// B 站作品下拉同样要联动历史,否则换了作品历史区还停在上一部
async function onDaBiliWorkChange() {
  if (!daIsBili()) return;
  $("da-bvid").value = "";   // 下拉选作品 → 清空手填框(空=用下拉)
  DA_BATCH = "";
  daSaveSelection($("da-account").value, daCurrentBvid());
  await daLoadTasks();
}
// 手填 BV → 以它为准;下拉若有同号作品就同步选中,好让标题对得上
async function onDaBvidChange() {
  if (!daIsBili()) return;
  const bv = daExtractBvid($("da-bvid").value || "");
  const selBili = $("da-biliwork");
  const hit = bv && [...selBili.options].find(o => o.value === bv);
  if (hit) { selBili.value = bv; selBili._csSync?.(); }
  DA_BATCH = "";
  daSaveSelection($("da-account").value, daCurrentBvid());
  await daLoadTasks();
}

// SPA 顶部平台切换时,把面板内平台下拉同步到当前平台(仅抖音/B站有意义)
function syncDanmakuAutoPlatform() {
  const sel = $("da-platform");
  if (!sel || !["douyin", "bilibili"].includes(PLATFORM)) return;
  if (sel.value === PLATFORM) return;
  sel.value = PLATFORM;
  sel._csSync?.();
  onDaPlatformChange();
}

// ─── 入口 ───
/** 进入标签页时初始化:同步平台、读全局配置、拉账号与草稿。 */
async function initDanmakuAutoPanel() {
  if (!$("da-account") || DA_READY) return;
  DA_READY = true;
  if (["douyin", "bilibili"].includes(PLATFORM)) {
    const sel = $("da-platform");
    if (sel && sel.value !== PLATFORM) { sel.value = PLATFORM; sel._csSync?.(); }
  }
  daLoadEngineStrip();
  try {
    await daLoadAccounts();
    await daLoadTasks();
  } catch (e) {
    toast("自动弹幕加载失败：" + e.message, "err", 7000);
  }
}

/** 轮询刷新(16 号模块的 refresher):只重拉草稿与历史,不打扰输入。 */
async function refreshDanmakuAuto() {
  if (!DA_READY) { initDanmakuAutoPanel(); return; }
  await daLoadTasks();
}

// 首次加载:平台下拉默认跟随当前 SPA 平台(16 号模块 boot 已恢复 PLATFORM)
(() => {
  const sel = $("da-platform");
  if (sel && ["douyin", "bilibili"].includes(PLATFORM) && sel.value !== PLATFORM) {
    sel.value = PLATFORM;
    sel._csSync?.();
  }
})();
