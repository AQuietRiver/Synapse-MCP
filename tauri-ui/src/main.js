// Tauri injects its API on `window.__TAURI__` because `withGlobalTauri` is
// enabled in tauri.conf.json — no bundler / bare-specifier imports required.
const { invoke } = window.__TAURI__.tauri;
const { listen } = window.__TAURI__.event;
const dialog = window.__TAURI__.dialog;

const POLL_MS = 2500;

let activePanel = "activity";
let vaultSearch = "";
let vaultTag = "";
let vaultCache = [];

// ---------------------------------------------------------------------------
// Navigation
// ---------------------------------------------------------------------------

document.querySelectorAll(".nav-item").forEach((btn) => {
  btn.addEventListener("click", () => switchPanel(btn.dataset.panel));
});

function switchPanel(name) {
  activePanel = name;
  document.querySelectorAll(".nav-item").forEach((b) =>
    b.classList.toggle("active", b.dataset.panel === name)
  );
  document.querySelectorAll(".panel").forEach((p) =>
    p.classList.toggle("active", p.id === `panel-${name}`)
  );
  refresh();
}

// ---------------------------------------------------------------------------
// Polling loop — refreshes whichever panel is visible
// ---------------------------------------------------------------------------

async function refresh() {
  try {
    if (activePanel === "activity") await refreshActivity();
    else if (activePanel === "vault") await refreshVault();
    else if (activePanel === "privacy") await refreshBlacklist();
    setConn(true);
  } catch (e) {
    setConn(false, e);
  }
}

setInterval(refresh, POLL_MS);
refresh();

function setConn(ok, err) {
  const dot = document.getElementById("conn-dot");
  const label = document.getElementById("conn-label");
  dot.classList.toggle("ok", ok);
  dot.classList.toggle("bad", !ok);
  label.textContent = ok ? "memory.db connected" : "waiting for memory.db…";
  if (err) console.error(err);
}

// ---------------------------------------------------------------------------
// Panel 1 — Activity Feed
// ---------------------------------------------------------------------------

const TOOL_META = {
  store_memory: { icon: "\u{1F4BE}", cls: "store", label: "store" },
  search_memory: { icon: "\u{1F50D}", cls: "search", label: "search" },
  wipe_project_memories: { icon: "\u{1F9F9}", cls: "wipe", label: "wipe" },
  delete_memory: { icon: "\u{1F5D1}", cls: "wipe", label: "delete" },
  nuke_all: { icon: "☠", cls: "nuke", label: "nuke" },
  blacklist_add: { icon: "\u{1F512}", cls: "bl", label: "blacklist+" },
  blacklist_remove: { icon: "\u{1F513}", cls: "bl", label: "blacklist-" },
};

async function refreshActivity() {
  const rows = await invoke("list_activity", { limit: 200 });
  const el = document.getElementById("activity-list");
  if (!rows.length) {
    el.innerHTML = '<p class="empty-state">No activity yet. When a client calls a memory tool, it shows up here.</p>';
    return;
  }
  el.innerHTML = rows.map(activityRow).join("");
}

function activityRow(r) {
  const meta = TOOL_META[r.tool] || { icon: "•", cls: "other", label: r.tool };
  return `
    <div class="activity-item">
      <span class="act-icon ${meta.cls}">${meta.icon}</span>
      <div class="act-body">
        <div class="act-line">
          <span class="act-tool ${meta.cls}">${meta.label}</span>
          <span class="act-tag">${escHtml(r.project_tag)}</span>
          <span class="act-result">${escHtml(r.result)}</span>
          <time>${escHtml(r.ts)}</time>
        </div>
        <div class="act-detail">${escHtml(r.detail)}</div>
      </div>
    </div>`;
}

// ---------------------------------------------------------------------------
// Panel 2 — Memory Vault Matrix
// ---------------------------------------------------------------------------

document.getElementById("vault-search").addEventListener("input", (e) => {
  vaultSearch = e.target.value.toLowerCase();
  renderVault();
});
document.getElementById("vault-tag").addEventListener("change", (e) => {
  vaultTag = e.target.value;
  refreshVault();
});

async function refreshVault() {
  const [rows, tags] = await Promise.all([
    invoke("list_memories_full", { projectTag: vaultTag || null, limit: 500 }),
    invoke("list_project_tags"),
  ]);
  vaultCache = rows;
  renderTagOptions(tags);
  renderVault();
}

function renderTagOptions(tags) {
  const sel = document.getElementById("vault-tag");
  const cur = sel.value;
  sel.innerHTML = '<option value="">All projects</option>';
  tags.forEach((t) => {
    const o = document.createElement("option");
    o.value = t;
    o.textContent = t;
    if (t === cur) o.selected = true;
    sel.appendChild(o);
  });
}

function renderVault() {
  const rows = vaultSearch
    ? vaultCache.filter(
        (m) =>
          m.content.toLowerCase().includes(vaultSearch) ||
          m.metadata.toLowerCase().includes(vaultSearch)
      )
    : vaultCache;

  document.getElementById("vault-count").textContent =
    rows.length ? `${rows.length} memories` : "";

  const body = document.getElementById("vault-body");
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="5" class="empty-state">No memories stored.</td></tr>';
    return;
  }
  body.innerHTML = rows.map(vaultRow).join("");
  body.querySelectorAll(".btn-del").forEach((btn) =>
    btn.addEventListener("click", () => deleteMemory(+btn.dataset.id))
  );
}

function vaultRow(m) {
  const preview = m.content.length > 160 ? m.content.slice(0, 160) + "…" : m.content;
  const meta = m.metadata ? `<div class="cell-meta">${escHtml(m.metadata)}</div>` : "";
  return `
    <tr data-id="${m.id}">
      <td class="col-content">
        <div class="cell-content">${escHtml(preview)}</div>${meta}
      </td>
      <td class="col-tag"><span class="badge">${escHtml(m.project_tag)}</span></td>
      <td class="col-date">${escHtml(m.created_at)}</td>
      <td class="col-score">${scoreBadge(m.score, m.access_count)}</td>
      <td class="col-act">
        <button class="btn-del" data-id="${m.id}" title="Delete permanently">&#x1F5D1;</button>
      </td>
    </tr>`;
}

function scoreBadge(score, access) {
  const cls = score >= 66 ? "high" : score >= 33 ? "mid" : "low";
  return `<div class="score ${cls}" title="${access} recall(s)">
            <div class="score-bar"><span style="width:${score}%"></span></div>
            <span class="score-num">${score}</span>
          </div>`;
}

async function deleteMemory(id) {
  const ok = await dialog.confirm(`Permanently delete memory #${id}?`, {
    title: "Delete memory",
    type: "warning",
  });
  if (!ok) return;
  await invoke("delete_memory", { id });
  await refreshVault();
}

// ---------------------------------------------------------------------------
// Panel 3 — Privacy Control Center
// ---------------------------------------------------------------------------

document.getElementById("nuke-btn").addEventListener("click", async () => {
  const ok = await dialog.confirm(
    "This permanently erases ALL memories and their embeddings from disk. This cannot be undone.\n\nProceed?",
    { title: "Nuke Global Memory", type: "warning" }
  );
  if (!ok) return;
  const removed = await invoke("nuke_all");
  await dialog.message(`Nuked ${removed} memories.`, { title: "Done" });
  refresh();
});

document.getElementById("bl-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = document.getElementById("bl-input");
  const term = input.value.trim();
  if (!term) return;
  await invoke("add_blacklist_term", { term });
  input.value = "";
  refreshBlacklist();
});

async function refreshBlacklist() {
  const terms = await invoke("list_blacklist");
  const el = document.getElementById("bl-list");
  if (!terms.length) {
    el.innerHTML = '<p class="empty-state">No blacklisted terms. Add one above.</p>';
    return;
  }
  el.innerHTML = terms
    .map(
      (t) => `
      <span class="bl-chip">
        <code>${escHtml(t)}</code>
        <button class="bl-del" data-term="${escAttr(t)}" title="Remove">&times;</button>
      </span>`
    )
    .join("");
  el.querySelectorAll(".bl-del").forEach((btn) =>
    btn.addEventListener("click", async () => {
      await invoke("remove_blacklist_term", { term: btn.dataset.term });
      refreshBlacklist();
    })
  );
}

// ---------------------------------------------------------------------------
// Tray hook
// ---------------------------------------------------------------------------

listen("tray:clear-recent", async () => {
  switchPanel("privacy");
  const ok = await dialog.confirm(
    "Clear ALL memories now? This is the same as Nuke Global Memory.",
    { title: "Clear Recent Memories", type: "warning" }
  );
  if (ok) {
    const removed = await invoke("nuke_all");
    await dialog.message(`Nuked ${removed} memories.`, { title: "Done" });
    refresh();
  }
});

// ---------------------------------------------------------------------------
// Utilities
// ---------------------------------------------------------------------------

function escHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}
function escAttr(str) {
  return escHtml(str).replace(/'/g, "&#39;");
}
