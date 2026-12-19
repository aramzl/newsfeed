import { el, fmt, pretty, stackedBars, lines, hbars, heatmap, hideTip } from "./charts.js";

// ------------------------------------------------------------------ state

const SERIES = 8;
const SEVERITIES = ["critical", "high", "medium", "low", "info"];
const MULTI = ["attack_layers", "actions", "impacts", "sectors", "topics"];
const state = {
  days: "30", from: "", to: "", grain: "auto",
  domain: "", severity: "", source: "", exploited: false,
  labels: [],      // [facet, value]
  entities: [],    // [id, name]
  tab: "overview",
};
const colorSlots = new Map();   // series name -> slot, stable for the session
let options = { facets: {}, sources: [] };
let searchMode = "keyword";

function colorFor(name) {
  if (name === "other") return "var(--other)";
  if (SEVERITIES.includes(name)) return `var(--sev-${name})`;
  if (!colorSlots.has(name)) colorSlots.set(name, (colorSlots.size % SERIES) + 1);
  return `var(--series-${colorSlots.get(name)})`;
}
// Color follows the entity across re-renders, never its rank.
function assignSlots(series) {
  for (const s of series) colorFor(s.name);
}

function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  for (const k of ["days", "from", "to", "grain", "domain", "severity", "source", "tab"]) {
    if (p.has(k)) state[k] = p.get(k);
  }
  state.exploited = p.get("exploited") === "1";
  state.labels = p.getAll("label").map((v) => v.split(":")).filter((v) => v.length === 2);
  state.entities = p.getAll("entity").map((v) => {
    const i = v.indexOf(":"); return [v.slice(0, i), v.slice(i + 1)];
  });
}
function writeHash() {
  const p = new URLSearchParams();
  for (const k of ["days", "from", "to", "grain", "domain", "severity", "source", "tab"]) {
    if (state[k]) p.set(k, state[k]);
  }
  if (state.exploited) p.set("exploited", "1");
  state.labels.forEach(([f, v]) => p.append("label", `${f}:${v}`));
  state.entities.forEach(([id, name]) => p.append("entity", `${id}:${name}`));
  history.replaceState(null, "", `#${p}`);
}

function params(extra = {}) {
  const p = new URLSearchParams();
  if (state.from) {
    p.set("from", state.from);
    if (state.to) p.set("to", nextDay(state.to));
  } else if (state.days === "all") {
    p.set("days", "36500");
  } else {
    p.set("days", state.days);
  }
  p.set("grain", state.grain);
  if (state.domain) p.set("domain", state.domain);
  if (state.severity) p.set("severity", state.severity);
  if (state.source) p.set("source", state.source);
  if (state.exploited) p.set("exploited", "1");
  state.labels.forEach(([f, v]) => p.append(f, v));
  state.entities.forEach(([id]) => p.append("entity", id));
  for (const [k, v] of Object.entries(extra)) if (v !== undefined && v !== null) p.set(k, v);
  return p;
}
const nextDay = (iso) => { const d = new Date(`${iso}T00:00:00`); d.setDate(d.getDate() + 1);
  return d.toISOString().slice(0, 10); };

async function api(path, extra, init) {
  const res = await fetch(`/api/${path}?${params(extra)}`, init);
  const body = await res.json();
  if (!res.ok) throw new Error(body.error || res.statusText);
  return body;
}

// ------------------------------------------------------------------ helpers

const $ = (id) => document.getElementById(id);
const safeUrl = (u) => (/^https?:\/\//i.test(u || "") ? u : null);
const when = (iso) => (iso ? new Date(iso).toLocaleDateString(undefined,
  { month: "short", day: "numeric", year: "2-digit" }) : "");

function sev(level) {
  if (!level) return el("span", { class: "muted", text: "—" });
  const dot = el("i"); dot.style.background = `var(--sev-${level})`;
  return el("span", { class: "sev" }, dot, level);
}

function addLabel(facet, value) {
  if (!state.labels.some(([f, v]) => f === facet && v === value)) state.labels.push([facet, value]);
  refresh();
}
function addEntity(id, name) {
  if (!state.entities.some(([i]) => String(i) === String(id))) state.entities.push([String(id), name]);
  refresh();
}

function table(container, columns, rows, { onRow, empty = "Nothing in this range." } = {}) {
  if (!rows.length) { container.replaceChildren(el("div", { class: "empty", text: empty })); return; }
  const head = el("tr", {}, columns.map((c) => el("th", { class: c.num ? "num" : "", text: c.label })));
  const body = rows.map((r) => {
    const tr = el("tr", { class: onRow ? "clickable" : "", tabindex: onRow ? 0 : undefined },
      columns.map((c) => {
        const v = c.render ? c.render(r) : r[c.key];
        return el("td", { class: [c.num ? "num" : "", c.cls || ""].join(" ") },
          v instanceof Node ? v : (c.num ? fmt(v) : (v ?? "")));
      }));
    if (onRow) {
      tr.addEventListener("click", (e) => { if (e.target.closest("a")) return; onRow(r); });
      tr.addEventListener("keydown", (e) => { if (e.key === "Enter") onRow(r); });
    }
    return tr;
  });
  container.replaceChildren(el("table", {}, el("thead", {}, head), el("tbody", {}, body)));
}

function titleCell(r) {
  const url = safeUrl(r.url);
  const bits = [url ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: r.title })
    : el("span", { text: r.title })];
  if (r.in_kev) bits.push(el("span", { class: "badge kev", text: "KEV" }));
  else if (r.exploited === "yes") bits.push(el("span", { class: "badge", text: "exploited" }));
  if (r.cluster_size > 1) bits.push(el("span", { class: "badge", text: `${r.cluster_size} articles` }));
  const sub = [r.source_name, r.cves, r.affected && `affects ${r.affected}`].filter(Boolean).join(" · ");
  return el("div", {}, ...bits, el("div", { class: "muted", text: sub }));
}

const ARTICLE_COLUMNS = [
  { label: "Date", render: (r) => when(r.event_at) },
  { label: "Severity", render: (r) => sev(r.severity) },
  { label: "Article", render: titleCell, cls: "title" },
  { label: "Type", render: (r) => pretty(r.article_type) },
];

function articleTable(container, rows, extra = []) {
  table(container, [...ARTICLE_COLUMNS, ...extra], rows, { onRow: (r) => openArticle(r.id) });
}

function entityTable(container, rows, { roleCol = false } = {}) {
  table(container, [
    { label: "Name", key: "name" },
    { label: "Stories", key: "stories", num: true },
    { label: "Articles", key: "articles", num: true },
    { label: "Critical/high", key: "severe", num: true },
    { label: "Worst", render: (r) => sev(r.worst) },
    ...(roleCol ? [{ label: "Roles", render: (r) => pretty(r.roles) }] : []),
    { label: "Last seen", render: (r) => when(r.last_seen) },
  ], rows, { onRow: (r) => addEntity(r.id, r.name) });
}

function showError(container, err) {
  container.replaceChildren(el("div", { class: "error", text: String(err.message || err) }));
}

async function load(id, fn) {
  try { await fn($(id)); } catch (err) { showError($(id), err); }
}

// ------------------------------------------------------------------ panels

function kpi(label, now, prev, { invert = false, suffix = "" } = {}) {
  const delta = now - prev;
  const cls = delta === 0 || prev === undefined ? "" : ((delta > 0) !== invert ? "up" : "down");
  const text = prev === undefined ? "" : prev === 0 ? (now ? "new this period" : "no change")
    : `${delta >= 0 ? "+" : ""}${fmt(delta)} vs previous (${fmt(prev)})`;
  return el("div", { class: "kpi" }, el("div", { class: "label", text: label }),
    el("div", { class: "value", text: fmt(now) + suffix }), el("div", { class: `delta ${cls}`, text }));
}

const panels = {
  async overview() {
    await Promise.all([
      load("kpis", async (c) => {
        const o = await api("overview");
        const n = o.current, p = o.previous;
        $("corpus").textContent = `${fmt(o.corpus.articles)} articles stored · ${fmt(o.corpus.classified)} classified`
          + ` · ${fmt(o.corpus.kev)} KEV entries · through ${when(o.corpus.last)}`;
        document.querySelectorAll(".grain-word").forEach((w) => { w.textContent = o.window.grain; });
        c.replaceChildren(
          kpi("Articles", n.articles, p.articles),
          kpi("Security articles", n.security, p.security),
          kpi("Critical", n.critical, p.critical, { invert: true }),
          kpi("High", n.high, p.high, { invert: true }),
          kpi("Exploited in the wild", n.exploited, p.exploited, { invert: true }),
          kpi("CVEs mentioned", n.cves, p.cves, { invert: true }),
          kpi("Affected organizations", n.affected_orgs, p.affected_orgs, { invert: true }),
          kpi("Distinct stories", n.stories, p.stories),
        );
        if (n.classified < n.articles) {
          c.appendChild(el("div", { class: "kpi" }, el("div", { class: "label", text: "Not yet classified" }),
            el("div", { class: "value", text: fmt(n.articles - n.classified) }),
            el("div", { class: "delta", text: "run `digest enrich` to catch up" })));
        }
      }),
      load("ts-severity", async (c) => stackedBars(c, await api("timeseries", { dim: "severity" }),
        { colorFor })),
      load("ts-layers", async (c) => { const d = await api("timeseries", { dim: "attack_layers" });
        assignSlots(d.series); lines(c, d, { colorFor }); }),
      load("bd-layers", async (c) => hbars(c, (await api("breakdown", { facet: "attack_layers" })).rows,
        { onClick: (v) => addLabel("attack_layers", v) })),
      load("critical", async (c) => articleTable(c, (await api("critical", { limit: 40 })).rows)),
    ]);
  },

  async threats() {
    await Promise.all([
      load("heatmap", async (c) => heatmap(c, await api("heatmap"), {
        onClick: (r, col) => { addLabel("attack_layers", r); addLabel("actions", col); } })),
      load("ts-actions", async (c) => { const d = await api("timeseries", { dim: "actions" });
        assignSlots(d.series); lines(c, d, { colorFor }); }),
      load("bd-impacts", async (c) => hbars(c, (await api("breakdown", { facet: "impacts" })).rows,
        { onClick: (v) => addLabel("impacts", v), color: "var(--series-2)" })),
      load("bd-actions", async (c) => hbars(c, (await api("breakdown", { facet: "actions" })).rows,
        { onClick: (v) => addLabel("actions", v), color: "var(--series-3)" })),
      load("bd-types", async (c) => hbars(c, (await api("breakdown", { facet: "article_type" })).rows,
        { color: "var(--series-7)" })),
      load("actors", async (c) => entityTable(c, (await api("entities", { kind: "threat_actor" })).rows,
        { roleCol: true })),
      load("malware", async (c) => entityTable(c, (await api("entities", { kind: "malware" })).rows)),
    ]);
  },

  async affected() {
    await Promise.all([
      load("orgs-affected", async (c) => entityTable(c,
        (await api("entities", { kind: "org", role: "affected" })).rows)),
      load("orgs-vendor", async (c) => entityTable(c,
        (await api("entities", { kind: "org", role: "vendor" })).rows)),
      load("orgs-reporter", async (c) => entityTable(c,
        (await api("entities", { kind: "org", role: "reporter", limit: 15 })).rows)),
      load("products", async (c) => entityTable(c, (await api("entities", { kind: "product" })).rows)),
      load("regions", async (c) => entityTable(c, (await api("entities", { kind: "region", limit: 15 })).rows)),
      load("bd-sectors", async (c) => hbars(c, (await api("breakdown", { facet: "sectors" })).rows,
        { onClick: (v) => addLabel("sectors", v), color: "var(--series-6)" })),
    ]);
  },

  async stories() {
    await Promise.all([
      load("stories", async (c) => table(c, [
        { label: "Story", render: (r) => { const url = safeUrl(r.url);
          return url ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: r.title })
            : el("span", { text: r.title }); }, cls: "title" },
        { label: "Sources", key: "sources", num: true },
        { label: "Articles", key: "articles", num: true },
        { label: "Sightings", key: "sightings", num: true },
        { label: "Worst", render: (r) => sev(r.worst) },
        { label: "Exploited", render: (r) => (r.exploited ? "yes" : "") },
        { label: "First", render: (r) => when(r.first_seen) },
        { label: "Last", render: (r) => when(r.last_seen) },
      ], (await api("stories")).rows, { onRow: (r) => openArticle(r.id),
        empty: "No story was covered more than once in this range." })),
      load("cves", async (c) => table(c, [
        { label: "CVE", render: (r) => el("span", {}, r.cve,
          r.in_kev ? el("span", { class: "badge kev", text: "KEV" }) : null) },
        { label: "Product (KEV)", render: (r) => [r.vendor, r.product].filter(Boolean).join(" ") },
        { label: "CVSS", render: (r) => (r.cvss ?? "") },
        { label: "Worst", render: (r) => sev(r.worst) },
        { label: "Articles", key: "articles", num: true },
        { label: "Sources", key: "sources", num: true },
        { label: "Ransomware", render: (r) => (r.ransomware === "Known" ? "known" : "") },
        { label: "KEV added", render: (r) => r.date_added || "" },
        { label: "First seen", render: (r) => when(r.first_seen) },
      ], (await api("cves", { limit: 80 })).rows, { onRow: (r) => addEntity(r.id, r.cve) })),
    ]);
  },

  async topics() {
    await Promise.all([
      load("ts-domain", async (c) => { const d = await api("timeseries", { dim: "domain" });
        assignSlots(d.series); stackedBars(c, d, { colorFor }); }),
      load("bd-domain", async (c) => { const d = await api("breakdown", { facet: "domain" });
        hbars(c, d.rows, { colorFor, onClick: (v) => { state.domain = v; syncControls(); refresh(); } }); }),
      load("bd-topics", async (c) => hbars(c, (await api("breakdown", { facet: "topics", limit: 20 })).rows,
        { onClick: (v) => addLabel("topics", v), color: "var(--series-5)", labelWidth: 170 })),
      load("orgs-all", async (c) => entityTable(c, (await api("entities", { kind: "org" })).rows,
        { roleCol: true })),
      load("bd-source", async (c) => hbars(c, (await api("breakdown", { facet: "source", limit: 50 })).rows,
        { labelWidth: 250, onClick: (v) => { state.source = v; syncControls(); refresh(); } })),
    ]);
  },

  async search() {
    if ($("q").value.trim()) await runSearch();
  },

  async sql() {},

  async health() {
    await load("runs", async (c) => {
      const h = await api("health");
      const ok = h.kev && h.kev.status === "ok";
      $("health-kpis").replaceChildren(
        el("div", { class: "kpi" }, el("div", { class: "label", text: "CISA KEV last refresh" }),
          el("div", { class: "value", text: h.kev ? (ok ? "ok" : "failed") : "never" }),
          el("div", { class: "delta", text: h.kev ? `${when(h.kev.attempted_at)} · ${fmt(h.kev.n_entries)} entries`
            + (ok ? "" : ` · last ok ${when(h.kev_last_ok) || "never"} · ${h.kev.error || ""}`) : "" })),
        el("div", { class: "kpi" }, el("div", { class: "label", text: "Unclassified backlog" }),
          el("div", { class: "value", text: fmt(h.unclassified) }),
          el("div", { class: "delta", text: "digest enrich clears it" })),
      );
      table(c, [
        { label: "Run", key: "id" },
        { label: "Started", render: (r) => new Date(r.started_at).toLocaleString() },
        { label: "Status", key: "status" },
        { label: "Wall time", render: (r) => (r.seconds == null ? "" : r.seconds > 3600
          ? `${(r.seconds / 3600).toFixed(1)}h` : `${Math.round(r.seconds / 60)}m`) },
        { label: "Fetched", key: "n_fetched", num: true },
        { label: "New", key: "n_new", num: true },
        { label: "Sent", key: "n_summarized", num: true },
        { label: "Enrich", render: (r) => { if (!r.enrich_status) return "";
          const s = JSON.parse(r.enrich_summary || "{}");
          return `${r.enrich_status} · ${fmt(s.classified)} classified${s.kev_ok === false ? " · KEV failed" : ""}`; } },
      ], h.runs);
      table($("sources"), [
        { label: "Source", key: "source" },
        { label: "Stored", key: "stored", num: true },
        { label: "Fetches", key: "fetches", num: true },
        { label: "Failures", key: "failures", num: true },
        { label: "Last error", render: (r) => el("span", { class: "muted", text: (r.last_error || "").slice(0, 80) }) },
      ], h.sources, { onRow: (r) => { state.source = r.source; syncControls(); refresh(); } });
      hbars($("sightings"), h.sightings.map((s) => ({ value: s.outcome, n: s.n })),
        { showDelta: false, color: "var(--series-1)" });
    });
  },
};

// ------------------------------------------------------------------ search, SQL, drawer

async function runSearch() {
  const q = $("q").value.trim();
  if (!q) return;
  const out = $("search-results");
  out.replaceChildren(el("div", { class: "empty", text: "Searching…" }));
  try {
    const res = await api("search", { q, mode: searchMode, limit: 60 });
    articleTable(out, res.rows, searchMode === "semantic"
      ? [{ label: "Similarity", render: (r) => r.similarity.toFixed(2) }] : []);
  } catch (err) { showError(out, err); }
}

let entityTimer;
async function lookupEntities() {
  const q = $("entity-q").value.trim();
  const out = $("entity-results");
  if (q.length < 2) { out.replaceChildren(); return; }
  const res = await fetch(`/api/entity-lookup?q=${encodeURIComponent(q)}`).then((r) => r.json());
  table(out, [
    { label: "Entity", key: "name" },
    { label: "Kind", render: (r) => pretty(r.kind) },
    { label: "Articles", key: "articles", num: true },
  ], res.rows || [], { onRow: (r) => addEntity(r.id, r.name), empty: "No match." });
}

const SAVED_SQL = {
  "Severity mix per week": `SELECT date(event_at, 'localtime', '-6 days', 'weekday 1') AS week,
       severity, COUNT(*) AS n
FROM article_facts WHERE severity IS NOT NULL
GROUP BY 1, 2 ORDER BY 1 DESC, 2`,
  "Organizations hit by exploited bugs": `SELECT e.name, COUNT(DISTINCT f.article_id) AS articles,
       GROUP_CONCAT(DISTINCT f.severity) AS severities
FROM article_facts f
JOIN article_entities ae ON ae.article_id = f.article_id AND ae.role = 'affected'
JOIN entities e ON e.id = ae.entity_id AND e.kind = 'org'
WHERE f.exploited = 'yes'
GROUP BY e.id ORDER BY articles DESC LIMIT 50`,
  "KEV CVEs in the news": `SELECT k.cve_id, k.vendor, k.product, k.date_added, COUNT(*) AS articles
FROM kev k JOIN entities e ON e.kind = 'cve' AND e.name = k.cve_id
JOIN article_entities ae ON ae.entity_id = e.id
GROUP BY k.cve_id ORDER BY k.date_added DESC LIMIT 100`,
  "Supply-chain stories": `SELECT f.event_at, f.severity, f.title, f.source_name
FROM article_facts f JOIN article_labels l
  ON l.article_id = f.article_id AND l.facet = 'attack_layers' AND l.value = 'supply_chain'
ORDER BY f.event_at DESC LIMIT 100`,
  "Duplicates the digest skipped": `SELECT outcome, COUNT(*) AS items, SUM(times_seen) AS sightings
FROM sightings GROUP BY outcome ORDER BY items DESC`,
  "Classification backlog by source": `SELECT a.source_name, COUNT(*) AS unclassified
FROM articles a LEFT JOIN classifications c ON c.article_id = a.id
WHERE c.article_id IS NULL GROUP BY 1 ORDER BY 2 DESC`,
};

async function runSql() {
  const out = $("sql-results");
  out.replaceChildren(el("div", { class: "empty", text: "Running…" }));
  try {
    const res = await fetch("/api/sql", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sql: $("sql").value }) });
    const body = await res.json();
    if (!res.ok) throw new Error(body.error);
    const cols = body.columns.map((c, i) => ({ label: c, render: (r) => (r[i] === null ? "" : String(r[i])) }));
    table(out, cols, body.rows, { empty: "No rows." });
    if (body.truncated) out.appendChild(el("p", { class: "sub", text: "Showing the first 1,000 rows." }));
  } catch (err) { showError(out, err); }
}

async function openArticle(id) {
  const drawer = $("drawer"), body = $("drawer-body");
  drawer.hidden = false;
  body.replaceChildren(el("div", { class: "empty", text: "Loading…" }));
  try {
    const a = await fetch(`/api/article?id=${id}`).then(async (r) => {
      const b = await r.json(); if (!r.ok) throw new Error(b.error); return b; });
    const url = safeUrl(a.url);
    const tagButtons = (items, onClick, label) => el("div", { class: "tags" },
      items.map((i) => el("button", { type: "button", class: "tag", text: label(i), onclick: () => onClick(i) })));
    const sections = [
      el("h3", {}, url ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: a.title })
        : a.title),
      el("div", { class: "muted", text: [a.source_name, when(a.event_at), pretty(a.domain),
        pretty(a.article_type)].filter(Boolean).join(" · ") }),
      el("div", { style: "margin-top:8px" }, sev(a.severity),
        a.in_kev ? el("span", { class: "badge kev", text: "CISA KEV" }) : null,
        a.exploited === "yes" ? el("span", { class: "badge", text: "exploited" }) : null,
        a.cvss ? el("span", { class: "badge", text: `CVSS ${a.cvss}` }) : null),
    ];
    if (a.summary) sections.push(el("h4", { text: "Digest summary" }), el("pre", { text: a.summary }));
    if (a.labels.length) sections.push(el("h4", { text: "Labels (click to filter)" }),
      tagButtons(a.labels, (l) => { addLabel(l.facet, l.value); }, (l) => `${pretty(l.facet)}: ${pretty(l.value)}`));
    if (a.entities.length) sections.push(el("h4", { text: "Entities (click to filter)" }),
      tagButtons(a.entities, (e) => addEntity(e.id, e.name),
        (e) => `${pretty(e.kind)}: ${e.name}${e.role ? ` (${pretty(e.role)})` : ""}`));
    if (a.score) sections.push(el("h4", { text: "Digest score" }),
      el("div", { class: "muted", text: `${a.score.final_score.toFixed(2)} ${a.score.kept ? "· sent" : "· not sent"} — ${a.score.llm_reason || ""}` }));
    if (a.seen_in.length > 1) sections.push(el("h4", { text: `Seen ${a.seen_in.length} times` }),
      el("div", {}, a.seen_in.map((s) => el("div", { class: "muted",
        text: `${s.source_name} · ${pretty(s.outcome)} · ${when(s.first_seen_at)}` }))));
    if (a.cluster.length) {
      const box = el("div");
      sections.push(el("h4", { text: "Same story" }), box);
      table(box, [{ label: "Date", render: (r) => when(r.event_at) },
        { label: "Article", render: (r) => el("div", {}, r.title, el("div", { class: "muted", text: r.source_name })) },
        { label: "Sim.", render: (r) => (r.similarity ? r.similarity.toFixed(2) : "") }], a.cluster,
      { onRow: (r) => openArticle(r.id) });
    }
    const similar = el("div", { class: "empty", text: "Loading…" });
    sections.push(el("h4", { text: "More like this" }), similar);
    if (a.excerpt) sections.push(el("h4", { text: "Text" }), el("pre", { text: `${a.excerpt}…` }));
    body.replaceChildren(...sections);
    try {
      const res = await fetch(`/api/similar?id=${id}&days=36500&limit=8`).then((r) => r.json());
      table(similar, [{ label: "Sim.", render: (r) => r.similarity.toFixed(2) },
        { label: "Article", render: (r) => el("div", {}, r.title, el("div", { class: "muted",
          text: `${r.source_name} · ${when(r.event_at)}` })) }], res.rows || [],
      { onRow: (r) => openArticle(r.id) });
    } catch (err) { showError(similar, err); }
  } catch (err) { showError(body, err); }
}

// ------------------------------------------------------------------ controls

function syncControls() {
  document.querySelectorAll("#ranges button").forEach((b) => {
    b.classList.toggle("on", !state.from && b.dataset.days === state.days);
    b.setAttribute("aria-pressed", String(!state.from && b.dataset.days === state.days));
  });
  $("from").value = state.from; $("to").value = state.to;
  $("grain").value = state.grain;
  for (const id of ["domain", "severity", "source"]) $(id).value = state[id];
  const layer = state.labels.find(([f]) => f === "attack_layers");
  $("attack_layers").value = layer ? layer[1] : "";
  $("exploited").checked = state.exploited;
  document.querySelectorAll("#tabs button").forEach((b) =>
    b.setAttribute("aria-selected", String(b.dataset.tab === state.tab)));
  document.querySelectorAll("[data-panel]").forEach((p) => { p.hidden = p.dataset.panel !== state.tab; });

  const chips = [];
  const chip = (text, onRemove) => chips.push(el("span", { class: "chip" }, text,
    el("button", { type: "button", "aria-label": `Remove ${text}`, text: "✕", onclick: onRemove })));
  state.labels.forEach(([f, v], i) => chip(`${pretty(f)}: ${pretty(v)}`, () => { state.labels.splice(i, 1); refresh(); }));
  state.entities.forEach(([, name], i) => chip(name, () => { state.entities.splice(i, 1); refresh(); }));
  if (chips.length > 1) chips.push(el("button", { type: "button", class: "ghost", text: "Clear all",
    onclick: () => { state.labels = []; state.entities = []; refresh(); } }));
  $("chips").replaceChildren(...chips);
}

function fillSelect(id, values) {
  const sel = $(id);
  for (const v of values) sel.appendChild(el("option", { value: v, text: pretty(v) }));
}

let refreshing = 0;
async function refresh() {
  hideTip();
  writeHash();
  syncControls();
  const ticket = ++refreshing;
  $("main").classList.add("loading");
  try { await panels[state.tab](); } finally {
    if (ticket === refreshing) $("main").classList.remove("loading");
  }
}

function wire() {
  document.querySelectorAll("#ranges button").forEach((b) => b.addEventListener("click", () => {
    state.days = b.dataset.days; state.from = ""; state.to = ""; refresh(); }));
  $("from").addEventListener("change", () => { state.from = $("from").value;
    if (!state.to) state.to = new Date().toISOString().slice(0, 10); refresh(); });
  $("to").addEventListener("change", () => { state.to = $("to").value; if (state.from) refresh(); });
  $("grain").addEventListener("change", () => { state.grain = $("grain").value; refresh(); });
  for (const id of ["domain", "severity", "source"]) {
    $(id).addEventListener("change", () => { state[id] = $(id).value; refresh(); });
  }
  $("attack_layers").addEventListener("change", () => {
    state.labels = state.labels.filter(([f]) => f !== "attack_layers");
    if ($("attack_layers").value) state.labels.push(["attack_layers", $("attack_layers").value]);
    refresh();
  });
  $("exploited").addEventListener("change", () => { state.exploited = $("exploited").checked; refresh(); });
  document.querySelectorAll("#tabs button").forEach((b) => b.addEventListener("click", () => {
    state.tab = b.dataset.tab; refresh(); }));
  $("search-form").addEventListener("submit", (e) => { e.preventDefault(); runSearch(); });
  document.querySelectorAll("#search-form .seg button").forEach((b) => b.addEventListener("click", () => {
    searchMode = b.dataset.mode;
    document.querySelectorAll("#search-form .seg button").forEach((x) => x.classList.toggle("on", x === b));
    runSearch();
  }));
  $("entity-q").addEventListener("input", () => { clearTimeout(entityTimer); entityTimer = setTimeout(lookupEntities, 200); });
  const saved = $("saved-sql");
  saved.appendChild(el("option", { value: "", text: "Saved queries…" }));
  Object.keys(SAVED_SQL).forEach((k) => saved.appendChild(el("option", { value: k, text: k })));
  saved.addEventListener("change", () => { if (saved.value) { $("sql").value = SAVED_SQL[saved.value]; runSql(); } });
  $("run-sql").addEventListener("click", runSql);
  $("sql").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) runSql(); });
  $("sql").value = SAVED_SQL["Severity mix per week"];
  $("drawer-close").addEventListener("click", () => { $("drawer").hidden = true; });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("drawer").hidden = true; });
  $("theme").addEventListener("click", () => {
    const root = document.documentElement;
    const dark = root.dataset.theme ? root.dataset.theme === "dark"
      : matchMedia("(prefers-color-scheme: dark)").matches;
    root.dataset.theme = dark ? "light" : "dark";
    localStorage.setItem("theme", root.dataset.theme);
  });
  let resizeTimer;
  window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(refresh, 250); });
}

async function init() {
  const hashTheme = new URLSearchParams(location.hash.slice(1)).get("theme");
  const theme = ["light", "dark"].includes(hashTheme) ? hashTheme : localStorage.getItem("theme");
  if (theme) document.documentElement.dataset.theme = theme;
  readHash();
  wire();
  try {
    options = await fetch("/api/options").then((r) => r.json());
  } catch { /* the panels will show the error */ }
  fillSelect("domain", (options.facets.domain || []).map((v) => v.value));
  fillSelect("severity", SEVERITIES);
  fillSelect("attack_layers", (options.facets.attack_layers || []).map((v) => v.value));
  fillSelect("source", options.sources || []);
  refresh();
}

init();
