const state = { workspace: null, brands: [], session: { required: false, team_name: "This computer", admin: false } };

const PAGE = {
  home: ["Home", "Where this search stands, and what to do next."],
  usecase: ["Use case", "Saved on this machine and sent with every model call."],
  artifacts: ["Artifact repository", "Your repos (read-only), the strategy library Melody writes to, your judgment lists and query logs, and the cluster."],
  categories: ["Query categories", "Infer categories from the documents, then add your own."],
  judging: ["Judging", "The rubric, the LLM judge, and grades to check."],
  performance: ["Performance", "Average nDCG, grades 1 to 3, and points received out of points available."],
  compare: ["Compare", "The same query, two strategies. Facets when a field is worth filtering."],
  architecture: ["Architecture", "The strategy as a flow, a rendered query, the index settings, and the mapping."],
};

const SLOTS = [
  ["strategy_library", "Strategy library"],
  ["search_api", "search-api"],
  ["search_ui", "search-ui"],
  ["judgments", "Judgment lists"],
  ["query_logs", "Query logs"],
];

const SLOT_HELP = {
  search_api: "Read-only. Your search API: Melody reads how it calls Elasticsearch, and never changes it.",
  search_ui: "Read-only. Your search page: Melody reads which facets it shows, and never changes it.",
  strategy_library: "Melody writes here: each strategy's search/api.py, ingest, and README, plus judgments/ and query-logs/ folders for your files. It pulls on its own and commits only when you ask.",
  judgments: "Read-only. Your judgment lists (any format), combined with the LLM judge's grades.",
  query_logs: "Read-only. Real searches, used to infer categories and pick queries to test.",
};

const $ = (id) => document.getElementById(id);

function show(name) {
  for (const view of document.querySelectorAll(".view")) view.classList.add("hidden");
  $(name).classList.remove("hidden");
  for (const button of document.querySelectorAll(".nav")) {
    button.classList.toggle("on", button.dataset.view === name);
  }
  document.body.dataset.page = name;
  const [title, sub] = PAGE[name];
  $("page-title").textContent = title;
  $("page-sub").textContent = sub;
  if (name === "performance") loadPerformance();
  if (name === "judging") loadJudging();
  if (name === "compare") renderCompare();
  if (name === "architecture") renderArchitecture();
}

document.querySelectorAll(".nav").forEach((button) => {
  button.addEventListener("click", () => show(button.dataset.view));
});

function fitStaff() {
  const svg = document.querySelector(".brand .staff-score");
  if (!svg || document.body.classList.contains("side-collapsed")) return;
  const width = Math.round(svg.getBoundingClientRect().width);
  if (width < 40) return;
  svg.setAttribute("viewBox", `0 0 ${width} 36`);
  for (const line of svg.querySelectorAll("line")) line.setAttribute("x2", String(width));
  const maskRect = svg.querySelector("mask rect");
  maskRect.setAttribute("width", String(width + 40));
  const x = String(width / 2);
  for (const text of svg.querySelectorAll(".staff-glyph")) text.setAttribute("x", x);
}

function setSide(collapsed) {
  document.body.classList.toggle("side-collapsed", collapsed);
  localStorage.setItem("melody-side", collapsed ? "closed" : "open");
  $("side-collapse").setAttribute("aria-expanded", String(!collapsed));
  if (!collapsed) requestAnimationFrame(fitStaff);
}

if (localStorage.getItem("melody-side") === "closed") setSide(true);
$("side-collapse").addEventListener("click", () => setSide(true));
$("side-mark").addEventListener("click", () => setSide(false));
addEventListener("resize", fitStaff);
document.fonts.ready.then(fitStaff);
fitStaff();

async function post(url, body, signal) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  const payload = await response.json().catch(() => ({}));
  if (response.status === 401) {
    const detail = typeof payload.detail === "string" ? payload.detail : "Sign in.";
    if (detail === "Sign in.") showLogin();
    throw new Error(detail);
  }
  if (!response.ok) {
    const detail = payload.detail || "Request failed.";
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return payload;
}

function setStatus(id, message, kind) {
  const node = $(id);
  node.textContent = message;
  node.className = "status" + (kind ? " " + kind : "");
}

function formatBytes(value) {
  if (value == null || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return String(value);
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / (1024 * 1024)).toFixed(1) + " MB";
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function slotLabel(slot) {
  const found = SLOTS.find((item) => item[0] === slot);
  return found ? found[1] : (slot || "the checkout");
}

// Strategies are numbered like issues: "#3 Brand-weighted field boost".
function strategyLabel(row) {
  return row.number != null ? `#${row.number} ${row.name}` : row.name;
}

function strategyName(id) {
  const rows = (state.workspace && state.workspace.strategies) || [];
  const row = rows.find((item) => item.id === id || item.name === id);
  return row ? strategyLabel(row) : (id || "the strategy");
}

function repoName(slot) {
  const value = state.workspace && state.workspace.artifacts && state.workspace.artifacts[slot]
    ? state.workspace.artifacts[slot].value
    : "";
  return value || slotLabel(slot);
}

function fillUseCase(useCase) {
  const form = $("use-form");
  for (const field of form.elements) {
    if (field.name && Object.prototype.hasOwnProperty.call(useCase, field.name)) {
      field.value = useCase[field.name] || "";
    }
  }
}

let homeRender = 0;

function renderHome() {
  const mine = ++homeRender;
  Promise.all([
    fetch("/api/performance").then((r) => r.json()),
    fetch("/api/datasets").then((r) => r.json()),
  ]).then(([report, info]) => {
    if (mine !== homeRender) return;
    drawHome(report, info);
  }).catch(() => {});
}

function drawHome(report, info) {
  const rows = report.strategies || [];
  const best = rows[0];
  const dataset = (info.datasets || []).find((d) => d.name === info.active) || {};
  const categories = state.workspace.categories || [];
  const queries = categories.reduce((n, c) => n + (c.queries || []).length, 0);
  const sources = (best && best.sources) || {};
  const judged = (sources.human || 0) + (sources.llm || 0) + (sources.confirmed || 0);
  const top10 = judged + (sources.unjudged || 0);
  const unjudgedShare = top10 ? (sources.unjudged || 0) / top10 : 0;
  const score = best ? Number(best.ndcg) : 0;
  const pct = Math.round(score * 1000) / 10;
  const weakest = best ? [...(best.categories || [])].filter((c) => c.queries).sort((a, b) => a.ndcg - b.ndcg)[0] : null;
  $("home-hero").innerHTML = `
    <div class="hero-head">
      <div>
        <p class="hero-kicker">Sample use case</p>
        <h2 class="hero-title">${escapeHtml(dataset.label || info.active || "")}</h2>
        <p class="hint">${escapeHtml(dataset.description || "")}</p>
      </div>
      <button type="button" class="ghost" data-jump="usecase">Switch</button>
    </div>
    ${best ? `
    <div class="hero-score">
      <div class="hero-score-line"><span>Overall best: <strong>${escapeHtml(best.label)}</strong></span><strong class="hero-pct">${pct}%</strong></div>
      <div class="score-track" title="nDCG@10. 60% passes."><div class="score-fill" style="width:${Math.min(100, pct)}%"></div><div class="score-pass"></div></div>
      <p class="hint">nDCG@10 · ${score >= 0.6 ? "passing" : `${Math.round((0.6 - score) * 1000) / 10} points below the 60% pass line`}${weakest ? ` · weakest category: ${escapeHtml(weakest.category)} (${Math.round(weakest.ndcg * 1000) / 10}%)` : ""}</p>
    </div>` : "<p class='hint'>No strategy measured yet.</p>"}
    <div class="hero-stats">
      <span><strong>${queries}</strong> test queries</span>
      <span><strong>${categories.length}</strong> categories</span>
      <span><strong>${rows.length}</strong> strategies</span>
      <span><strong>${top10 ? Math.round((1 - unjudgedShare) * 100) : 0}%</strong> of top-10 results judged</span>
      <span><strong>$${Number((report.spend || {}).usd || 0).toFixed(2)}</strong> spent today</span>
    </div>`;
  const steps = [];
  if (categories.length < 10) steps.push(["Infer more query categories", `${categories.length} categories so far. Inferring adds query shapes the test is missing.`, "jump", "categories"]);
  if (unjudgedShare > 0.25) steps.push(["Run the LLM judge", `${Math.round(unjudgedShare * 100)}% of the best strategy's top-10 results are unjudged and count as not relevant.`, "jump", "judging"]);
  if (weakest && score < 0.9) steps.push([`Ask why ${weakest.category} is weak`, "Melody finds the failing queries, the cause, and the fixes to try.", "ask", `Why is the ${weakest.category} category weak, and what can we do about it?`]);
  if (!((state.workspace.artifacts || {}).strategy_library || {}).value) steps.push(["Connect the strategy library", "Where each strategy's search code, your judgment lists, and query logs live.", "jump", "artifacts"]);
  if (rows.length >= 2) steps.push(["Compare the top two strategies", `${rows[0].label} against ${rows[1].label}, side by side.`, "jump", "compare"]);
  $("home-steps").innerHTML = `<h2>Next steps</h2><div class="step-list">${steps.slice(0, 4).map(([title, why, kind, target], n) => `
    <button type="button" class="next-step" data-kind="${kind}" data-target="${escapeHtml(target)}">
      <span class="step-n">${n + 1}</span><span class="step-body"><strong>${escapeHtml(title)}</strong><span>${escapeHtml(why)}</span></span><span class="step-go">›</span>
    </button>`).join("")}</div>`;
  $("home-steps").querySelectorAll(".next-step").forEach((button) => button.addEventListener("click", () => {
    if (button.dataset.kind === "jump") return show(button.dataset.target);
    setChatHidden(false);
    sendMessage(button.dataset.target);
  }));
  $("home-strategies").innerHTML = rows.length ? rows.slice(0, 6).map((row) => {
    const value = Math.round(Number(row.ndcg) * 1000) / 10;
    return `<button type="button" class="home-rank" data-open="${escapeHtml(row.id)}">
      <span class="rank-name">${escapeHtml(row.label)}${row.stale ? ' <span class="stale-badge">stale</span>' : ""}</span>
      <span class="rank-bar"><span style="width:${Math.min(100, value)}%;background:${ndcgColor(row.ndcg)}"></span></span>
      <span class="rank-pct">${value}%</span>
      <span class="rank-what">${escapeHtml(row.what_it_does || "")}</span>
    </button>`;
  }).join("") + (rows.length > 6 ? `<p class="hint">${rows.length - 6} more on the Performance page.</p>` : "") : "<p class='hint'>No saved strategies yet.</p>";
  $("home-strategies").querySelectorAll(".home-rank").forEach((button) => button.addEventListener("click", () => {
    show("performance");
    setTimeout(() => { const card = $("perf-" + button.dataset.open); if (card) { card.open = true; card.scrollIntoView({ block: "start" }); } }, 600);
  }));
  const runs = [...(state.workspace.runs || [])].sort((a, b) => String(b.created).localeCompare(String(a.created))).slice(0, 5);
  $("home-runs").innerHTML = runs.length ? `<ul class="run-list">${runs.map((run) => `
    <li><span>${escapeHtml((state.workspace.strategies || []).some((x) => x.id === run.strategy_id) ? strategyName(run.strategy_id) : `${run.strategy_name || "A strategy"} (deleted)`)}</span><strong>${run.ndcg != null ? Math.round(run.ndcg * 1000) / 10 + "%" : "—"}</strong><span class="hint">${escapeHtml(new Date(run.created).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }))}</span></li>`).join("")}</ul>`
    : "<p class='hint'>No dated measures yet. Measure a strategy from Performance to keep a record.</p>";
  $("home-hero").querySelectorAll("[data-jump]").forEach((button) => button.addEventListener("click", () => show(button.dataset.jump)));
}

async function loadImports() {
  try {
    const info = await (await fetch("/api/imports")).json();
    const files = (info.judgment_files || []).length + (info.log_files || []).length;
    const lines = [];
    if (!files) lines.push("No files yet. Put judgment lists in judgments/ and query logs in query-logs/ in the strategy library (each folder has a README with the formats), or connect their checkouts above.");
    else {
      lines.push(`Judgment lists: ${info.grades} grades for ${info.judged_queries} queries in ${(info.judgment_files || []).length} files.`);
      lines.push(`Query logs: ${info.logged_queries} distinct searches in ${(info.log_files || []).length} files${(info.top_logged || []).length ? `; most searched: ${info.top_logged.slice(0, 5).map(([q, n]) => `“${q}” (${n})`).join(", ")}` : ""}.`);
    }
    (info.problems || []).forEach((problem) => lines.push("Problem: " + problem));
    $("imports-summary").innerHTML = lines.map((line) => `<p>${escapeHtml(line)}</p>`).join("");
  } catch {}
}

function renderArtifacts() {
  const artifacts = state.workspace.artifacts || {};
  $("artifact-form").innerHTML = SLOTS.map(([slot, label]) => `
    <fieldset>
      <legend>${escapeHtml(label)}${slot === "strategy_library" ? "" : ' <span class="readonly-badge">read-only</span>'}</legend>
      <p class="hint">${escapeHtml(SLOT_HELP[slot] || "")}</p>
      <label>Path or owner/repo
        <input data-slot="${slot}" value="${escapeHtml((artifacts[slot] || {}).value || "")}" placeholder="/path/to/checkout or owner/repo" />
      </label>
      <div class="drop" data-slot="${slot}">
        Drop a .zip here
        <input class="zip-file" type="file" accept=".zip,application/zip" />
      </div>
    </fieldset>`).join("") + `<button class="primary" type="submit">Save artifacts</button>`;
  $("artifact-form").querySelectorAll(".drop").forEach((zone) => {
    const fileInput = zone.querySelector(".zip-file");
    zone.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("click", (event) => event.stopPropagation());
    fileInput.addEventListener("change", () => {
      const file = fileInput.files && fileInput.files[0];
      if (file) uploadZip(zone.dataset.slot, file);
    });
    zone.addEventListener("dragover", (event) => {
      event.preventDefault();
      zone.classList.add("over");
    });
    zone.addEventListener("dragleave", () => zone.classList.remove("over"));
    zone.addEventListener("drop", (event) => {
      event.preventDefault();
      event.stopPropagation();
      zone.classList.remove("over");
      const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
      uploadZip(zone.dataset.slot, file);
    });
  });
}

async function uploadZip(slot, file) {
  if (!file || !file.name.toLowerCase().endsWith(".zip")) {
    logActivity("Drop a .zip file.", "save_artifact", "bad");
    return;
  }
  logActivity("Unpacking " + file.name + ".", "save_artifact");
  const body = new FormData();
  body.append("slot", slot);
  body.append("file", file);
  try {
    const response = await fetch("/api/artifacts/zip", { method: "POST", body });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = payload.detail || "Could not unpack that zip.";
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    state.workspace.artifacts = payload.artifacts;
    const input = document.querySelector(`#artifact-form [data-slot="${slot}"]`);
    if (input) input.value = payload.path || "";
    logActivity("Unpacked " + file.name + " into " + payload.path + ".", "save_artifact");
  } catch (error) {
    logActivity(error.message, "save_artifact", "bad");
  }
}

function renderCategories() {
  const categories = state.workspace.categories || [];
  $("category-editor").innerHTML = categories.map((category, index) => `
    <fieldset data-index="${index}" data-change="${escapeHtml(category.change || "")}">
      <legend>Category</legend>
      <label>Name <input class="cat-name" value="${escapeHtml(category.name)}" /></label>
      ${category.change ? `<p class="hint">${escapeHtml(category.change)}</p>` : ""}
      <label>Queries, one per line
        <textarea class="cat-queries" rows="4">${escapeHtml((category.queries || []).join("\n"))}</textarea>
      </label>
      <button type="button" class="ghost remove-cat">Remove</button>
    </fieldset>`).join("");
  $("category-editor").querySelectorAll(".remove-cat").forEach((button) => {
    button.addEventListener("click", () => {
      button.closest("fieldset").remove();
    });
  });
}

function strategyOptions(select) {
  const previous = select.value;
  select.innerHTML = (state.workspace.strategies || []).map((strategy) =>
    `<option value="${escapeHtml(strategy.id)}">${escapeHtml(strategyLabel(strategy))}</option>`).join("");
  if (previous && [...select.options].some((option) => option.value === previous)) select.value = previous;
}

function renderStrategySelects() {
  for (const id of ["compare-left", "compare-right", "arch-strategy"]) strategyOptions($(id));
  const left = $("compare-left"), right = $("compare-right");
  if (!left.value && left.options[0]) left.value = left.options[0].value;
  // Comparing a strategy with itself shows nothing. Default the right side to the newest other strategy.
  if (right.value === left.value) {
    const others = [...right.options].filter((option) => option.value !== left.value);
    if (others.length) right.value = others[others.length - 1].value;
  }
  renderCompareQueries();
}

function renderCompareQueries() {
  const pick = $("compare-pick");
  if (!pick) return;
  const categories = (state.workspace.categories || []).filter((category) => (category.queries || []).length);
  pick.innerHTML = `<option value="">Judged queries…</option>` + categories.map((category) => `
    <optgroup label="${escapeHtml(category.name)}">
      ${category.queries.map((query) => `<option value="${escapeHtml(query)}">${escapeHtml(query)}</option>`).join("")}
    </optgroup>`).join("");
}

function newCompareQuery(query) {
  // A new query starts with no facet filters, so old filters never hide the new results.
  if (query !== state.lastCompareQuery) {
    state.facetFilters = {};
    state.brands = [];
  }
  state.lastCompareQuery = query;
}

async function loadDatasets() {
  try {
    const info = await (await fetch("/api/datasets")).json();
    state.dataset = info.active;
    $("dataset-cards").innerHTML = (info.datasets || []).map((d) => `
      <button type="button" class="dataset-card${d.name === info.active ? " on" : ""}" data-name="${escapeHtml(d.name)}" aria-pressed="${d.name === info.active}">
        <span class="dataset-title">${escapeHtml(d.label)}${d.name === info.active ? ' <span class="dataset-active">In use</span>' : ""}</span>
        <span class="dataset-desc">${escapeHtml(d.description)}</span>
        <span class="dataset-meta">${d.documents} documents · ${d.queries} judged queries · ${escapeHtml(d.source)}</span>
      </button>`).join("");
    $("dataset-cards").querySelectorAll(".dataset-card").forEach((card) => card.addEventListener("click", () => switchDataset(card.dataset.name, card.querySelector(".dataset-title").firstChild.textContent)));
  } catch {}
}

async function switchDataset(name, label) {
  if (name === state.dataset) return;
  try {
    await post("/api/dataset", { name });
    logActivity(`Switched to the ${label.trim()} sample.`, "dataset");
    await loadWorkspace();
  } catch (error) {
    logActivity(error.message, "dataset", "bad");
  }
}

$("clear-use-case").addEventListener("click", async () => {
  if (!window.confirm("Clear every use case field so you can start from scratch? The documents, strategies, and grades stay.")) return;
  try {
    state.workspace.use_case = await post("/api/use-case/clear", {});
    fillUseCase(state.workspace.use_case);
    logActivity("Cleared the use case. Describe your own search and save it.", "save_use_case");
  } catch (error) {
    logActivity(error.message, "save_use_case", "bad");
  }
});

async function loadAutoAccept() {
  try {
    const info = await (await fetch("/api/settings/auto-accept")).json();
    $("auto-accept-suggestions").checked = !!info.on;
  } catch {}
}

$("auto-accept-suggestions").addEventListener("change", async (event) => {
  try {
    const info = await post("/api/settings/auto-accept", { on: event.target.checked });
    logActivity(info.on ? "Auto-accept is on: Melody will act on her suggestions, run experiments when unsure, and explain her choices." : "Auto-accept is off: Melody will ask before choices that are yours to make, with Accept, Run an experiment, or Reject.", "settings");
  } catch (error) {
    logActivity(error.message, "settings", "bad");
  }
});

async function loadWorkspace() {
  loadAutoAccept();
  loadDatasets();
  const response = await fetch("/api/workspace");
  state.workspace = await response.json();
  fillUseCase(state.workspace.use_case || {});
  renderHome();
  renderArtifacts();
  loadImports();
  renderCategories();
  renderStrategySelects();
  restoreTranscript();
}

async function loadConfig() {
  const response = await fetch("/api/config");
  if (!response.ok) return;
  const config = await response.json();
  if (!$("cluster_url").value && config.cluster_url) $("cluster_url").value = config.cluster_url;
  if (!$("cluster_index").value && config.index) $("cluster_index").value = config.index;
  if (config.cluster_key_saved) $("cluster_key").placeholder = "Saved sandbox key";
}

$("use-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.target).entries());
  try {
    logActivity("Saving the use case.", "save_use_case");
    state.workspace.use_case = await post("/api/use-case", data);
    logActivity("Saved the use case. It stays in the model's context.", "save_use_case");
  } catch (error) {
    logActivity(error.message, "save_use_case", "bad");
  }
});

$("test-cluster").addEventListener("click", async () => {
  logActivity("Checking the cluster.", "cluster_stats");
  try {
    const result = await post("/api/cluster/test", {
      url: $("cluster_url").value,
      api_key: $("cluster_key").value,
      index: $("cluster_index").value,
    });
    const indexNote = result.index
      ? ` Index ${result.index.name} ${result.index.exists ? "exists" : "was not found"}.`
      : "";
    logActivity(`Connected${result.version ? " to " + result.version : ""}.${indexNote}`, "cluster_stats");
  } catch (error) {
    logActivity(error.message, "cluster_stats", "bad");
  }
});

$("artifact-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    logActivity("Saving the artifact checkouts.", "save_artifact");
    for (const input of event.target.querySelectorAll("input[data-slot]")) {
      state.workspace.artifacts = await post("/api/artifacts", { slot: input.dataset.slot, value: input.value });
    }
    logActivity("Saved the artifact checkouts.", "save_artifact");
    await loadWorkspace();
    loadImports();
  } catch (error) {
    logActivity(error.message, "save_artifact", "bad");
  }
});

$("add-category").addEventListener("click", () => {
  state.workspace.categories.push({ name: "New category", queries: [] });
  renderCategories();
});

$("infer-categories").addEventListener("click", async () => {
  const button = $("infer-categories");
  button.disabled = true;
  button.classList.add("busy");
  const began = Date.now();
  $("infer-status").textContent = "Starting…";
  logActivity("Inferring query categories from the documents.", "infer_categories");
  try {
    const { task_id: taskId } = await post("/api/categories/infer", {});
    for (let attempt = 0; attempt < 900; attempt += 1) {
      const task = await (await fetch("/api/tasks/" + taskId)).json();
      const step = task.total ? ` (${task.done} of ${task.total})` : "";
      $("infer-status").textContent = (task.message || "Working.") + (task.status === "running" ? `${step} · ${clock(Date.now() - began)}` : "");
      if (task.status && task.status !== "running") {
        if (task.status === "error") throw new Error(task.error || task.message);
        await loadWorkspace();
        $("infer-status").textContent = task.message;
        logActivity(task.message, "infer_categories");
        break;
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  } catch (error) {
    $("infer-status").textContent = error.message;
    logActivity(error.message, "infer_categories", "bad");
  } finally {
    button.disabled = false;
    button.classList.remove("busy");
  }
});

$("save-categories").addEventListener("click", async () => {
  const categories = [...$("category-editor").querySelectorAll("fieldset")].map((field) => ({
    name: field.querySelector(".cat-name").value,
    queries: field.querySelector(".cat-queries").value.split("\n"),
    change: field.dataset.change || "",
  }));
  try {
    logActivity("Saving the query categories.", "save_categories");
    const saved = await post("/api/categories", { categories });
    state.workspace.categories = saved.categories;
    renderCategories();
    logActivity("Saved the query categories.", "save_categories");
  } catch (error) {
    logActivity(error.message, "save_categories", "bad");
  }
});

function percent(ndcg) {
  const value = Number(ndcg);
  if (!Number.isFinite(value)) return "—";
  return (Math.round(value * 1000) / 10).toFixed(1) + "%";
}

function ndcgColor(ndcg) {
  const t = Math.max(0, Math.min(1, Number(ndcg) || 0));
  const hue = t <= 0.6 ? (120 * t) / 0.6 : 120 + (18 * (t - 0.6)) / 0.4;
  const sat = t <= 0.6 ? 78 - 26 * (t / 0.6) : 52 + 30 * ((t - 0.6) / 0.4);
  const light = t <= 0.6 ? 91 : 88 - 10 * ((t - 0.6) / 0.4);
  return `hsl(${hue.toFixed(0)} ${sat.toFixed(0)}% ${light.toFixed(0)}%)`;
}

function pointsCell(points, available) {
  return `${Number(points || 0).toFixed(2)} / ${Number(available || 0).toFixed(2)}`;
}

// A note the user can fold away. Its open or closed state is remembered by key.
function foldNote(kind, key, summaryHtml, bodyHtml) {
  const open = key && localStorage.getItem("melody-note-" + key) === "open";
  return `<details class="note${kind ? " " + kind : ""}"${key ? ` data-note="${key}"` : ""}${open ? " open" : ""}><summary>${summaryHtml}</summary><div class="note-body">${bodyHtml}</div></details>`;
}

function wireFoldNotes(root) {
  root.querySelectorAll("details.note[data-note]").forEach((node) => node.addEventListener("toggle", () => {
    localStorage.setItem("melody-note-" + node.dataset.note, node.open ? "open" : "closed");
  }));
}

let performanceSeq = 0;

async function loadPerformance() {
  const seq = ++performanceSeq;
  const started = Date.now();
  $("perf").innerHTML = `<div class="loading-panel" role="status" aria-live="polite">
      <div class="loading-head"><span class="spinner" aria-hidden="true"></span><strong>Loading performance</strong><span class="loading-timer">0.0s</span></div>
      <div class="skeleton"></div><div class="skeleton short"></div><div class="skeleton"></div>
    </div>`;
  const timer = setInterval(() => {
    const node = document.querySelector("#perf .loading-timer");
    if (node) node.textContent = ((Date.now() - started) / 1000).toFixed(1) + "s";
  }, 100);
  let report;
  try {
    report = await (await fetch("/api/performance")).json();
  } catch (error) {
    if (seq === performanceSeq) $("perf").innerHTML = `<p class="hint">Could not load performance: ${escapeHtml(error.message)}</p>`;
    return;
  } finally {
    clearInterval(timer);
  }
  if (seq !== performanceSeq) return;
  // Runs are newest first, so read them oldest first and let the newest win.
  const latestByStrategy = Object.fromEntries([...(state.workspace.runs || [])].reverse().map((run) => [run.strategy_id, run]));
  const spend = report.spend || { usd: 0, day: "" };
  const spendLine = `Spend today (UTC ${spend.day || "—"}): $${Number(spend.usd || 0).toFixed(2)} of the daily limit. Model calls stop at the limit until midnight UTC.`;
  const noRelevant = report.no_relevant || [];
  const notes = [
    noRelevant.length ? foldNote("warn", "perf-norel", `<strong>${noRelevant.length} queries have no relevant document</strong> · they score 0 for every strategy`,
      `<p>No judged document is graded 2 or 3 for: ${escapeHtml(noRelevant.slice(0, 8).map((item) => `“${item.query}” (${item.category})`).join(", "))}${noRelevant.length > 8 ? escapeHtml(` and ${noRelevant.length - 8} more`) : ""}.</p><p>Check the documents for matches before reading these as search failures.</p>`) : "",
    foldNote("", "perf-howto", "<strong>How to read this</strong>",
      "<p><strong>nDCG@10</strong> (normalized discounted cumulative gain at 10) scores each strategy's top 10 results for every judged query from 0 to 100%: relevant documents near the top count most, and 100% means the best possible order. The table shows the average per category. An nDCG@10 of 60% passes, and the row turns green there.</p>"
      + "<p>Grades: 1 is not relevant, 2 is relevant (passing), 3 is one of the best. The grade counts are judged documents in the top 10. Unjudged results count as not relevant, and judged documents below rank 10 are not counted.</p>"
      + "<p><strong>Points</strong> show where nDCG@10 comes from. Each result in the top 10 earns points by grade (3 earns 3, 2 earns 1, 1 earns 0), divided by how far down it is (full value at rank 1, about a third at rank 10). <em>Points received</em> adds that up over a category's queries; <em>points available</em> is what the best possible order of the graded documents would earn. Received over available is the category's pooled score; queries with many relevant documents weigh more there than in the average nDCG.</p>"
      + "<p><strong>Measure</strong> scores every judged query again with the strategy's current settings and grades, saves a dated run (shown as Last measure), and times the search. With a cluster connected it also records disk, CPU, and memory. The scores on this page are always current; measure when you want a dated record.</p>"
      + "<p><strong>Download CSV</strong> saves one row per judged query for that strategy: its category, nDCG@10, the rank of the first relevant result, grade counts, unjudged count, and the top results with their grades. Open it in a spreadsheet to share or sort the misses.</p>"),
    foldNote("", "perf-spend", `<strong>Spend today</strong> $${Number(spend.usd || 0).toFixed(2)}`,
      `<p>${escapeHtml(spendLine)}</p>`),
  ].join("");
  const waiting = (report.questions || []).length;
  const ranking = `<table class="rank-table"><thead><tr><th>Strategy</th><th>nDCG@10</th><th></th></tr></thead><tbody>${(report.strategies || []).map((strategy) => `
    <tr><td><a href="#perf-${escapeHtml(strategy.id)}" class="rank-link" data-open="${escapeHtml(strategy.id)}">${escapeHtml(strategyLabel(strategy))}</a></td><td style="background:${ndcgColor(strategy.ndcg)}">${percent(strategy.ndcg)}</td><td class="hint">${strategy.overall_best ? "Overall best" : ""}${strategy.stale ? " · stale" : ""}</td></tr>`).join("")}</tbody></table>`;
  $("perf").innerHTML = notes
    + `<p class="judge-link">${waiting ? `${waiting} judge questions are waiting.` : "The rubric and the LLM judge are on the Judging page."} <button type="button" class="ghost" data-jump="judging">Open Judging</button></p>`
    + ranking
    + (report.strategies || []).map((strategy) => {
      const lastRun = latestByStrategy[strategy.id];
      const when = lastRun ? new Date(lastRun.created).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "";
      const clusterStats = lastRun && (lastRun.store_size != null || lastRun.cpu_percent != null);
      const statsLine = !lastRun
        ? "Not measured yet."
        : clusterStats
          ? `Last measure (${when}): ${lastRun.latency_ms ?? "—"} ms, disk ${formatBytes(lastRun.store_size)}, CPU ${lastRun.cpu_percent ?? "—"}%, memory ${lastRun.memory_percent ?? "—"}%.`
          : `Last measure (${when}): ${lastRun.queries} queries scored locally in ${lastRun.latency_ms ?? "—"} ms. Disk, CPU, and memory need a connected cluster.`;
      return `
    <details class="skill strategy-card${strategy.overall_best ? " current" : ""}" id="perf-${escapeHtml(strategy.id)}"${strategy.overall_best ? " open" : ""}>
      <summary><span class="skill-name">${strategy.overall_best ? "Overall best" : "Strategy"}</span><h2>${escapeHtml(strategyLabel(strategy))}</h2><span class="summary-score">${percent(strategy.ndcg)}</span>${strategy.stale ? '<span class="stale-badge">Stale · measure again</span>' : ""}</summary>
      <div class="body">
        ${strategy.what_it_does ? `<p class="what-it-does"><strong>What it does:</strong> ${escapeHtml(strategy.what_it_does)}</p>` : ""}
        ${strategy.summary ? `<p class="hint">How it was made: ${escapeHtml(strategy.summary)}</p>` : ""}
        <p class="perf-average">${strategy.queries ?? 0} queries · ${pointsCell(strategy.points, strategy.available)} points · grade 1: ${(strategy.counts || {})["0"] ?? 0} · grade 2: ${(strategy.counts || {})["1"] ?? 0} · grade 3: ${(strategy.counts || {})["2"] ?? 0}</p>
        ${strategy.warning ? foldNote("warn", "", `<strong>Judging gap</strong> · ${escapeHtml(strategy.warning.split(". ")[0])}`, `<p>${escapeHtml(strategy.warning)}</p>`) : ""}
        <table>
          <thead><tr><th>Category</th><th>Average nDCG</th><th>Queries</th><th>Human</th><th>LLM</th><th>Unjudged</th><th>Points</th></tr></thead>
          <tbody>${(strategy.categories || []).map((row) => `<tr style="background:${ndcgColor(row.ndcg)}"><td>${escapeHtml(row.category)}</td><td>${percent(row.ndcg)}</td><td>${row.queries ?? 0}</td><td>${(row.sources || {}).human ?? 0}</td><td>${(row.sources || {}).llm ?? 0}</td><td>${(row.sources || {}).unjudged ?? 0}</td><td>${pointsCell(row.points, row.available)}</td></tr>`).join("")}</tbody>
        </table>
        <p class="hint">${escapeHtml(judgedLine(strategy.sources))}</p>
        <p class="hint">${escapeHtml(statsLine)}</p>
        <div class="card-actions">
          <button type="button" class="ghost measure" data-id="${escapeHtml(strategy.id)}" title="Score every judged query again, save a dated run, and time the search. With a cluster connected it also records latency, disk, CPU, and memory.">Measure</button>
          <a class="ghost download-csv" href="/api/performance/csv?strategy_id=${encodeURIComponent(strategy.id)}" download>Download CSV</a>
          <button type="button" class="ghost delete-strategy" data-id="${escapeHtml(strategy.id)}">Delete</button>
        </div>
      </div>
    </details>`;
    }).join("");
  wireFoldNotes($("perf"));
  $("perf").querySelectorAll("[data-open]").forEach((link) => link.addEventListener("click", () => {
    const card = $("perf-" + link.dataset.open);
    if (card) card.open = true;
  }));
  $("perf").querySelectorAll("[data-jump]").forEach((button) => button.addEventListener("click", () => show(button.dataset.jump)));
  $("perf").querySelectorAll(".delete-strategy").forEach((button) => {
    button.addEventListener("click", async () => {
      const name = strategyName(button.dataset.id);
      logActivity(`Deleting ${name} and its index.`, "delete_strategy");
      try {
        const payload = await post("/api/strategies/delete", { strategy_id: button.dataset.id });
        state.workspace = payload.workspace;
        renderStrategySelects();
        renderHome();
        loadPerformance();
        logActivity(`Deleted ${name} from the strategy library and its index.`, "delete_strategy");
      } catch (error) {
        logActivity(error.message, "delete_strategy", "bad");
      }
    });
  });
  $("perf").querySelectorAll(".measure").forEach((button) => {
    button.addEventListener("click", async () => {
      const name = strategyName(button.dataset.id);
      logActivity(`Measuring ${name}.`, "measure");
      try {
        const run = await post("/api/measure", { strategy_id: button.dataset.id });
        state.workspace.runs.unshift(run);
        renderHome();
        loadPerformance();
        const file = run.performance_file ? ` Wrote ${run.performance_file}.` : "";
        logActivity(`Measured ${name}. nDCG ${percent(run.ndcg)}.${file}`, "measure");
      } catch (error) {
        logActivity(error.message, "measure", "bad");
      }
    });
  });
}

function judgedLine(sources) {
  const src = sources || {};
  return `Judged results in the top 10: ${src.human ?? 0} human · ${src.llm ?? 0} LLM · ${src.confirmed ?? 0} confirmed by you · ${src.unjudged ?? 0} unjudged.`;
}

function resultField() {
  return (state.facetFields && state.facetFields[0]) || state.facetField || "";
}

function selectedFacets() {
  const filters = {};
  for (const input of document.querySelectorAll("#facets input:checked")) {
    const field = input.dataset.field || state.facetField || "";
    filters[field] = filters[field] || [];
    filters[field].push(input.value);
  }
  return filters;
}

function facetLine(facets) {
  const values = Object.values(facets || {}).filter(Boolean);
  return values.join(" · ");
}

async function renderCompare() {
  const query = $("compare-query").value || (state.workspace.categories[0]?.queries[0] || "");
  $("compare-query").value = query;
  newCompareQuery(query);
  const filters = state.facetFilters || {};
  const result = await post("/api/compare", {
    query,
    left_id: $("compare-left").value || "baseline",
    right_id: $("compare-right").value || "title-heavier",
    brands: filters[resultField()] || state.brands,
    facet_filters: filters,
  });
  const groups = result.facet_groups || [];
  state.facetField = groups[0] ? groups[0].field : "";
  state.facetFields = groups.map((group) => group.field);
  $("compare-summary").textContent = "";
  $("compare-note").textContent = [result.few_matches, result.judged_query ? "" : "This query is not in the judgment list, so results have no grades."].filter(Boolean).join(" ");
  // Each group draws its own heading below, so the panel header stays empty.
  $("facet-field").textContent = groups.length ? "" : "Facets";
  $("facet-note").textContent = groups.length ? "" : "This schema has no facets.";
  document.querySelector("#compare .compare-body").classList.toggle("no-facets", !groups.length);
  $("facets").innerHTML = groups.map((group) => `
    <p class="facet-field">${escapeHtml(group.label || group.field)}</p>
    <p class="hint">Connects to the ${escapeHtml(group.field)} field.</p>
    ${(group.facets || []).map((facet) => `
      <label><input type="checkbox" data-field="${escapeHtml(group.field)}" value="${escapeHtml(facet.value)}" ${(filters[group.field] || []).includes(facet.value) ? "checked" : ""} /> ${escapeHtml(facet.value)} <span class="hint">(${facet.count})</span></label>`).join("") || `<p class="hint">No ${escapeHtml((group.label || group.field).toLowerCase())} values among these results.</p>`}
    ${group.documents && group.filled < group.documents / 2 ? `<p class="hint facet-coverage">${escapeHtml(group.label || group.field)} is filled on only ${group.filled} of ${group.documents} documents, so this filter hides most results.</p>` : ""}
  `).join("");
  $("facets").querySelectorAll("input").forEach((input) => {
    input.addEventListener("change", () => {
      state.facetFilters = selectedFacets();
      state.brands = state.facetFilters[state.facetField] || [];
      renderCompare();
    });
  });
  const matches = result.matches || {};
  $("facet-clear").classList.toggle("hidden", !Object.values(filters).some((values) => (values || []).length));
  const column = (side, count, showMoves) => `
    <div>
      <h2>${escapeHtml(side.name)}</h2>
      <p class="hint">${count === undefined ? "" : `${count} matching document${count === 1 ? "" : "s"}${count > (side.hits || []).length ? `, top ${(side.hits || []).length} shown` : ""}`}</p>
      ${side.client_note ? `<p class="client-note">${escapeHtml(side.client_note)}</p>` : ""}
      ${(side.hits || []).map((hit) => `
        <article class="hit">
          <div class="rank">${hit.rank}</div>
          <div>
            <h3>${escapeHtml(hit.title)}</h3>
            ${result.judged_query ? gradeBadge(hit.grade) : ""}
            ${facetLine(hit.facets) ? `<div class="brand-name">${escapeHtml(facetLine(hit.facets))}</div>` : ""}
            ${showMoves && hit.change.label && !["same", "dropped"].includes(hit.change.kind) ? `<span class="move move-${escapeHtml(hit.change.kind)}">${escapeHtml(hit.change.label)}</span>` : ""}
            ${hitDetails(hit)}
          </div>
        </article>`).join("") || "<p>No matches.</p>"}
    </div>`;
  // Rank moves read left to right, so only the right column shows them.
  $("compare-lists").innerHTML = column(result.left, matches.left, false) + column(result.right, matches.right, true);
}

// Why a result matched, then every field, folded so the list stays short.
function hitDetails(hit) {
  const why = (hit.why || []).map((part) => part.field === "boost" || part.field === "meaning"
    ? (part.field === "meaning" ? part.words.join(", ") : `+${part.points} ${part.words.join(", ")}`)
    : `${part.field}: ${part.words.slice(0, 6).join(", ")} (${part.points})`).join(" · ");
  const fields = Object.entries(hit.fields || {}).map(([name, value]) => `<dt>${escapeHtml(name)}</dt><dd>${escapeHtml(value)}</dd>`).join("");
  if (!why && !fields) return "";
  return `<details class="hit-more"><summary>${why ? "Matched " + escapeHtml(why) : "All fields"}</summary><dl>${fields}</dl></details>`;
}

function gradeBadge(grade) {
  if (grade === undefined || grade === null) return '<span class="grade-badge none">not judged</span>';
  const words = { 1: "1 · not relevant", 2: "2 · relevant", 3: "3 · best" };
  return `<span class="grade-badge g${grade}">${words[grade] || grade}</span>`;
}

$("compare-pick").addEventListener("change", () => {
  const query = $("compare-pick").value;
  if (!query) return;
  $("compare-query").value = query;
  $("compare-pick").value = "";
  renderCompare();
});

$("compare-swap").addEventListener("click", () => {
  const left = $("compare-left").value;
  $("compare-left").value = $("compare-right").value;
  $("compare-right").value = left;
  renderCompare();
});

for (const id of ["compare-left", "compare-right"]) $(id).addEventListener("change", () => renderCompare());

$("facet-clear").addEventListener("click", () => {
  state.facetFilters = {};
  state.brands = [];
  renderCompare();
});

$("compare-form").addEventListener("submit", (event) => {
  event.preventDefault();
  renderCompare();
});

function flowchart(result) {
  const steps = result.steps || {};
  const weighted = Object.entries(result.weights || {}).filter(([, weight]) => weight);
  const analysis = result.analysis || {};
  const stemmed = Object.keys(analysis).filter((f) => analysis[f].includes("stem"));
  const fuzzy = Object.keys(analysis).filter((f) => analysis[f].includes("fuzzy"));
  const vector = Number(result.vector_weight || 0);
  const quoted = (text) => `“${text}”`;
  let client = "None. The search text goes on unchanged.";
  if (steps.has_client_code) {
    client = steps.client_error
      ? `Failed (${steps.client_error}), so the text goes on as typed.`
      : (steps.after_client_code !== steps.typed ? `Changes it to ${quoted(steps.after_client_code)}.` : "Runs, but leaves this search unchanged.")
        + (steps.routed_to ? ` Routes it to ${steps.routed_to}'s settings.` : "")
        + (steps.client_note ? ` ${steps.client_note}` : "");
  }
  const boxes = [
    ["Search", quoted(steps.typed || result.typed_query || "")],
    ["Client code", client],
  ];
  if (steps.llm_rewrite) {
    boxes.push(["LLM rewrite", steps.rewrite_added ? `Adds ${quoted(steps.rewrite_added)}.` : (steps.rewrite_cached ? "Added no words for this search." : "Not rewritten yet; the search API calls the LLM the first time it sees this search.")]);
  }
  boxes.push(["Query body", `Words: multi_match over ${weighted.map(([f, w]) => `${f}^${w}`).join(", ") || "none"}${fuzzy.length ? `, typo-forgiving on ${fuzzy.join(", ")}` : ""}.`
    + (vector ? ` Plus kNN on the embedding, blended ${Math.round((1 - vector) * 100)}% words / ${Math.round(vector * 100)}% meaning.` : "")]);
  const enriched = (result.enrich || []).map((r) => r.field);
  boxes.push(["Index", `${result.index}: ${(result.text_fields || []).concat(enriched.filter((f) => !(result.text_fields || []).includes(f))).join(", ")}${vector ? ", embedding" : ""}.${enriched.length ? ` ${enriched.join(", ")} added at ingest.` : ""}${result.cluster ? "" : " No cluster connected: Melody scores locally with the same steps."}`]);
  boxes.push(["Ranking", `BM25 per field × weight${stemmed.length ? `; plurals matched in ${stemmed.join(", ")}` : ""}${vector ? "; minmax blend with vector similarity" : ""}. Local measure only: +1.5 when the whole search is in the title${(result.exact_fields || []).length ? `, +2.5 exact ${result.exact_fields.join(", ")}` : ""}.`]);
  boxes.push(["Results", "Top 10 documents, scored with nDCG@10 against the grades."]);
  const perRow = 4, boxW = 190, boxH = 128, gapX = 30, gapY = 44, left = 10, top = 14;
  const pos = boxes.map((_, i) => {
    const row = Math.floor(i / perRow), col = i % perRow;
    const x = left + (row % 2 === 0 ? col : perRow - 1 - col) * (boxW + gapX);
    return [x, top + row * (boxH + gapY)];
  });
  const arrows = [];
  for (let i = 0; i < boxes.length - 1; i++) {
    const [x1, y1] = pos[i], [x2, y2] = pos[i + 1];
    if (y1 === y2) {
      const fromX = x2 > x1 ? x1 + boxW : x1;
      const toX = x2 > x1 ? x2 : x2 + boxW;
      arrows.push(`<line x1="${fromX}" y1="${y1 + boxH / 2}" x2="${toX}" y2="${y2 + boxH / 2}" class="flow-arrow" marker-end="url(#flow-head)" />`);
    } else {
      arrows.push(`<line x1="${x1 + boxW / 2}" y1="${y1 + boxH}" x2="${x2 + boxW / 2}" y2="${y2}" class="flow-arrow" marker-end="url(#flow-head)" />`);
    }
  }
  const nodes = boxes.map(([name, detail], i) => {
    const [x, y] = pos[i];
    const active = (name === "Client code" && steps.has_client_code) || name === "LLM rewrite" || (name === "Query body" && vector);
    return `<foreignObject x="${x}" y="${y}" width="${boxW}" height="${boxH}">
      <div xmlns="http://www.w3.org/1999/xhtml" class="flow-node${active ? " has-client" : ""}">
        <strong>${escapeHtml(name)}</strong><span>${escapeHtml(detail)}</span>
      </div></foreignObject>`;
  }).join("");
  const rows = Math.ceil(boxes.length / perRow);
  const height = top * 2 + rows * boxH + (rows - 1) * gapY;
  return `<svg class="flow-svg" viewBox="0 0 ${left * 2 + perRow * boxW + (perRow - 1) * gapX} ${height}" role="img" aria-label="Search flow">
    <defs><marker id="flow-head" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" class="flow-head" /></marker></defs>
    ${arrows.join("")}
    ${nodes}
  </svg>${result.what_it_does ? `<p class="hint"><strong>What this strategy does:</strong> ${escapeHtml(result.what_it_does)}</p>` : ""}`;
}

function renderSchemaCard(result) {
  const weights = result.weights || {};
  const fields = (result.text_fields || []).map((field) => `${field} (weight ${weights[field] || 0})`);
  const facets = result.facets || [];
  $("schema-card").innerHTML = `
    <p><strong>ID field:</strong> ${escapeHtml(result.id_field || "")} · <strong>Title field:</strong> ${escapeHtml(result.title_field || "")}</p>
    <p><strong>Searchable fields:</strong> ${escapeHtml(fields.join(", ") || "none")}</p>
    <p><strong>Facets:</strong> ${escapeHtml(facets.join(", ") || "none")}</p>
    <p><strong>Analysis in this strategy:</strong> ${escapeHtml(Object.entries(result.analysis || {}).map(([f, o]) => `${f}: ${o.map((x) => x === "stem" ? "plurals matched" : x === "fuzzy" ? "typos forgiven" : x).join(" and ")}`).join("; ") || "none")}</p>
    <p class="hint">The schema is stored in the index mapping under _meta when a cluster is connected. To change it, ask Melody in chat. It proposes the change and applies it only after you agree. Strategies that use a changed field are marked stale until measured again.</p>`;
}

let archRender = 0;

async function renderArchitecture() {
  const mine = ++archRender;
  const query = $("arch-query").value || $("compare-query").value || "";
  const params = new URLSearchParams({ query, strategy_id: $("arch-strategy").value || "" });
  const result = await (await fetch("/api/architecture?" + params)).json();
  if (mine !== archRender) return;  // a newer render started; never let an older answer overwrite it
  $("arch-query").value = result.typed_query || query;
  $("flow").innerHTML = flowchart(result);
  renderSchemaCard(result);
  const steps = result.steps || {};
  $("rendered-query-note").textContent = `The body the search API sends for “${steps.final_text || result.typed_query}”` + (steps.final_text !== steps.typed ? " (after the steps above)." : ".") + (result.vector_weight ? " The search API puts the embedded search in place of {{query_vector}}." : "");
  $("rendered-query").textContent = JSON.stringify(result.query, null, 2);
  $("index-note").textContent = {
    cluster: `Read from ${result.index} on the connected cluster.`,
    not_built: `${result.index} is not built on the connected cluster yet, so this is what Melody would create for this strategy.`,
    no_cluster: "No cluster is connected, so this is what Melody would create for this strategy.",
  }[result.index_source] || "";
  $("index-settings").textContent = JSON.stringify(result.settings, null, 2);
  $("mapping").textContent = JSON.stringify(result.mapping, null, 2);
  const files = result.client_files || [];
  $("client-files").textContent = (result.client_code ? `${steps.client_note ? "# " + steps.client_note + "\n" : ""}${result.client_code}` : "This strategy has no client code: the search text goes on as typed.")
    + (files.length ? `\n\n# In the strategy library: ${files.join(", ")}` : "\n\n# Connect the strategy library under Artifacts to keep it in search/api.py.");
}

$("arch-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const query = $("arch-query").value || $("compare-query").value || "the first judged query";
  logActivity(`Rendering the query “${query}” for ${strategyName($("arch-strategy").value)}.`, "render_query");
  renderArchitecture();
});

function transcriptNode() {
  return $("transcript");
}

let chatSaveTimer = null;

function chatEntryFromNode(node) {
  if (node.classList.contains("greeting")) return { kind: "greeting", who: "Melody" };
  if (node.classList.contains("log")) {
    return {
      kind: "log",
      tool: node.querySelector(".who")?.textContent || "",
      text: node.lastChild?.textContent || "",
      bad: node.classList.contains("bad"),
      done: node.dataset.done === "1",
    };
  }
  return {
    kind: "bubble",
    who: node.querySelector(".who")?.textContent || "",
    text: node.querySelector(".msg-text")?.dataset.raw || node.querySelector(".msg-text")?.textContent || node.lastChild?.textContent || "",
    options: JSON.parse(node.dataset.options || "[]"),
    used: node.dataset.used === "1",
  };
}

function exportTranscript() {
  return [...transcriptNode().children].filter((node) => !node.classList.contains("working")).map(chatEntryFromNode);
}

// Chat tabs. Each tab keeps its own transcript and the agent session it resumes.
const CHAT_TAB_KEY = "melody-chat-tab";
const chatTabs = { list: [], active: "" };

function activeTab() {
  return chatTabs.list.find((tab) => tab.id === chatTabs.active);
}

function tabTitle(tab) {
  if (tab.title) return tab.title;
  const first = (tab.entries || []).find((entry) => entry.kind === "bubble" && entry.who === "You");
  return first ? first.text.slice(0, 28) + (first.text.length > 28 ? "…" : "") : "New chat";
}

function renderChatTabs() {
  const row = $("chat-tabs");
  if (!row) return;
  row.replaceChildren();
  for (const tab of chatTabs.list) {
    const item = document.createElement("div");
    item.className = "chat-tab-item" + (tab.id === chatTabs.active ? " on" : "");
    const open = document.createElement("button");
    open.type = "button";
    open.className = "chat-tab-open";
    open.textContent = tabTitle(tab);
    open.title = tabTitle(tab);
    open.disabled = Boolean(chatTask) && tab.id !== chatTabs.active;
    open.addEventListener("click", () => switchChat(tab.id));
    const close = document.createElement("button");
    close.type = "button";
    close.className = "chat-tab-close";
    close.textContent = "×";
    close.setAttribute("aria-label", "Close " + tabTitle(tab));
    close.disabled = Boolean(chatTask);
    close.addEventListener("click", () => closeChat(tab.id));
    item.append(open, close);
    row.append(item);
  }
  const add = document.createElement("button");
  add.type = "button";
  add.className = "chat-tab-add";
  add.textContent = "+";
  add.title = "New chat";
  add.setAttribute("aria-label", "New chat");
  add.disabled = Boolean(chatTask);
  add.addEventListener("click", () => newChat());
  row.append(add);
}

function queueChatSave() {
  clearTimeout(chatSaveTimer);
  chatSaveTimer = setTimeout(async () => {
    const tab = activeTab();
    if (!tab) return;
    tab.entries = exportTranscript();
    renderChatTabs();
    try {
      await post("/api/chat/history", { chat_id: tab.id, entries: tab.entries, title: tab.title || "", session_id: tab.session_id || "" });
    } catch {}
  }, 150);
}

function appendTranscript(node) {
  const transcript = transcriptNode();
  transcript.appendChild(node);
  transcript.scrollTop = transcript.scrollHeight;
  queueChatSave();
}

function greetingNode() {
  const node = document.createElement("div");
  node.className = "bubble melody greeting";
  const label = document.createElement("span");
  label.className = "who";
  label.textContent = "Melody";
  const lead = document.createElement("p");
  lead.textContent = "Hi, I'm Melody. I help you find out why search results miss and test changes that fix them. I answer from measured scores, show each step here, and ask before anything that rebuilds an index or touches GitHub.";
  const hint = document.createElement("p");
  hint.className = "greeting-examples";
  hint.textContent = "Try: “Which category is weakest, and why?” · “Give me the pros and cons of stemming.” · “Make a copy with stemming and test it.”";
  node.append(label, lead, hint);
  return node;
}

// A small, safe subset of Markdown for Melody's replies: paragraphs, bullets, bold, inline code, and code blocks.
function renderMarkdown(text) {
  const inline = (line) => escapeHtml(line)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  const out = [];
  const blocks = String(text || "").split(/```/);
  blocks.forEach((block, index) => {
    if (index % 2 === 1) {
      out.push(`<pre class="msg-code"><code>${escapeHtml(block.replace(/^[a-z]*\n/, "").replace(/\n$/, ""))}</code></pre>`);
      return;
    }
    for (const para of block.split(/\n{2,}/)) {
      const lines = para.split("\n").filter((line) => line.trim());
      if (!lines.length) continue;
      if (lines.every((line) => /^\s*([-*•]|\d+\.)\s+/.test(line))) {
        out.push("<ul>" + lines.map((line) => `<li>${inline(line.replace(/^\s*([-*•]|\d+\.)\s+/, ""))}</li>`).join("") + "</ul>");
      } else {
        out.push(`<p>${lines.map(inline).join("<br>")}</p>`);
      }
    }
  });
  return out.join("");
}

function bubbleNode(who, text, options, used) {
  const node = document.createElement("div");
  node.className = "bubble " + (who === "You" ? "you" : "melody");
  const label = document.createElement("span");
  label.className = "who";
  label.textContent = who;
  if (who !== "You" && Array.isArray(options) && options.length) {
    node.classList.add("asking");
    label.textContent = "Melody is asking you";
  }
  const body = document.createElement("div");
  body.className = "msg-text";
  if (who === "You") body.textContent = text;
  else body.innerHTML = renderMarkdown(text);
  // Saving reads the plain text back, so keep the original.
  body.dataset.raw = text;
  node.append(label, body);
  if (options && options.length) {
    node.dataset.options = JSON.stringify(options);
    const row = optionRow(options, node);
    if (used) {
      node.dataset.used = "1";
      row.classList.add("used");
      row.querySelectorAll("button").forEach((button) => { button.disabled = true; });
    }
    node.append(row);
  }
  return node;
}

// Clickable choices. Picking one sends its message as the user's next turn and locks the others.
function optionRow(options, node) {
  const row = document.createElement("div");
  const decision = options.length === 3 && options[0].label === "Accept" && options[2].label === "Reject";
  row.className = "chat-options" + (decision ? " decision" : "");
  for (const option of options) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "chat-option" + (option.recommended ? " recommended" : "");
    button.textContent = option.label;
    button.title = option.message;
    button.addEventListener("click", () => {
      if (row.classList.contains("used")) return;
      row.classList.add("used");
      button.classList.add("picked");
      row.querySelectorAll("button").forEach((item) => { item.disabled = true; });
      if (node) node.dataset.used = "1";
      queueChatSave();
      sendMessage(option.message);
    });
    row.append(button);
  }
  return row;
}

function addBubble(who, text, options) {
  appendTranscript(bubbleNode(who, text, options, false));
}

let lastLog = "";

function logActivity(message, tool, kind) {
  const text = String(message || "").trim();
  if (!text) return;
  const node = document.createElement("div");
  node.className = "bubble log" + (kind === "bad" ? " bad" : "");
  const label = document.createElement("span");
  label.className = "who";
  label.textContent = tool || "Melody";
  node.append(label, document.createTextNode(text));
  appendTranscript(node);
  lastLog = text;
  return node;
}

function progressText(task) {
  const message = String(task.message || "Working.").replace(/\.$/, "");
  if (!task.total) return task.message || message;
  return `${message}. ${task.done}/${task.total} documents (${task.percent}%).`;
}

function upsertProgress(tool, message, kind) {
  const transcript = transcriptNode();
  let node = [...transcript.querySelectorAll(".log.progress")].find((item) => item.dataset.tool === tool && !item.dataset.done);
  const finished = [...transcript.querySelectorAll(".log.progress")].filter((item) => item.dataset.tool === tool && item.dataset.done).pop();
  if (!node && finished && finished.lastChild.textContent === message) return;
  if (!node) {
    logActivity(message, tool, kind);
    node = transcript.lastElementChild;
    node.classList.add("progress");
    node.dataset.tool = tool;
  } else {
    node.className = "bubble log progress" + (kind === "bad" ? " bad" : "");
    node.lastChild.textContent = message;
    transcript.scrollTop = transcript.scrollHeight;
  }
  if (kind === "bad" || /\(100%\)/.test(message) || /already set up|Rebuilt |Created |No cluster/.test(message)) node.dataset.done = "1";
  lastLog = message;
  queueChatSave();
}

async function watchTask(taskId) {
  const turn = chatTurn;
  for (let attempt = 0; attempt < 600; attempt += 1) {
    if (turn !== chatTurn) return;
    const response = await fetch("/api/tasks/" + taskId);
    if (!response.ok) {
      logActivity("That task is not running.", "setup_strategy_index", "bad");
      return;
    }
    const task = await response.json();
    const text = progressText(task);
    upsertProgress(task.tool || "setup_strategy_index", text, task.status === "error" ? "bad" : "");
    if (task.status && task.status !== "running") return;
    await new Promise((resolve) => setTimeout(resolve, 400));
  }
}

function clearChatBox() {
  $("chat-text").value = "";
}

let chatTask = null;
let chatTurn = 0;


function newChat() {
  if (chatTask) return;
  const tab = { id: "chat-" + Date.now().toString(36), title: "", session_id: "", entries: [] };
  chatTabs.list.push(tab);
  switchChat(tab.id);
}

function switchChat(id) {
  if (chatTask && id !== chatTabs.active) return;
  chatTabs.active = id;
  localStorage.setItem(CHAT_TAB_KEY, id);
  shownQuestions.clear();
  clearChatBox();
  lastLog = "";
  showTranscript(activeTab()?.entries || []);
  renderChatTabs();
}

async function closeChat(id) {
  if (chatTask) return;
  chatTabs.list = chatTabs.list.filter((tab) => tab.id !== id);
  try { await post("/api/chats/delete", { chat_id: id }); } catch {}
  if (!chatTabs.list.length) {
    newChat();
    return;
  }
  if (chatTabs.active === id) switchChat(chatTabs.list[chatTabs.list.length - 1].id);
  else renderChatTabs();
}

function restoreTranscript() {
  const ws = state.workspace || {};
  let list = Array.isArray(ws.chats) ? ws.chats : [];
  if (!list.length && (ws.chat_history || []).length) list = [{ id: "chat-1", title: "", session_id: "", entries: ws.chat_history }];
  chatTabs.list = list.map((tab) => ({ ...tab, entries: tab.entries || [] }));
  if (!chatTabs.list.length) chatTabs.list.push({ id: "chat-" + Date.now().toString(36), title: "", session_id: "", entries: [] });
  const saved = localStorage.getItem(CHAT_TAB_KEY);
  switchChat(chatTabs.list.some((tab) => tab.id === saved) ? saved : chatTabs.list[chatTabs.list.length - 1].id);
}

function showTranscript(entries) {
  const transcript = transcriptNode();
  transcript.replaceChildren();
  if (!entries.length) {
    transcript.appendChild(greetingNode());
    return;
  }
  for (const entry of entries) {
    if (entry.kind === "greeting") {
      transcript.appendChild(greetingNode());
      continue;
    }
    if (entry.kind === "log") {
      const node = document.createElement("div");
      node.className = "bubble log" + (entry.bad ? " bad" : "");
      if (entry.done) node.dataset.done = "1";
      const label = document.createElement("span");
      label.className = "who";
      label.textContent = entry.tool || "Melody";
      node.append(label, document.createTextNode(entry.text || ""));
      transcript.appendChild(node);
      continue;
    }
    transcript.appendChild(bubbleNode(entry.who || "Melody", entry.text || "", entry.options || [], entry.used));
  }
  // Wait for layout, then open at the newest message.
  requestAnimationFrame(() => { transcript.scrollTop = transcript.scrollHeight; });
}

function chatHistoryFor(tab) {
  return (tab?.entries || [])
    .filter((entry) => entry.kind === "bubble")
    .map((entry) => ({ role: entry.who === "You" ? "user" : "assistant", text: entry.text }))
    .slice(-8);
}

function chatBusy(on) {
  $("chat-stop").disabled = !on;
  $("chat-send").disabled = on;
  renderChatTabs();
}

function stopped(error) {
  return error && error.name === "AbortError";
}

const shownQuestions = new Set();

function refreshPanels() {
  renderHome();
  renderCategories();
  renderArtifacts();
  renderStrategySelects();
  const page = document.body.dataset.page;
  if (page === "compare") renderCompare();
  if (page === "performance") loadPerformance();
  if (page === "judging") loadJudging();
  if (page === "architecture") renderArchitecture();
}

function questionCard(question) {
  const node = document.createElement("div");
  node.className = "bubble question";
  node.dataset.qid = question.id;
  if (question.category) node.dataset.category = question.category;
  const label = document.createElement("span");
  label.className = "who";
  label.textContent = question.kind === "rubric" ? "Judge · rubric" : question.kind === "clarify" ? "Judge · rubric clarification" : "Judge · needs your call";
  const text = document.createElement("div");
  text.textContent = question.text;
  node.append(label, text);
  if (question.query) {
    const meta = document.createElement("div");
    meta.className = "hint";
    const proposed = question.proposed ? ` The judge proposes ${question.proposed}.` : "";
    const why = question.reason ? ` ${question.reason}` : "";
    meta.textContent = `Query: "${question.query}".${proposed}${why}`;
    node.append(meta);
  }
  const row = document.createElement("div");
  row.className = "question-answers";
  if (question.kind === "rubric" && question.category) {
    const useDefault = document.createElement("button");
    useDefault.type = "button";
    useDefault.className = "ghost";
    useDefault.textContent = `Use the default rubric for ${question.category}`;
    useDefault.addEventListener("click", () => useDefaultRubric(question.category, node));
    row.append(useDefault);
  }
  if (question.kind === "clarify") {
    const keep = document.createElement("button");
    keep.type = "button";
    keep.className = "ghost";
    keep.textContent = "Keep the rubric as it is";
    keep.addEventListener("click", () => answerQuestion(question.id, "keep", node));
    row.append(keep);
  }
  if (question.options && question.options.length) {
    for (const option of question.options) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "ghost";
      button.textContent = option;
      button.addEventListener("click", () => answerQuestion(question.id, option, node));
      row.append(button);
    }
  } else {
    const input = document.createElement("input");
    input.placeholder = "Your answer";
    const send = document.createElement("button");
    send.type = "button";
    send.className = "primary";
    send.textContent = "Answer";
    send.addEventListener("click", () => {
      if (input.value.trim()) answerQuestion(question.id, input.value.trim(), node);
    });
    row.append(input, send);
  }
  node.append(row);
  return node;
}

let judgingSeq = 0;

async function loadJudging() {
  const seq = ++judgingSeq;
  const page = await (await fetch("/api/judge/page")).json();
  if (seq !== judgingSeq) return;
  const questions = page.questions || [];
  const select = $("judge-strategy");
  const previous = state.judgeStrategy || select.value;
  select.innerHTML = `<option value="">All strategies</option>` + (page.strategies || []).map((row) => `<option value="${escapeHtml(row.id)}">${escapeHtml(row.label)}</option>`).join("");
  if (previous && [...select.options].some((o) => o.value === previous)) select.value = previous;
  const showCost = () => {
    const estimates = page.judge_estimate;
    if (!estimates) {
      $("judge-cost").textContent = "Estimating the cost…";
      return;
    }
    const estimate = select.value ? (estimates.by_strategy || {})[select.value] : estimates.all;
    if (!estimate) {
      $("judge-cost").textContent = "";
      return;
    }
    const money = estimate.usd < 0.01 ? "under $0.01" : "about $" + estimate.usd.toFixed(2);
    $("judge-cost").textContent = estimate.documents
      ? `${money} to grade ${estimate.documents} ungraded results${estimate.measured ? " (based on the last run's cost)" : " (estimate)"}`
      : "Nothing left to grade.";
  };
  showCost();
  select.onchange = () => { state.judgeStrategy = select.value; showCost(); };
  if (!page.judge_estimate) setTimeout(() => { if (document.body.dataset.page === "judging") loadJudging(); }, 3000);
  $("auto-accept").checked = !!page.auto_accept;
  $("judging-summary").textContent = "Ungraded in each top 10: " + (page.strategies || []).map((row) => `${row.label} ${row.sources.unjudged}`).join(" · ");
  renderRubric(page);
  const categories = [...new Set(questions.filter((q) => q.kind === "document").map((q) => q.category).filter(Boolean))];
  const pick = $("judging-category");
  const chosen = pick.value;
  pick.innerHTML = `<option value="">All categories</option>` + categories.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
  if (categories.includes(chosen)) pick.value = chosen;
  const documents = questions.filter((q) => q.kind === "document" && (!pick.value || q.category === pick.value));
  const clarify = questions.filter((q) => q.kind === "clarify");
  $("accept-all").textContent = `Keep the judge's grade on all ${documents.length}`;
  $("accept-all").classList.toggle("hidden", !documents.length);
  $("judging-category").classList.toggle("hidden", !documents.length);
  $("judging-clarify").replaceChildren(...clarify.map(questionCard));
  $("judging-docs").replaceChildren(...(documents.length ? documents.map(questionCard) : [Object.assign(document.createElement("p"), { className: "hint", textContent: page.auto_accept ? "Nothing to check. The judge keeps its own grades while automatic grading is on." : "Nothing to check." })]));
}

function renderRubric(page) {
  const box = $("general-rubric");
  if (document.activeElement !== box) box.value = page.general_rubric || "";
  box.dataset.saved = page.general_rubric || "";
  $("reset-rubric").disabled = (page.general_rubric || "") === (page.default_rubric || "");
  $("reset-rubric").dataset.text = page.default_rubric || "";
  $("rubric-state").textContent = (page.general_rubric || "") === (page.default_rubric || "") ? "Default rubric" : "Your rubric";
  const scope = state.rubricChangedCategory || "";
  const llm = scope ? (page.llm_grades_by_category || {})[scope] || 0 : page.llm_grades || 0;
  $("regrade-row").classList.toggle("hidden", !llm || !state.rubricChanged);
  $("regrade-text").textContent = scope
    ? `The judge's ${llm} grades in ${scope} used the earlier notes.`
    : `The judge's ${llm} existing grades used the earlier rubric.`;
  const notes = page.category_notes || {};
  const names = Object.keys(notes);
  $("category-notes-count").textContent = names.length ? `· ${names.length}` : "· none yet";
  $("category-notes").replaceChildren(...names.map((name) => {
    const row = document.createElement("div");
    row.className = "category-note";
    row.innerHTML = `<label>${escapeHtml(name)}<textarea rows="2"></textarea></label><div class="row-actions"><button type="button" class="ghost save-note">Save</button><button type="button" class="ghost remove-note">Remove</button></div>`;
    row.querySelector("textarea").value = notes[name];
    row.querySelector(".save-note").addEventListener("click", () => saveNote(name, row.querySelector("textarea").value));
    row.querySelector(".remove-note").addEventListener("click", () => saveNote(name, ""));
    return row;
  }));
  const free = (page.categories || []).filter((name) => !names.includes(name));
  $("note-category").innerHTML = free.map((name) => `<option>${escapeHtml(name)}</option>`).join("");
  $("add-note").disabled = !free.length;
  wireFoldNotes($("judging"));
}

async function saveNote(category, notes) {
  try {
    state.rubricChanged = true;
    // A general rubric change since the last regrade means every category needs it.
    state.rubricChangedCategory = state.generalChanged ? "" : category;
    const result = await post("/api/judge/rubric", { category, notes });
    logActivity(result.message, "judge");
    loadJudging();
  } catch (error) {
    logActivity(error.message, "judge", "bad");
  }
}

async function saveRubric(text) {
  try {
    state.rubricChanged = true;
    state.generalChanged = true;
    state.rubricChangedCategory = "";
    const result = await post("/api/judge/rubric", { text });
    logActivity(result.message, "judge");
    loadJudging();
  } catch (error) {
    logActivity(error.message, "judge", "bad");
  }
}

$("save-rubric").addEventListener("click", () => saveRubric($("general-rubric").value));
$("regrade").addEventListener("click", async () => {
  try {
    const started = await post("/api/judge/regrade", { strategy: $("judge-strategy").value || "", category: state.rubricChangedCategory || "" });
    state.rubricChanged = false;
    state.generalChanged = false;
    logActivity(started.summary, "judge");
    if (started.task_id) watchTask(started.task_id);
    loadJudging();
  } catch (error) {
    logActivity(error.message, "judge", "bad");
  }
});
$("reset-rubric").addEventListener("click", () => {
  $("general-rubric").value = $("reset-rubric").dataset.text || "";
  saveRubric("");
});
$("add-note").addEventListener("click", () => {
  const name = $("note-category").value;
  if (!name) return;
  const row = document.createElement("div");
  row.className = "category-note";
  row.innerHTML = `<label>${escapeHtml(name)}<textarea rows="2" placeholder="For example: a misspelled word still counts as the same search."></textarea></label><div class="row-actions"><button type="button" class="ghost save-note">Save</button></div>`;
  row.querySelector(".save-note").addEventListener("click", () => saveNote(name, row.querySelector("textarea").value));
  $("category-notes").append(row);
  row.querySelector("textarea").focus();
});

$("judging-category").addEventListener("change", () => loadJudging());

$("auto-accept").addEventListener("change", async () => {
  try {
    const result = await post("/api/judge/settings", { auto_accept: $("auto-accept").checked });
    logActivity(result.message, "judge");
    loadJudging();
  } catch (error) {
    logActivity(error.message, "judge", "bad");
  }
});

$("accept-all").addEventListener("click", async () => {
  try {
    const result = await post("/api/judge/accept", { category: $("judging-category").value });
    logActivity(result.message, "judge");
    loadJudging();
  } catch (error) {
    logActivity(error.message, "judge", "bad");
  }
});

$("run-judge").addEventListener("click", async () => {
  try {
    const started = await post("/api/judge/run", { strategy: $("judge-strategy").value || "" });
    logActivity(started.summary, "judge");
    if (started.task_id) watchTask(started.task_id);
  } catch (error) {
    logActivity(error.message, "judge", "bad");
  }
});

async function useDefaultRubric(category, node) {
  try {
    const result = await post("/api/judge/default-rubric", { category });
    logActivity(result.message, "judge");
    if (result.workspace) state.workspace = result.workspace;
    document.querySelectorAll(`.bubble.question[data-category="${category}"]`).forEach((card) => card.classList.add("answered"));
    refreshPanels();
  } catch (error) {
    logActivity(error.message, "judge", "bad");
  }
}

async function answerQuestion(id, answer, node) {
  try {
    const result = await post("/api/judge/answer", { id, answer });
    node.classList.add("answered");
    node.querySelector(".question-answers").replaceChildren(document.createTextNode("Answered: " + answer));
    logActivity(result.message, "judge");
    if (result.workspace) state.workspace = result.workspace;
    refreshPanels();
  } catch (error) {
    logActivity(error.message, "judge", "bad");
  }
}

function clock(ms) {
  const total = Math.floor(ms / 1000);
  return Math.floor(total / 60) + ":" + String(total % 60).padStart(2, "0");
}

function toolLabel(name) {
  return String(name || "step").replace(/_/g, " ");
}

// The live card shown while Melody works: a state line, a running timer, and each step as it starts.
function workingCard() {
  const node = document.createElement("div");
  node.className = "bubble working";
  node.innerHTML = `
    <div class="working-head">
      <span class="working-dots" aria-hidden="true"><i></i><i></i><i></i></span>
      <strong class="working-state">Melody is thinking</strong>
      <span class="working-timer">0:00</span>
    </div>
    <div class="working-bar" aria-hidden="true"></div>
    <ol class="working-steps"></ol>`;
  return node;
}

function renderWorking(card, status, shown) {
  const state = card.querySelector(".working-state");
  state.textContent = status.cancel ? "Stopping" : String(status.message || "Thinking").replace(/\.$/, "");
  const list = card.querySelector(".working-steps");
  const steps = status.steps || [];
  const now = Date.now();
  shown.started = shown.started || [];
  shown.ended = shown.ended || [];
  for (let index = shown.count; index < steps.length; index += 1) {
    // A new step starts: the previous one is finished, and this one gets its own spinner and timer.
    if (index > 0 && shown.ended[index - 1] === undefined) shown.ended[index - 1] = now;
    shown.started[index] = now;
    const item = document.createElement("li");
    item.innerHTML = `<span class="step-spin" aria-hidden="true"></span><span class="step-name"></span><span class="step-time">0:00</span>`;
    item.querySelector(".step-name").textContent = steps[index].title || toolLabel(steps[index].tool);
    list.append(item);
  }
  shown.count = steps.length;
  const last = steps.length - 1;
  const running = status.stage === "tool";
  if (!running && last >= 0 && shown.ended[last] === undefined) shown.ended[last] = now;
  list.querySelectorAll("li").forEach((item, index) => {
    const current = index === last && running;
    item.classList.toggle("current", current);
    item.classList.toggle("done", !current);
    if (!current && shown.ended[index] !== undefined) item.querySelector(".step-time").textContent = clock(shown.ended[index] - shown.started[index]);
  });
}

// Runs every quarter second while Melody works: the whole reply's timer and the running step's timer.
function tickWorking(card, started, shown) {
  card.querySelector(".working-timer").textContent = clock(Date.now() - started);
  const current = card.querySelector(".working-steps li.current .step-time");
  const index = (shown.count || 0) - 1;
  if (current && shown.started && shown.started[index]) current.textContent = clock(Date.now() - shown.started[index]);
}

// One bold line per tool Melody ran, so the user can see what it did.
function stepNode(item) {
  const node = document.createElement("div");
  node.className = "bubble log step" + (item.ok === false ? " bad" : "");
  const label = document.createElement("span");
  label.className = "who";
  label.textContent = "Step · " + (item.title || toolLabel(item.name));
  node.append(label, document.createTextNode(item.summary || ""));
  return node;
}

async function stopChat(task) {
  if (task.cancelled) return;
  task.cancelled = true;
  if (!task.id) {
    task.stopAfterStart = true;
    return;
  }
  task.card.querySelector(".working-state").textContent = "Stopping";
  try {
    await post("/api/chat/stop/" + task.id, {});
  } catch (error) {
    logActivity(error.message, "Melody", "bad");
  }
}

async function showReply(result) {
  for (const item of result.activity || []) {
    appendTranscript(stepNode(item));
    if (item.task_id) watchTask(item.task_id);
  }
  const tab = activeTab();
  if (tab && result.session_id) tab.session_id = result.session_id;
  addBubble("Melody", result.reply || "Done.", result.options || []);
  if (result.alert) logActivity("Daily spend limit reached. Model calls resume at midnight UTC.", "spend", "bad");
  for (const question of result.questions || []) {
    if (shownQuestions.has(question.id)) continue;
    shownQuestions.add(question.id);
    appendTranscript(questionCard(question));
  }
  if (result.workspace) {
    state.workspace = result.workspace;
    refreshPanels();
  }
}

async function sendMessage(text) {
  const message = (text ?? $("chat-text").value).trim();
  if (!message) {
    logActivity("Type a message first.", "", "bad");
    return;
  }
  if (chatTask) return;
  const turn = chatTurn;
  clearChatBox();
  chatBusy(true);
  const tab = activeTab();
  const history = chatHistoryFor(tab);
  const session_id = tab?.session_id || "";
  addBubble("You", message);
  const card = workingCard();
  transcriptNode().appendChild(card);
  transcriptNode().scrollTop = transcriptNode().scrollHeight;
  const started = Date.now();
  const task = { id: "", card, cancelled: false, stopAfterStart: false, timer: null };
  const shown = { count: 0 };
  task.timer = setInterval(() => tickWorking(card, started, shown), 250);
  card.querySelector(".working-timer").textContent = "0:00";
  chatTask = task;
  try {
    const start = await post("/api/chat/start", { message, history, session_id });
    task.id = start.task_id;
    if (task.stopAfterStart) stopChat(task);
    while (turn === chatTurn) {
      const response = await fetch("/api/tasks/" + task.id);
      if (!response.ok) throw new Error("The chat stopped unexpectedly.");
      const status = await response.json();
      renderWorking(card, status, shown);
      if (status.status === "error") throw new Error(status.error || status.message || "The chat failed.");
      if (status.status === "done") {
        if (turn === chatTurn) await showReply(status.result || {});
        break;
      }
      await new Promise((resolve) => setTimeout(resolve, 350));
    }
  } catch (error) {
    if (turn === chatTurn) logActivity(error.message, "Melody", "bad");
  } finally {
    clearInterval(task.timer);
    card.remove();
    if (chatTask === task) chatTask = null;
    if (turn === chatTurn) chatBusy(false);
  }
}

$("chat-send").addEventListener("click", () => sendMessage());
$("chat-text").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    sendMessage();
  }
});

$("chat-stop").addEventListener("click", () => {
  if (chatTask) stopChat(chatTask);
});


// Chat column: a straight column on the right edge. Its left edge resizes it sideways only.
// Expand widens it, Hide retracts it to a thin tab, and the page reflows around it.
const drawer = $("drawer");
const CHAT_WIDTH_KEY = "melody-chat-width";
const CHAT_HIDDEN_KEY = "melody-chat-hidden";
const DESKTOP = matchMedia("(min-width: 981px)");
const CHAT_MIN_W = 300;
const CHAT_CANVAS_MIN = 300;
let chatWidth = Number(localStorage.getItem(CHAT_WIDTH_KEY)) || 400;
let chatExpanded = false;
let chatHidden = localStorage.getItem(CHAT_HIDDEN_KEY) === "1";
let chatWidthBeforeExpand = chatWidth;

function chatMaxWidth() {
  // Leave room for the navigation sidebar and a usable page.
  const sidebar = document.querySelector(".side")?.getBoundingClientRect().width || 0;
  return Math.max(CHAT_MIN_W, innerWidth - sidebar - CHAT_CANVAS_MIN);
}

function applyChatWidth() {
  const desktop = DESKTOP.matches;
  document.body.classList.toggle("chat-hidden", desktop && chatHidden);
  if (!desktop) {
    document.body.style.removeProperty("--chat-w");
    return;
  }
  chatWidth = Math.min(Math.max(chatWidth, CHAT_MIN_W), chatMaxWidth());
  document.body.style.setProperty("--chat-w", chatWidth + "px");
}

function saveChatWidth() {
  if (!chatExpanded) localStorage.setItem(CHAT_WIDTH_KEY, String(chatWidth));
}

function setChatExpanded(on) {
  chatExpanded = on;
  drawer.classList.toggle("expanded", on);
  const button = $("chat-expand");
  button.textContent = on ? "Shrink" : "Expand";
  button.setAttribute("aria-pressed", String(on));
  if (on) {
    chatWidthBeforeExpand = chatWidth;
    chatWidth = chatMaxWidth();
  } else {
    chatWidth = chatWidthBeforeExpand;
  }
  applyChatWidth();
  saveChatWidth();
}

function setChatHidden(on) {
  chatHidden = on;
  localStorage.setItem(CHAT_HIDDEN_KEY, on ? "1" : "0");
  applyChatWidth();
  if (!on) $("chat-text").focus({ preventScroll: true });
}

$("chat-expand").addEventListener("click", () => setChatExpanded(!chatExpanded));
$("chat-hide").addEventListener("click", () => setChatHidden(true));
$("chat-show").addEventListener("click", () => setChatHidden(false));

// Only horizontal movement counts: the column never moves up or down.
$("chat-grip").addEventListener("pointerdown", (event) => {
  if (!DESKTOP.matches) return;
  if (chatExpanded) setChatExpanded(false);
  const grip = event.currentTarget;
  const startX = event.clientX;
  const startWidth = chatWidth;
  grip.setPointerCapture(event.pointerId);
  const move = (e) => {
    chatWidth = startWidth + (startX - e.clientX);
    applyChatWidth();
  };
  const up = () => {
    grip.removeEventListener("pointermove", move);
    grip.removeEventListener("pointerup", up);
    saveChatWidth();
  };
  grip.addEventListener("pointermove", move);
  grip.addEventListener("pointerup", up);
});

addEventListener("resize", applyChatWidth);
DESKTOP.addEventListener("change", applyChatWidth);
applyChatWidth();

function renderTeam() {
  $("team-name").textContent = state.session.team_name || "This computer";
  $("new-team").classList.toggle("hidden", !state.session.admin);
}

function showLogin() {
  $("login").classList.remove("hidden");
}

async function boot() {
  const session = await (await fetch("/api/session")).json();
  state.session = session;
  renderTeam();
  if (session.required && !session.user) {
    showLogin();
    return;
  }
  $("login").classList.add("hidden");
  await loadWorkspace();
  await loadConfig();
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  setStatus("login-status", "Signing in…");
  try {
    const session = await post("/api/login", {
      username: $("login-user").value,
      password: $("login-pass").value,
    });
    $("login-pass").value = "";
    state.session = session;
    setStatus("login-status", "");
    $("login").classList.add("hidden");
    renderTeam();
    await loadWorkspace();
    await loadConfig();
  } catch (error) {
    setStatus("login-status", error.message, "bad");
  }
});

$("new-team").addEventListener("submit", async (event) => {
  event.preventDefault();
  logActivity("Creating a search team.", "create_team");
  try {
    const created = await post("/api/teams", {
      team: $("team-label").value,
      username: $("team-user").value,
      password: $("team-pass").value,
    });
    $("team-pass").value = "";
    $("team-label").value = "";
    $("team-user").value = "";
    logActivity(`${created.team_name} can sign in as ${created.username}.`, "create_team");
  } catch (error) {
    logActivity(error.message, "create_team", "bad");
  }
});

boot();
