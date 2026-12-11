// 工作台前端：只和 /api/* 说话，不猜任何状态。磁盘上的 out/<slug>/ 是唯一真相源。

const $ = (id) => document.getElementById(id);
const STATE_TEXT = { done: "完成", running: "拆解中", queued: "排队中", failed: "失败", interrupted: "中断", canceled: "已取消", archive: "流程档案" };

let projects = [];
let poll = null;
let activeSlug = null;
let settingsCache = null;
let draft = null;   // 设置页里正在编辑的那份提供商

// ------------------------------------------------------------------ 网络
async function api(path, opts) {
  const r = await fetch(path, opts);
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.error || `HTTP ${r.status}`);
  return body;
}

async function load() {
  clearTimeout(poll);
  try {
    projects = await api("/api/projects");
    $("offline").hidden = true;
  } catch (e) {
    $("offline").hidden = false;
    $("offline").textContent = `连不上服务（${e.message}）。在仓库目录跑 rea-video serve 再刷新。`;
    return;
  }
  render();
  route();
  if (projects.some((p) => p.state === "running" || p.state === "queued")) poll = setTimeout(load, 1500);
}

const hms = (s) => `${Math.floor(s / 60)} 分 ${String(s % 60).padStart(2, "0")} 秒`;
const mb = (n) => (n > 1 << 20 ? `${(n / (1 << 20)).toFixed(1)} MB` : `${Math.round(n / 1024)} KB`);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const el = (html) => {
  const t = document.createElement("template");
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
};

// ------------------------------------------------------------------ 列表
function card(p) {
  const thumb = p.thumb
    ? `<img src="${p.thumb}" alt="" loading="lazy" onerror="this.remove()">`
    : `<div class="ph">${p.state === "running" ? "拆解中" : "没有缩略图"}</div>`;
  let body = "";
  if (p.state === "running" || p.state === "queued") {
    const total = p.total_shots ? ` · ${p.done_shots || 0}/${p.total_shots} 镜` : "";
    body = `<div class="prog"><div class="bar"><i></i></div>
      <div class="line">${p.phase || "排队中"} · 已 ${hms(p.elapsed || 0)}${total}</div>
      <div class="log">${esc(p.log || "")}</div></div>`;
  } else if (p.state === "failed" || p.state === "canceled" || p.state === "interrupted") {
    body = `<p class="pverdict" style="color:var(--accent)">${esc(p.error || STATE_TEXT[p.state])}</p>`;
  } else if (p.verdict) {
    body = `<p class="pverdict">${esc(p.verdict)}</p>`;
  }
  const node = el(`
    <button class="pcard" data-slug="${p.slug}">
      <div class="pthumb">${thumb}<span class="badge ${p.state}"><i class="dot"></i>${STATE_TEXT[p.state] || p.state}</span></div>
      <div class="pbody">
        <div class="pname">${esc(p.name || p.slug)}</div>
        <div class="pmeta">${p.meta ? esc(p.meta) : `${p.duration || "—"} · ${p.res || "—"} · ${p.shots ? p.shots + " 镜" : "—"}`}</div>
        ${body}
        <div class="pfoot">${p.where === "draft" ? '<span class="tag">草稿</span>' : ""}${(p.params || []).map((t) => `<span class="tag on">${esc(t)}</span>`).join("")}
          <span class="when">${esc(p.when || "")}</span></div>
      </div>
    </button>`);
  node.addEventListener("click", () => { location.hash = `#/p/${p.slug}`; });
  return node;
}

function render() {
  const inLibrary = projects.filter((p) => p.where !== "draft");
  const drafts = projects.filter((p) => p.where === "draft");
  $("grid").replaceChildren(...inLibrary.map(card));
  $("drafts-wrap").hidden = !drafts.length;
  $("drafts-count").textContent = drafts.length ? `(${drafts.length})` : "";
  $("grid-drafts").replaceChildren(...drafts.map(card));
  const seen = projects.length;
  $("count").textContent = seen ? `${inLibrary.length} 个条目` : "素材库还是空的，点右上角「上传视频」";
  const run = projects.filter((p) => p.state === "running").length;
  const queued = projects.filter((p) => p.state === "queued").length;
  $("queue").hidden = !(run || queued);
  $("queue").textContent = [run && `${run} 条正在拆解`, queued && `${queued} 条排队`].filter(Boolean).join(" · ");
}

// ------------------------------------------------------------------ 详情
function showDetail(slug) {
  const p = projects.find((x) => x.slug === slug);
  $("list").hidden = true;
  $("detail").hidden = false;
  if (!p) { location.hash = "#/"; return; }
  activeSlug = slug;

  $("dname").textContent = p.name || slug;
  $("dtags").innerHTML = [`<span class="badge ${p.state}" style="position:static"><i class="dot"></i>${STATE_TEXT[p.state] || p.state}</span>`,
    ...(p.params || []).map((t) => `<span class="tag on">${esc(t)}</span>`)].join(" ");

  $("dwarn").hidden = !p.warn;
  $("dwarn").textContent = p.warn || "";

  const v = $("dvideo");
  if (p.video) { v.hidden = false; if (!v.src.endsWith(p.video)) v.src = p.video; }
  else { v.hidden = true; v.removeAttribute("src"); }

  $("dmeta").innerHTML = (p.meta_rows
    ? p.meta_rows
    : [
        ["时长", p.duration], ["分辨率", p.res], ["镜头", p.shots ? `${p.shots} 个` : "—"],
        ["拆解耗时", p.took], ["完成时间", p.when],
        ["位置", p.where === "draft" ? "本机草稿（还没入库）" : "素材库"],
        ["最后写入", p.updated_by || ""],
      ]).map(([k, val]) => `<dt>${k}</dt><dd>${esc(val || "—")}</dd>`).join("");

  const busy = p.state === "running" || p.state === "queued";
  const runBtn = document.querySelector('[data-act="run"]');
  runBtn.hidden = p.kind === "case";   // 档案没有视频，谈不上重跑
  runBtn.textContent = busy ? "取消" : "重跑";
  runBtn.dataset.act = busy ? "cancel" : "run";
  document.querySelector('[data-act="open"]').disabled = !p.report;
  document.querySelector('[data-act="open"]').textContent = p.kind === "case" ? "打开流程页 ↗" : "原报告 ↗";

  const frame = $("dframe"), ph = $("dplaceholder");
  frame.title = p.kind === "case" ? "流程档案" : "拆解报告";
  if (p.report) { frame.hidden = false; ph.hidden = true; if (frame.getAttribute("src") !== p.report) frame.src = p.report; }
  else {
    frame.hidden = true; frame.removeAttribute("src"); ph.hidden = false;
    ph.innerHTML = busy
      ? `<b>${p.phase || "排队中"}</b><span>已 ${hms(p.elapsed || 0)}${p.total_shots ? ` · ${p.done_shots || 0}/${p.total_shots} 镜` : ""}</span><span>报告要等拆完才写出来</span>`
      : p.kind === "case"
        ? `<b>档案里没有 ${esc(p.entry || "index.html")}</b><span>目录里只写了 case.json，流程页没搬进来</span>`
        : `<b>没有报告</b><span>${esc(p.error || "这个项目里没有 breakdown.json，可以直接重跑")}</span>`;
  }
}

function showList() {
  activeSlug = null;
  $("list").hidden = false;
  $("detail").hidden = true;
  $("dframe").removeAttribute("src");
  $("dvideo").pause?.();
}

function route() {
  const m = location.hash.match(/^#\/p\/(.+)$/);
  if (m) showDetail(decodeURIComponent(m[1]));
  else showList();
}

document.querySelector(".dhead").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn || !activeSlug) return;
  const act = btn.dataset.act;
  const p = projects.find((x) => x.slug === activeSlug);
  try {
    if (act === "open" && p?.report) window.open(p.report, "_blank");
    else if (act === "zip") location.href = `/api/projects/${activeSlug}/export.zip`;
    else if (act === "run") openRerun(p);
    else if (act === "cancel") { await api(`/api/projects/${activeSlug}/cancel`, { method: "POST" }); toast("已请求取消"); await load(); }
    else if (act === "del") {
      const what = p?.kind === "case"
        ? `删除流程档案「${activeSlug}」？整个目录（流程页、数据、素材）都会被删掉，不能恢复。`
        : `删除项目「${activeSlug}」？整个目录（视频、报告、截图、音轨）都会被删掉，不能恢复。`;
      if (!confirm(what)) return;
      await api(`/api/projects/${activeSlug}`, { method: "DELETE" });
      location.hash = "#/";
      await load();
    }
  } catch (err) { toast(err.message); }
});

// ------------------------------------------------------------------ 重跑选项（从详情页打开）
function openRerun(p) {
  const f = $("opts").querySelector("form");
  f.elements.vlm.checked = !!p.opts?.vlm;
  f.elements.stems.checked = p.opts?.stems !== false;
  f.elements.packaging.checked = p.opts?.packaging !== false;
  f.elements.ocr.value = p.opts?.ocr || "zh";
  f.elements.asr.value = p.opts?.asr || "auto";
  $("optfile").textContent = p.name || p.slug;
  $("opts").showModal();
}

$("opts").addEventListener("close", async () => {
  const d = $("opts");
  if (d.returnValue !== "ok" || !activeSlug) return;
  const f = d.querySelector("form");
  const params = {
    vlm: f.elements.vlm.checked, ocr: f.elements.ocr.value, asr: f.elements.asr.value,
    stems: f.elements.stems.checked, packaging: f.elements.packaging.checked,
  };
  try {
    await api(`/api/projects/${activeSlug}/run`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ params }),
    });
    toast("已排队重跑");
    await load();
  } catch (e) { toast(e.message); }
});

// ------------------------------------------------------------------ 上传
async function openUpload() {
  $("link-url").value = "";
  $("link-msg").hidden = true;
  $("link-prog").hidden = true;
  $("up").hidden = true;
  $("up-hint").textContent = "";
  $("upload").showModal();
  if (!settingsCache) {
    try { settingsCache = await api("/api/settings"); } catch { return; }
  }
  const d = settingsCache?.defaults;
  $("up-hint").textContent = d
    ? `上传后直接用「拆解默认」：VLM ${d.vlm === "auto" ? "自动" : d.vlm === "on" ? "开" : "关"} · 字幕 ${d.ocr_lang} · 台词 ${d.asr_lang} · ${d.stems ? "分轨" : "不分轨"} · ${d.packaging ? "做包装层" : "跳过包装层"}`
    : "";
}

function uploadOne(file) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/upload?name=" + encodeURIComponent(file.name));
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      const pct = Math.round((e.loaded / e.total) * 100);
      $("up").hidden = false;
      $("up").querySelector("i").style.width = `${pct}%`;
      $("up").querySelector("span").textContent = `上传 ${file.name} · ${pct}%`;
    };
    xhr.onload = () => {
      let body = {};
      try { body = JSON.parse(xhr.responseText); } catch { /* 空响应 */ }
      if (xhr.status >= 200 && xhr.status < 300) resolve(body);
      else reject(new Error(body.error || `HTTP ${xhr.status}`));
    };
    xhr.onerror = () => reject(new Error("网络中断"));
    xhr.send(file);
  });
}

async function uploadAll(files) {
  const videos = files.filter((f) => f.type.startsWith("video/") || /\.(mp4|mov|mkv|webm|m4v|avi)$/i.test(f.name));
  if (!videos.length) { toast("这里只收视频文件"); return; }
  for (const f of videos) {
    try {
      const res = await uploadOne(f);
      if (res.dedupe) toast(`「${f.name}」已经拆过，跳到已有项目`);
    } catch (e) {
      toast(`「${f.name}」上传失败：${e.message}`);
    }
  }
  $("up").hidden = true;
  $("up").querySelector("i").style.width = "0";
  $("upload").close();
  await load();
}

$("upload-open").addEventListener("click", openUpload);
$("upload-close").addEventListener("click", () => $("upload").close());
$("zone-file").addEventListener("click", () => $("file").click());
$("file").addEventListener("change", (e) => uploadAll([...e.target.files]));
for (const ev of ["dragenter", "dragover"]) $("zone-file").addEventListener(ev, (e) => { e.preventDefault(); $("zone-file").classList.add("hot"); });
for (const ev of ["dragleave", "drop"]) $("zone-file").addEventListener(ev, (e) => { e.preventDefault(); $("zone-file").classList.remove("hot"); });
$("zone-file").addEventListener("drop", (e) => uploadAll([...(e.dataTransfer?.files || [])]));

// Ctrl+V 只在浮层里生效：粘的是剪贴板里的文件；粘的是文本就当没发生
$("upload").addEventListener("paste", (e) => {
  const files = [...(e.clipboardData?.files || [])];
  if (!files.length) return;
  e.preventDefault();
  uploadAll(files);
});

// 链接下载
$("link-go").addEventListener("click", async () => {
  const url = $("link-url").value.trim();
  if (!url) return;
  $("link-msg").hidden = true;
  try {
    const { id } = await api("/api/upload-url", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url }),
    });
    $("link-prog").hidden = false;
    await watchDownload(id);
  } catch (e) {
    showLinkMsg(e.message);
  }
});
$("link-url").addEventListener("keydown", (e) => { if (e.key === "Enter") $("link-go").click(); });

function showLinkMsg(msg) {
  $("link-msg").hidden = false;
  $("link-msg").textContent = msg;
  $("link-prog").hidden = true;
}

async function watchDownload(id) {
  for (;;) {
    let d;
    try { d = await api(`/api/downloads/${id}`); }
    catch (e) { return showLinkMsg(e.message); }
    if (d.state === "downloading") {
      const pct = d.percent;
      $("link-prog").querySelector("i").style.width = (pct ?? 6) + "%";
      $("link-prog").querySelector("span").textContent = d.note
        ? `${d.note}…`
        : (pct === null ? `下载中 · 已收 ${mb(d.received || 0)}` : `下载中 ${pct}%`);
      await sleep(1000);
      continue;
    }
    if (d.state === "done") {
      $("link-prog").hidden = true;
      toast(d.dedupe ? "这条已经拆过，跳到已有项目" : "下载完成，已排队");
      $("upload").close();
      await load();
      return;
    }
    return showLinkMsg(d.error || "下载失败");
  }
}

// ------------------------------------------------------------------ 设置
function setMsg(text, isErr = false) {
  const m = $("set-msg");
  m.hidden = !text;
  m.textContent = text || "";
  m.classList.toggle("err", !!isErr);
}

document.querySelectorAll(".setnav-item").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".setnav-item").forEach((x) => x.classList.toggle("on", x === b));
  document.querySelectorAll(".setpane").forEach((p) => { p.hidden = p.dataset.pane !== b.dataset.panel; });
}));

async function openSettings() {
  setMsg("");
  try { settingsCache = await api("/api/settings"); }
  catch (e) { toast("读不到设置：" + e.message); return; }
  renderEffective();
  fillDefaults(settingsCache.defaults || {});
  fillLibrary(settingsCache.library || {});
  const start = settingsCache.providers.find((p) => p.id === settingsCache.active) || settingsCache.providers[0] || null;
  selectProvider(start ? start.id : (settingsCache.presets[0]?.id ?? null));
  $("settings").showModal();
}

function renderEffective() {
  const e = settingsCache.effective || {};
  $("set-effective").textContent = e.source
    ? `当前生效：${e.source} · ${e.provider || "?"} · ${e.model || "（未选模型）"}`
    : "还没配置：拆解照样能跑，但实拍 / AI / 3D 的判断只有确定性证据";
}

function renderChips() {
  const saved = settingsCache.providers.map((p) =>
    `<button class="chip${draft?.id === p.id ? " on" : ""}" data-id="${p.id}">${esc(p.name)}${p.has_key ? ` <span class="k">${esc(p.key_hint)}</span>` : ""}</button>`);
  const presets = settingsCache.presets
    .filter((p) => !settingsCache.providers.some((s) => s.id === p.id))
    .map((p) => `<button class="chip${draft?.id === p.id ? " on" : ""}" data-preset="${p.id}">＋ ${esc(p.name)}</button>`);
  $("set-chips").innerHTML = saved.concat(presets).join("");
}

function selectProvider(id) {
  const saved = settingsCache.providers.find((p) => p.id === id);
  const preset = settingsCache.presets.find((p) => p.id === id);
  if (saved) {
    draft = { ...saved, api_key: null, models: saved.models || [] };
    $("set-key").value = "";
    $("set-key").placeholder = saved.has_key ? `已保存 ${saved.key_hint}（留空表示不改）` : "填 API key";
  } else if (preset) {
    draft = { id: preset.id, name: preset.name, base_url: preset.base_url, model: "", models: [], api_key: "", has_key: false };
    $("set-key").value = "";
    $("set-key").placeholder = "填 API key";
  } else { draft = null; return; }

  $("set-name").value = draft.name || "";
  $("set-base").value = draft.base_url || "";
  $("set-manual").value = draft.models.includes(draft.model) ? "" : (draft.model || "");
  $("set-active").checked = settingsCache.active === draft.id;
  $("set-model").innerHTML = draft.models.length
    ? draft.models.map((m) => `<option${m === draft.model ? " selected" : ""}>${esc(m)}</option>`).join("")
    : `<option value="">（先获取模型列表）</option>`;
  renderChips();
  setMsg("");
}

$("set-chips").addEventListener("click", (e) => {
  const chip = e.target.closest(".chip");
  if (!chip) return;
  selectProvider(chip.dataset.preset || chip.dataset.id);
});

$("set-fetch").addEventListener("click", async () => {
  const base = $("set-base").value.trim();
  if (!base) return setMsg("先填 Base URL", true);
  const key = $("set-key").value.trim();
  if (!key && !draft?.has_key) return setMsg("先填 API key", true);
  setMsg("正在向提供商拉模型列表…");
  $("set-fetch").disabled = true;
  try {
    const res = await api("/api/settings/models", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: draft.id, base_url: base, api_key: key || undefined }),
    });
    draft.models = res.models;
    $("set-model").innerHTML = res.models.map((m) => `<option${m === draft.model ? " selected" : ""}>${esc(m)}</option>`).join("");
    setMsg(`拉到 ${res.models.length} 个模型，选一个（也可以直接手填）`);
  } catch (e) {
    setMsg(`拉不到模型列表：${e.message}`, true);
  } finally {
    $("set-fetch").disabled = false;
  }
});

async function saveProvider(extra) {
  const base = $("set-base").value.trim();
  const name = $("set-name").value.trim() || draft.name;
  const key = $("set-key").value.trim();
  const model = ($("set-manual").value.trim() || $("set-model").value || "").trim();
  if (!base) { setMsg("Base URL 不能为空", true); return; }
  if (!key && !draft.has_key) { setMsg("API key 不能为空", true); return; }
  if ($("set-active").checked && !model) { setMsg("设为当前使用之前先选一个模型", true); return; }

  const id = /^[a-z0-9][a-z0-9._-]*$/.test(draft.id) ? draft.id
    : (name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 32) || "custom");
  const row = { id, name, base_url: base, model, models: draft.models, api_key: key || null };
  const providers = settingsCache.providers.filter((p) => p.id !== id).concat([row]);
  const active = $("set-active").checked ? id : (settingsCache.active === id ? null : settingsCache.active);

  try {
    settingsCache = await api("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ providers, active, ...(extra || {}) }),
    });
    renderEffective();
    selectProvider(id);
    toast($("set-active").checked ? `已保存，${name} 现在用于拆解` : "已保存");
  } catch (e) {
    setMsg(`保存失败：${e.message}`, true);
  }
}

$("set-save").addEventListener("click", () => saveProvider());

$("set-drop").addEventListener("click", async () => {
  if (!draft || !settingsCache.providers.some((p) => p.id === draft.id)) return setMsg("这份还没保存，没什么可删的", true);
  if (!confirm(`删除提供商「${draft.name}」？存下的 key 也会一起删掉。`)) return;
  try {
    settingsCache = await api("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ providers: settingsCache.providers.filter((p) => p.id !== draft.id),
        active: settingsCache.active === draft.id ? null : settingsCache.active }),
    });
    renderEffective();
    selectProvider(settingsCache.providers[0]?.id ?? settingsCache.presets[0]?.id ?? null);
    toast("已删除");
  } catch (e) { setMsg(`删除失败：${e.message}`, true); }
});

// 拆解默认
function fillDefaults(d) {
  $("def-vlm").value = d.vlm || "auto";
  $("def-ocr").value = d.ocr_lang || "zh";
  $("def-asr").value = d.asr_lang || "auto";
  $("def-stems").checked = d.stems !== false;
  $("def-packaging").checked = d.packaging !== false;
  $("def-edge").value = String(d.max_edge ?? 1920);
}

$("def-save").addEventListener("click", async () => {
  const msg = $("def-msg");
  msg.hidden = true;
  const defaults = {
    vlm: $("def-vlm").value, ocr_lang: $("def-ocr").value, asr_lang: $("def-asr").value,
    stems: $("def-stems").checked, packaging: $("def-packaging").checked,
    max_edge: Number($("def-edge").value),
  };
  try {
    settingsCache = await api("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ defaults }),
    });
    fillDefaults(settingsCache.defaults || {});
    toast("拆解默认已保存");
  } catch (e) {
    msg.hidden = false;
    msg.textContent = `保存失败：${e.message}`;
  }
});

// 素材库位置
function fillLibrary(lib) {
  $("lib-root").value = lib.root || "";
  $("lib-drafts").value = lib.drafts || "";
  $("lib-msg").hidden = true;
  for (const b of document.querySelectorAll('[data-pick]')) b.disabled = !lib.dialogs;
}

// 服务端弹「选择文件夹」对话框：先 POST 开一个选择任务，再轮询结果
async function pickFolder(kind, inputId, button) {
  const msg = $("lib-msg");
  msg.hidden = true;
  const old = button.textContent;
  button.disabled = true;
  button.textContent = "等对话框…";
  try {
    const { id, error } = await api("/api/browse", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind, initial: $(inputId).value.trim() }),
    });
    if (error) throw new Error(error);
    for (let i = 0; i < 240; i++) {
      await sleep(750);
      const got = await api(`/api/browse/${id}`);
      if (got.state === "waiting") continue;
      if (got.state === "picked") { $(inputId).value = got.path; break; }
      if (got.error) { msg.hidden = false; msg.textContent = got.error; }
      break;
    }
  } catch (e) {
    msg.hidden = false;
    msg.textContent = `选不了：${e.message}`;
  } finally {
    button.disabled = false;
    button.textContent = old;
  }
}

document.querySelectorAll("[data-pick]").forEach((b) =>
  b.addEventListener("click", () => pickFolder(b.dataset.pick, b.dataset.pick === "library" ? "lib-root" : "lib-drafts", b)));

$("lib-save").addEventListener("click", async () => {
  const msg = $("lib-msg");
  msg.hidden = true;
  const root = $("lib-root").value.trim();
  const drafts = $("lib-drafts").value.trim();
  if (!root) {
    msg.hidden = false;
    msg.textContent = "库位置不能为空（想回到默认的 ./out，用命令行 --out 或不带参数的 serve）";
    return;
  }
  try {
    settingsCache = await api("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ defaults: { library_root: root, drafts_root: drafts } }),
    });
    fillLibrary(settingsCache.library || {});
    fillDefaults(settingsCache.defaults || {});
    toast("已切换到 " + (settingsCache.library?.root || root));
    await load();
  } catch (e) {
    msg.hidden = false;
    msg.textContent = `切换失败：${e.message}`;
  }
});

$("set-close").addEventListener("click", () => $("settings").close());
$("def-close").addEventListener("click", () => $("settings").close());
$("lib-close").addEventListener("click", () => $("settings").close());
$("settings").addEventListener("click", (e) => { if (e.target.id === "settings") e.target.close(); });
$("settings-open").addEventListener("click", openSettings);

function toast(msg) {
  const t = el(`<div class="toast">${esc(msg)}</div>`);
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 4200);
}

window.addEventListener("hashchange", () => { if (projects.length) route(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") document.querySelectorAll("dialog[open]").forEach((d) => d.close());
});

load();
