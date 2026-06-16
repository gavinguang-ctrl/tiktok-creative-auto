let uploadedImagePaths = [];
let uploadedVideoPaths = [];
let currentTaskId = null;
let queuePollTimer = null;

document.addEventListener("DOMContentLoaded", () => {
  loadHistory();
  startQueuePolling();
  renderImageThumbs();

  document.getElementById("mainForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    await previewPrompt();
  });

  // Trend source change controls country visibility
  document.getElementById("trendSource").addEventListener("change", updateCountryVisibility);
  updateCountryVisibility();

  // Picking image files uploads + appends them immediately (thumbnails update).
  document.getElementById("imageFiles").addEventListener("change", onImageFilesPicked);
  document.getElementById("videoFiles").addEventListener("change", (e) => showFileList("videoList", e.target.files));
});

function updateCountryVisibility() {
  const source = document.getElementById("trendSource").value;
  const countryGroup = document.getElementById("countryGroup");
  countryGroup.style.display = source === "top_ads" ? "" : "none";
}

// ===== Autofill from product URL =====
// Helper: basename of a path (handles both / and \ separators).
function baseName(p) {
  return (p || "").split(/[\\/]/).pop();
}

// Render the product-image thumbnails from uploadedImagePaths, plus an "add" tile.
function renderImageThumbs() {
  const grid = document.getElementById("imageThumbs");
  if (!grid) return;
  const tiles = uploadedImagePaths
    .map((p, i) => {
      const name = baseName(p);
      const src = `/api/uploads/${encodeURIComponent(name)}`;
      return `
        <div class="thumb" title="${escapeHtml(name)}">
          <img src="${src}" alt="${escapeHtml(name)}" loading="lazy"
               onerror="this.classList.add('broken')">
          <button type="button" class="thumb-del" title="删除"
                  onclick="removeImage(${i})">×</button>
        </div>`;
    })
    .join("");
  const addTile = `
    <button type="button" class="thumb-add" onclick="document.getElementById('imageFiles').click()" title="添加图片">
      <span>+</span><small>添加</small>
    </button>`;
  grid.innerHTML = tiles + addTile;
}

// Upload picked files immediately and APPEND their paths (never overwrite).
async function onImageFilesPicked(e) {
  const input = e.target;
  if (!input.files || !input.files.length) return;
  const grid = document.getElementById("imageThumbs");
  if (grid) grid.classList.add("uploading");
  try {
    const form = new FormData();
    for (const f of input.files) form.append("files", f);
    const resp = await fetch("/api/upload", { method: "POST", body: form });
    const data = await resp.json();
    const paths = data.paths || [];
    // Append, de-duplicating by basename.
    const seen = new Set(uploadedImagePaths.map(baseName));
    for (const p of paths) {
      if (!seen.has(baseName(p))) { uploadedImagePaths.push(p); seen.add(baseName(p)); }
    }
  } catch (err) {
    alert("图片上传失败: " + err.message);
  } finally {
    input.value = "";  // allow re-picking the same file
    if (grid) grid.classList.remove("uploading");
    renderImageThumbs();
  }
}

// Remove one image: just deselect it (drop from the upload list). The file stays
// on disk — we only un-select it from this task.
function removeImage(index) {
  if (uploadedImagePaths[index] === undefined) return;
  uploadedImagePaths.splice(index, 1);
  renderImageThumbs();
}

function clearTaskForm() {
  // Reset all task fields + uploaded media so a new task starts blank.
  ["productName", "productPrice", "productDetails", "sellingPoints"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.value = "";
  });
  uploadedImagePaths = [];
  uploadedVideoPaths = [];
  renderImageThumbs();
  const vidList = document.getElementById("videoList");
  if (vidList) vidList.textContent = "";
  const imgInput = document.getElementById("imageFiles");
  if (imgInput) imgInput.value = "";
  const vidInput = document.getElementById("videoFiles");
  if (vidInput) vidInput.value = "";
  // Hide any stale prompt preview
  const preview = document.getElementById("promptPreview");
  if (preview) preview.classList.add("hidden");
  const genPrompt = document.getElementById("generatedPrompt");
  if (genPrompt) genPrompt.value = "";
}

async function autofillFromUrl() {
  const url = document.getElementById("productLink").value.trim();
  const status = document.getElementById("autofillStatus");
  const btn = document.getElementById("autofillBtn");
  if (!url) { alert("请先填写产品链接"); return; }

  // New task: clear all old content (fields + images) before filling.
  clearTaskForm();

  btn.disabled = true;
  status.classList.remove("hidden");
  status.classList.remove("err");
  status.textContent = "正在打开商品页并自动填充，请稍候（约1-2分钟）...";

  try {
    const form = new FormData();
    form.append("product_url", url);
    const resp = await fetch("/api/autofill", { method: "POST", body: form });
    const data = await resp.json();
    if (!resp.ok) {
      status.classList.add("err");
      status.textContent = "自动填充失败: " + (data.error || resp.statusText);
      return;
    }

    if (data.product_details) document.getElementById("productDetails").value = data.product_details;
    if (data.selling_points) document.getElementById("sellingPoints").value = data.selling_points;
    if (data.product_name) document.getElementById("productName").value = data.product_name;

    if (Array.isArray(data.image_paths) && data.image_paths.length) {
      uploadedImagePaths = data.image_paths;
      renderImageThumbs();
    }

    const mediaN = data.media_image_count || 0;
    const reviewN = data.review_image_count || 0;
    status.textContent =
      `已填充：名称${data.product_name ? "✓" : "—"} 描述${data.product_details ? "✓" : "—"} ` +
      `卖点${data.selling_points ? "✓" : "—"}，商品图 ${mediaN} 张 + 评论手持图 ${reviewN} 张` +
      (data.removed_count ? `（剔除 ${data.removed_count} 张含人脸）` : "");
  } catch (e) {
    status.classList.add("err");
    status.textContent = "自动填充失败: " + e.message;
  } finally {
    btn.disabled = false;
  }
}

// ===== Tab switching =====
function switchTab(name) {
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
  document.getElementById("tab-" + name).classList.remove("hidden");
  document.querySelector(`.tab-btn[data-tab="${name}"]`).classList.add("active");
  if (name === "history" || name === "favorites") loadHistory();
  if (name === "downloads") loadResults();
  if (name === "template") loadTemplate();
}

// ===== History & Favorites (backend) =====
let historyCache = [];

async function loadHistory() {
  try {
    const resp = await fetch("/api/history");
    const data = await resp.json();
    historyCache = data.history || [];
  } catch (e) {
    historyCache = [];
  }
  renderHistory();
  renderFavorites();
}

function escapeHtml(s) {
  return (s || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function historyItemHtml(t, listName) {
  const star = t.favorite ? "★" : "☆";
  const promptPreview = t.prompt
    ? `<details class="prompt-fold"><summary>查看提示词</summary><pre>${escapeHtml(t.prompt)}</pre></details>`
    : "";
  return `
    <div class="history-item">
      <input type="checkbox" class="hsel-${listName}" value="${t.id}">
      <div class="history-info" onclick="loadFromHistory('${t.id}')">
        <strong>${escapeHtml(t.product_name) || "未命名"}</strong>
        <span>${escapeHtml(t.country)} · ${escapeHtml(t.category) || "默认趋势"} · ${t.video_count}个视频</span>
        <small>${t.time}</small>
        ${promptPreview}
      </div>
      <div class="history-actions">
        <button class="btn-small btn-star ${t.favorite ? "on" : ""}" onclick="toggleFav('${t.id}')">${star}</button>
        <button class="btn-small btn-danger" onclick="deleteHistory('${t.id}')">删除</button>
      </div>
    </div>`;
}

function renderHistory() {
  const c = document.getElementById("historyList");
  if (!historyCache.length) { c.innerHTML = '<p class="empty-hint">暂无历史任务</p>'; return; }
  c.innerHTML = historyCache.map((t) => historyItemHtml(t, "history")).join("");
}

function renderFavorites() {
  const c = document.getElementById("favoritesList");
  const favs = historyCache.filter((t) => t.favorite);
  if (!favs.length) { c.innerHTML = '<p class="empty-hint">暂无收藏，点击历史任务的 ☆ 收藏</p>'; return; }
  c.innerHTML = favs.map((t) => historyItemHtml(t, "favorites")).join("");
}

function loadFromHistory(id) {
  const t = historyCache.find((x) => x.id === id);
  if (!t) return;
  switchTab("new");
  document.getElementById("productName").value = t.product_name || "";
  document.getElementById("productPrice").value = t.product_price || "";
  document.getElementById("productDetails").value = t.product_details || "";
  document.getElementById("sellingPoints").value = t.selling_points || "";
  document.getElementById("productLink").value = t.product_link || "";
  document.getElementById("country").value = t.country || "越南";
  document.getElementById("language").value = t.language || "越南语";
  document.getElementById("subtitleEnabled").checked = t.subtitle_enabled !== false;
  document.getElementById("category").value = t.category || "";
  document.getElementById("trendSource").value = t.trend_source || "top_ads";
  updateCountryVisibility();
  document.getElementById("videoCount").value = t.video_count || "0";
  document.getElementById("startTrendIndex").value = t.start_trend_index || "0";
  uploadedImagePaths = t.image_paths || [];
  uploadedVideoPaths = t.video_paths || [];
  renderImageThumbs();
  document.getElementById("videoList").textContent = uploadedVideoPaths.map((p) => p.split(/[\\\/]/).pop()).join(", ");
}

async function deleteHistory(id) {
  await fetch(`/api/history/${id}`, { method: "DELETE" });
  loadHistory();
}

async function toggleFav(id) {
  await fetch(`/api/history/${id}/favorite`, { method: "POST" });
  loadHistory();
}

function toggleSelectAll(listName) {
  const selector = listName === "downloads" ? ".rsel" : `.hsel-${listName}`;
  const boxes = document.querySelectorAll(selector);
  const anyUnchecked = Array.from(boxes).some((b) => !b.checked);
  boxes.forEach((b) => (b.checked = anyUnchecked));
}

async function runSelected(listName) {
  const ids = Array.from(document.querySelectorAll(`.hsel-${listName}:checked`)).map((b) => b.value);
  if (!ids.length) { alert("请先勾选任务"); return; }
  const form = new FormData();
  form.append("history_ids", ids.join(","));
  const resp = await fetch("/api/run/batch", { method: "POST", body: form });
  const data = await resp.json();
  alert(`已加入队列 ${data.count} 个任务`);
  switchTab("new");
  refreshQueue();
}

// ===== Core: upload / preview / run =====
function showFileList(containerId, files) {
  document.getElementById(containerId).textContent = Array.from(files).map((f) => f.name).join(", ");
}

async function uploadFiles(inputId) {
  const input = document.getElementById(inputId);
  if (!input.files.length) return [];
  const form = new FormData();
  for (const f of input.files) form.append("files", f);
  const resp = await fetch("/api/upload", { method: "POST", body: form });
  const data = await resp.json();
  return data.paths || [];
}

async function previewPrompt() {
  const form = new FormData();
  form.append("product_name", document.getElementById("productName").value);
  form.append("product_price", document.getElementById("productPrice").value);
  form.append("product_details", document.getElementById("productDetails").value);
  form.append("selling_points", document.getElementById("sellingPoints").value);
  form.append("product_link", document.getElementById("productLink").value);
  form.append("country", document.getElementById("country").value);
  form.append("language", document.getElementById("language").value);
  form.append("subtitle_enabled", document.getElementById("subtitleEnabled").checked);

  const resp = await fetch("/api/preview-prompt", { method: "POST", body: form });
  const data = await resp.json();
  document.getElementById("generatedPrompt").value = data.prompt;
  document.getElementById("promptPreview").classList.remove("hidden");
  document.getElementById("mainForm").classList.add("hidden");
}

function hidePreview() {
  document.getElementById("promptPreview").classList.add("hidden");
  document.getElementById("mainForm").classList.remove("hidden");
}

async function confirmAndRun() {
  document.getElementById("promptPreview").classList.add("hidden");
  document.getElementById("mainForm").classList.remove("hidden");

  const statusPanel = document.getElementById("statusPanel");
  const statusMsg = document.getElementById("statusMessage");
  const progressFill = document.getElementById("progressFill");
  const resultsList = document.getElementById("resultsList");

  statusPanel.classList.remove("hidden");
  resultsList.innerHTML = "";
  statusMsg.textContent = "上传文件中...";
  progressFill.style.width = "0%";
  progressFill.style.background = "#0066cc";

  // Images are uploaded immediately when picked (see onImageFilesPicked), so
  // uploadedImagePaths is already the curated list — do NOT re-upload/overwrite.
  const videoInput = document.getElementById("videoFiles");
  try {
    if (videoInput.files.length > 0) uploadedVideoPaths = await uploadFiles("videoFiles");
  } catch (e) {
    console.error("Upload failed:", e);
  }

  const fields = {
    product_name: document.getElementById("productName").value,
    product_price: document.getElementById("productPrice").value,
    product_details: document.getElementById("productDetails").value,
    selling_points: document.getElementById("sellingPoints").value,
    product_link: document.getElementById("productLink").value,
    country: document.getElementById("country").value,
    language: document.getElementById("language").value,
    subtitle_enabled: document.getElementById("subtitleEnabled").checked,
    category: document.getElementById("category").value,
    trend_source: document.getElementById("trendSource").value,
    video_count: document.getElementById("videoCount").value,
    start_trend_index: document.getElementById("startTrendIndex").value,
    image_paths: uploadedImagePaths.join(","),
    video_paths: uploadedVideoPaths.join(","),
    custom_prompt: document.getElementById("generatedPrompt").value,
  };

  // Save to history (with the edited prompt)
  const histForm = new FormData();
  for (const [k, v] of Object.entries(fields)) histForm.append(k, v);
  histForm.append("prompt", fields.custom_prompt);
  await fetch("/api/history", { method: "POST", body: histForm });
  loadHistory();

  const form = new FormData();
  for (const [k, v] of Object.entries(fields)) form.append(k, v);

  statusMsg.textContent = "加入队列...";
  const resp = await fetch("/api/run", { method: "POST", body: form });
  const data = await resp.json();
  if (!resp.ok) { statusMsg.textContent = `错误: ${data.error}`; return; }

  currentTaskId = data.task_id;
  if (data.position > 1) {
    statusMsg.textContent = `已加入队列，前面还有 ${data.position - 1} 个任务`;
  }
  document.getElementById("stopTaskBtn").style.display = "";
  connectWebSocket(data.task_id);
  refreshQueue();
}

// ===== Queue =====
function startQueuePolling() {
  refreshQueue();
  queuePollTimer = setInterval(refreshQueue, 5000);
}

async function refreshQueue() {
  try {
    const resp = await fetch("/api/queue");
    const data = await resp.json();
    renderQueue(data.queue || []);
  } catch (e) {}
}

function renderQueue(queue) {
  const banner = document.getElementById("queueBanner");
  const live = queue.filter((q) => ["queued", "running", "pending"].includes(q.status));
  if (!live.length) { banner.classList.add("hidden"); banner.innerHTML = ""; return; }
  banner.classList.remove("hidden");
  banner.innerHTML =
    "<strong>任务队列：</strong>" +
    live.map((q) => {
      const tag = q.status === "running" ? "运行中" : "等待";
      const click = q.status === "running" ? ` onclick="reconnectTask('${q.task_id}')" style="cursor:pointer"` : "";
      return `<span class="queue-chip ${q.status}"${click}>${escapeHtml(q.name)} (${tag})</span>`;
    }).join(" → ");

  // If a task is running but the page isn't watching it (e.g. after reload),
  // auto-reconnect to its status stream so the panel isn't frozen/empty.
  const running = live.find((q) => q.status === "running");
  if (running && !currentTaskId) {
    reconnectTask(running.task_id, false);
  }
}

function reconnectTask(taskId, focus = true) {
  currentTaskId = taskId;
  if (focus) switchTab("new");
  const statusPanel = document.getElementById("statusPanel");
  statusPanel.classList.remove("hidden");
  document.getElementById("stopTaskBtn").style.display = "";
  document.getElementById("progressFill").style.background = "";
  connectWebSocket(taskId);
}

// ===== WebSocket / status =====
let pollTimer = null;

function connectWebSocket(taskId) {
  let taskDone = false;
  const ws = new WebSocket(`ws://localhost:8000/ws/${taskId}`);
  const statusMsg = document.getElementById("statusMessage");
  const progressFill = document.getElementById("progressFill");
  const loopStatus = document.getElementById("loopStatus");
  const resultsList = document.getElementById("resultsList");

  ws.onmessage = (event) => {
    const data = JSON.parse(event.data);
    statusMsg.textContent = data.message || data.status;
    if (data.total_videos > 1) {
      loopStatus.textContent = `第 ${data.current_video}/${data.total_videos} 个视频`;
      const pct = Math.round(((data.current_video - 1) / data.total_videos) * 100);
      progressFill.style.width = pct + "%";
    }
    if (data.result_paths && data.result_paths.length > 0) {
      resultsList.innerHTML = data.result_paths
        .map((p, i) => `<a class="btn-download" href="/api/run/${taskId}/result/${i + 1}" download>下载视频 ${i + 1}</a>`)
        .join(" ");
    }
    if (data.status === "completed") {
      taskDone = true;
      progressFill.style.width = "100%";
      loopStatus.textContent = `全部完成 (${data.result_paths.length} 个视频)`;
      document.getElementById("stopTaskBtn").style.display = "none";
      refreshQueue();
      ws.close();
    } else if (data.status === "failed" || data.status === "stopped") {
      taskDone = true;
      progressFill.style.width = "100%";
      if (data.status === "failed") progressFill.style.background = "#ff5066";
      document.getElementById("stopTaskBtn").style.display = "none";
      refreshQueue();
      ws.close();
    }
  };
  ws.onerror = () => {
    if (!taskDone) pollStatus(taskId);
  };
  ws.onclose = () => {
    // If the task is still running when the socket drops (tab switch, blip),
    // fall back to polling so the panel keeps updating instead of freezing.
    if (!taskDone) pollStatus(taskId);
  };
}

async function pollStatus(taskId) {
  if (pollTimer) return;  // avoid stacking pollers
  const statusMsg = document.getElementById("statusMessage");
  const progressFill = document.getElementById("progressFill");
  const resultsList = document.getElementById("resultsList");
  const loopStatus = document.getElementById("loopStatus");
  pollTimer = setInterval(async () => {
    try {
      const resp = await fetch(`/api/run/${taskId}/status`);
      const data = await resp.json();
      statusMsg.textContent = data.message || data.status;
      if (data.total_videos > 1) {
        loopStatus.textContent = `第 ${data.current_video}/${data.total_videos} 个视频`;
      }
      if (data.result_paths && data.result_paths.length > 0) {
        resultsList.innerHTML = data.result_paths
          .map((p, i) => `<a class="btn-download" href="/api/run/${taskId}/result/${i + 1}" download>下载视频 ${i + 1}</a>`)
          .join(" ");
      }
      if (["completed", "failed", "stopped"].includes(data.status)) {
        clearInterval(pollTimer);
        pollTimer = null;
        progressFill.style.width = "100%";
        document.getElementById("stopTaskBtn").style.display = "none";
        refreshQueue();
      }
    } catch (e) {}
  }, 3000);
}


async function stopTask() {
  if (!currentTaskId) return;
  try {
    await fetch(`/api/run/${currentTaskId}/stop`, { method: "POST" });
  } catch (e) {}
  document.getElementById("stopTaskBtn").style.display = "";
  currentTaskId = null;
  refreshQueue();
}

// ===== Template =====
async function loadTemplate() {
  const resp = await fetch("/api/template");
  const data = await resp.json();
  document.getElementById("templateEditor").value = data.text || "";
  document.getElementById("templateStatus").textContent = data.is_default ? "当前为默认模板" : "当前为自定义模板";
}

async function saveTemplate() {
  const text = document.getElementById("templateEditor").value;
  const form = new FormData();
  form.append("text", text);
  await fetch("/api/template", { method: "POST", body: form });
  document.getElementById("templateStatus").textContent = "已保存，后续任务生效";
}

async function resetTemplate() {
  const resp = await fetch("/api/template/reset", { method: "POST" });
  const data = await resp.json();
  document.getElementById("templateEditor").value = data.text || "";
  document.getElementById("templateStatus").textContent = "已恢复默认模板";
}

// ===== Download Center =====
async function loadResults() {
  const resp = await fetch("/api/results");
  const data = await resp.json();
  renderResults(data.results || []);
}

function renderResults(groups) {
  const c = document.getElementById("resultsCenter");
  if (!groups.length) { c.innerHTML = '<p class="empty-hint">暂无下载结果</p>'; return; }
  c.innerHTML = groups.map((g) => {
    const files = g.files.map((f) => {
      const newTag = f.is_new ? '<span class="new-tag">NEW</span>' : "";
      return `<a class="btn-download ${f.is_new ? "is-new" : ""}" href="${f.url}" download>${escapeHtml(f.filename)}${newTag}</a>`;
    }).join(" ");
    const zipBtn = g.files.length
      ? `<button class="btn-small" onclick="zipTask('${g.task_id}')">📦 打包下载本任务</button>`
      : "";
    return `
      <div class="result-group">
        <div class="result-head">
          <input type="checkbox" class="rsel" value="${g.task_id}">
          <strong>${escapeHtml(g.name)}</strong>
          <small>${g.time} · ${g.files.length} 个视频</small>
          ${zipBtn}
        </div>
        <div class="result-files">${files || '<span class="empty-hint">无文件</span>'}</div>
      </div>`;
  }).join("");
}

function zipTask(taskId) {
  // Trigger the browser to download the task's zip directly.
  window.location.href = `/api/results/${taskId}/zip`;
}

async function zipSelected() {
  const ids = Array.from(document.querySelectorAll(".rsel:checked")).map((b) => b.value);
  if (!ids.length) { alert("请先勾选任务名"); return; }
  const status = document.getElementById("rescanStatus");
  status.textContent = "打包中，请稍候...";
  try {
    const form = new FormData();
    form.append("task_ids", ids.join(","));
    const resp = await fetch("/api/results/zip", { method: "POST", body: form });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      status.textContent = "打包失败: " + (err.error || resp.statusText);
      return;
    }
    // Extract filename from Content-Disposition, then save the blob
    const cd = resp.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename\*?=(?:UTF-8'')?["']?([^"';]+)/i);
    const fname = m ? decodeURIComponent(m[1]) : `videos_${ids.length}tasks.zip`;
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = fname; document.body.appendChild(a); a.click();
    a.remove(); URL.revokeObjectURL(url);
    status.textContent = `已打包 ${ids.length} 个任务的视频`;
  } catch (e) {
    status.textContent = "打包失败: " + e.message;
  }
}

async function rescanSelected() {
  const ids = Array.from(document.querySelectorAll(".rsel:checked")).map((b) => b.value);
  const isAll = !ids.length;
  if (isAll && !confirm("未选择具体任务，将对所有任务重新探测下载，确认？")) return;
  const status = document.getElementById("rescanStatus");
  status.textContent = isAll
    ? "已加入队列，正在对全部任务重新探测下载..."
    : "已加入队列，重新探测下载中...";
  const form = new FormData();
  form.append("task_ids", ids.join(","));  // empty string = all
  const resp = await fetch("/api/results/rescan", { method: "POST", body: form });
  const data = await resp.json();
  if (!resp.ok) { status.textContent = "错误: " + (data.error || ""); return; }
  // poll rescan task status
  const interval = setInterval(async () => {
    const r = await fetch(`/api/run/${data.task_id}/status`);
    const s = await r.json();
    status.textContent = s.message || s.status;
    if (s.status === "completed" || s.status === "failed") {
      clearInterval(interval);
      loadResults();
    }
  }, 3000);
  refreshQueue();
}



