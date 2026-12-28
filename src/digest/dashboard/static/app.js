import { el, fmt, pretty, stackedBars, lines, hbars, heatmap, hideTip } from "./charts.js";

// ------------------------------------------------------------------ state

const SERIES = 8;
const SEVERITIES = ["critical", "high", "medium", "low", "info"];
const MULTI = ["attack_layers", "actions", "impacts", "sectors", "topics"];
const state = {
  days: "30", from: "", to: "", grain: "auto",
  domain: "", severity: "", source: "", stream: "", exploited: false,
  labels: [],      // [facet, value]
  entities: [],    // [id, name]
  inc: [],         // [field, value]: incident filters on the Cyber attacks tab
  incOrder: "recent",
  tab: "overview",
};
const INC_SELECTS = ["country", "attack_type", "sector", "victim_type", "impact_level", "ai_involvement"];
const IMPACTS = ["critical", "high", "medium", "low", "unknown"];
const AI_COLORS = { confirmed: "var(--series-7)", suspected: "var(--series-4)", none: "var(--other)" };
const colorSlots = new Map();   // series name -> slot, stable for the session
let options = { facets: {}, sources: [] };
let searchMode = "keyword";

function impactColor(level) {
  return level === "unknown" ? "var(--sev-info)" : `var(--sev-${level})`;
}
function colorFor(name) {
  if (name === "other" || name === "unknown") return "var(--other)";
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
  for (const k of ["days", "from", "to", "grain", "domain", "severity", "source", "stream", "tab"]) {
    if (p.has(k)) state[k] = p.get(k);
  }
  state.inc = p.getAll("inc").map((v) => { const i = v.indexOf(":"); return [v.slice(0, i), v.slice(i + 1)]; })
    .filter(([f, v]) => f && v);
  state.exploited = p.get("exploited") === "1";
  state.labels = p.getAll("label").map((v) => v.split(":")).filter((v) => v.length === 2);
  state.entities = p.getAll("entity").map((v) => {
    const i = v.indexOf(":"); return [v.slice(0, i), v.slice(i + 1)];
  });
}
function writeHash() {
  const p = new URLSearchParams();
  for (const k of ["days", "from", "to", "grain", "domain", "severity", "source", "stream", "tab"]) {
    if (state[k]) p.set(k, state[k]);
  }
  state.inc.forEach(([f, v]) => p.append("inc", `${f}:${v}`));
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
  if (state.stream) p.set("stream", state.stream);
  state.inc.forEach(([f, v]) => p.append("inc", `${f}:${v}`));
  if (state.exploited) p.set("exploited", "1");
  state.labels.forEach(([f, v]) => p.append(f, v));
  state.entities.forEach(([id]) => p.append("entity", id));
  for (const [k, v] of Object.entries(extra)) {
    if (v === undefined || v === null) continue;
    if (k === "inc") p.append(k, v); else p.set(k, v);  // incident filters stack
  }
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
function setInc(field, value) {
  // Single-valued incident fields hold one value; multi-valued ones stack.
  const multi = ["attack_types", "impacts", "data_types", "ai_roles", "countries"].includes(field);
  if (!multi) state.inc = state.inc.filter(([f]) => f !== field);
  if (value && !state.inc.some(([f, v]) => f === field && v === value)) state.inc.push([field, value]);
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
          kpi("Cyber attacks (incidents)", n.incidents, p.incidents, { invert: true }),
          kpi("AI-involved attacks", n.ai_incidents, p.ai_incidents, { invert: true }),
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
      load("ov-attacks", async (c) => { const d = await api("attacks/timeseries", { dim: "attack_type" });
        assignSlots(d.series); stackedBars(c, d, { colorFor }); }),
    ]);
  },

  async attacks() {
    const bars = (id, facet, opts = {}) => load(id, async (c) => {
      const d = await api("attacks/breakdown", { facet, limit: opts.limit || 12 });
      hbars(c, d.rows, { onClick: (v) => setInc(opts.field || facet, v), labelWidth: opts.labelWidth || 160,
        color: opts.color, colorFor: opts.colorFor });
    });
    await Promise.all([
      load("attack-kpis", async (c) => {
        const o = await api("attacks/overview");
        const n = o.current, p = o.previous;
        c.replaceChildren(
          kpi("Incidents", n.incidents, p.incidents, { invert: true }),
          kpi("Named victims", n.named, p.named, { invert: true }),
          kpi("Countries", n.countries, p.countries),
          kpi("Ransomware", n.ransomware, p.ransomware, { invert: true }),
          kpi("Critical impact", n.critical, p.critical, { invert: true }),
          kpi("Records / people exposed", n.records, p.records, { invert: true }),
          kpi("AI involved", n.ai, p.ai, { invert: true }),
          kpi("AI confirmed", n.ai_confirmed, p.ai_confirmed, { invert: true }),
        );
        if (!o.corpus.incidents) {
          c.appendChild(el("div", { class: "kpi" }, el("div", { class: "label", text: "No incidents yet" }),
            el("div", { class: "value", text: "—" }),
            el("div", { class: "delta", text: "run `digest attacks run` to search and extract" })));
        }
      }),
      load("at-ts-type", async (c) => { const d = await api("attacks/timeseries", { dim: "attack_type" });
        assignSlots(d.series); stackedBars(c, d, { colorFor }); }),
      load("at-ts-ai", async (c) => {
        const d = await api("attacks/timeseries", { dim: "ai_involvement" });
        d.series = d.series.filter((s) => s.name !== "none");
        stackedBars(c, d, { colorFor: (n) => AI_COLORS[n] || "var(--other)" });
      }),
      bars("at-ai-roles", "ai_roles", { color: "var(--series-7)", labelWidth: 180 }),
      bars("at-country", "country", { limit: 20 }),
      bars("at-continent", "continent", { color: "var(--series-6)" }),
      bars("at-type", "attack_type", { colorFor, limit: 16 }),
      bars("at-impact", "impact_level", { colorFor: impactColor }),
      bars("at-sector", "sector", { color: "var(--series-3)" }),
      bars("at-victim-type", "victim_type", { color: "var(--series-2)", labelWidth: 180 }),
      bars("at-vector", "initial_vector", { color: "var(--series-5)", labelWidth: 190 }),
      bars("at-actor", "actor", { color: "var(--series-8)" }),
      bars("at-attacker-country", "attacker_country", { color: "var(--series-8)" }),
      bars("at-data", "data_types", { color: "var(--series-4)" }),
      load("at-ai-table", async (c) => {
        const rows = (await api("attacks/list", { limit: 200, order: "recent", inc: "ai_involvement:any" })).rows
          .filter((r) => r.ai_involvement !== "none");
        table(c, [
          { label: "Reported", render: (r) => when(r.reported_at) },
          { label: "Victim", render: victimCell, cls: "title" },
          { label: "AI", render: aiBadge },
          { label: "How AI was involved", render: (r) => el("div", {},
            el("div", { class: "muted", text: pretty(r.ai_roles || "") }), r.ai_description || "",
            r.ai_evidence ? el("blockquote", { class: "evidence",
              text: `“${r.ai_evidence}” ${r.ai_evidence_verified ? "✓" : "(not found verbatim)"}` }) : null) },
        ], rows, { onRow: (r) => openIncident(r.id),
          empty: "No incident in this range connects AI to the attack." });
      }),
      load("at-list", async (c) => incidentTable(c,
        (await api("attacks/list", { limit: 300, order: state.incOrder })).rows)),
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
        el("div", { class: "kpi" }, el("div", { class: "label", text: "Last attack sweep" }),
          el("div", { class: "value", text: h.attacks.last_status || "never" }),
          el("div", { class: "delta", text: `${h.attacks.last_sweep ? when(h.attacks.last_sweep) + " · " : ""}`
            + `${fmt(h.attacks.found)} with incidents · ${fmt(h.attacks.none)} without · ${fmt(h.attacks.failed)} failed` })),
      );
      table(c, [
        { label: "Run", key: "id" },
        { label: "Kind", render: (r) => (r.kind === "attacks" ? "attack sweep" : "digest") },
        { label: "Started", render: (r) => new Date(r.started_at).toLocaleString() },
        { label: "Status", key: "status" },
        { label: "Wall time", render: (r) => (r.seconds == null ? "" : r.seconds > 3600
          ? `${(r.seconds / 3600).toFixed(1)}h` : `${Math.round(r.seconds / 60)}m`) },
        { label: "Fetched", key: "n_fetched", num: true },
        { label: "New", key: "n_new", num: true },
        { label: "Sent", key: "n_summarized", num: true },
        { label: "Enrich", render: (r) => { if (!r.enrich_status) return "";
          const s = JSON.parse(r.enrich_summary || "{}");
          if (r.kind === "attacks") return `${r.enrich_status} · ${fmt(s.read)} read · ${fmt(s.reports)} incidents`
            + ` · ${fmt(s.ai_reports)} AI`;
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
  "Cyber attacks with AI involvement": `SELECT reported_at, victim_name, country, attack_type,
       ai_involvement, ai_description, ai_evidence, ai_evidence_verified
FROM incidents WHERE ai_involvement != 'none' ORDER BY reported_at DESC LIMIT 200`,
  "Cyber attacks per country and type": `SELECT country, continent, attack_type, COUNT(*) AS incidents,
       SUM(COALESCE(records_affected, people_affected, 0)) AS records
FROM incidents GROUP BY 1, 2, 3 ORDER BY incidents DESC LIMIT 200`,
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

// ------------------------------------------------------------------ incidents

const money = (v) => (v ? `$${v >= 1e9 ? (v / 1e9).toFixed(1) + "B" : v >= 1e6 ? (v / 1e6).toFixed(1) + "M"
  : v >= 1e3 ? Math.round(v / 1e3) + "k" : v}` : "");
const bigNum = (v) => (v ? (v >= 1e6 ? `${(v / 1e6).toFixed(v >= 1e7 ? 0 : 1)}M` : fmt(v)) : "");

function impactChip(level) {
  if (!level || level === "unknown") return el("span", { class: "muted", text: "unknown" });
  return sev(level);
}
function aiBadge(r) {
  if (r.ai_involvement === "none") return "";
  return el("span", { class: `badge ai ${r.ai_involvement}`, text: `AI ${r.ai_involvement}` });
}
function victimCell(r) {
  const name = r.victim_name || `Unnamed ${pretty(r.victim_type)}`;
  const url = safeUrl(r.url);
  return el("div", {}, url ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: name })
    : el("span", { text: name }),
  el("div", { class: "muted", text: [pretty(r.victim_type), r.summary].filter(Boolean).join(" · ") }));
}
function incidentTable(container, rows) {
  table(container, [
    { label: "Reported", render: (r) => when(r.reported_at) },
    { label: "Attack date", render: (r) => r.attack_date || "" },
    { label: "Victim", render: victimCell, cls: "title" },
    { label: "Country", render: (r) => r.country_name || "" },
    { label: "Sector", render: (r) => pretty(r.sector) },
    { label: "Attack", render: (r) => pretty(r.attack_type) },
    { label: "Actor", render: (r) => r.threat_actor || "" },
    { label: "Impact", render: (r) => impactChip(r.impact_level) },
    { label: "Records", render: (r) => bigNum(r.records_affected || r.people_affected) },
    { label: "AI", render: aiBadge },
    { label: "Sources", key: "n_sources", num: true },
  ], rows, { onRow: (r) => openIncident(r.id), empty: "No incidents in this range." });
}

async function openIncident(id) {
  const drawer = $("drawer"), body = $("drawer-body");
  drawer.hidden = false;
  body.replaceChildren(el("div", { class: "empty", text: "Loading…" }));
  try {
    const i = await fetch(`/api/attacks/incident?id=${id}`).then(async (r) => {
      const b = await r.json(); if (!r.ok) throw new Error(b.error); return b; });
    const labels = (facet) => i.labels.filter((l) => l.facet === facet).map((l) => l.label || pretty(l.value));
    const attrs = [
      ["Victim type", pretty(i.victim_type)], ["Sector", pretty(i.sector)],
      ["Country", i.country_name], ["Other countries", labels("countries").filter((c) => c !== i.country_name).join(", ")],
      ["Attack date", i.attack_date], ["Disclosed", i.disclosed_date],
      ["First reported", when(i.reported_at)], ["Last reported", when(i.last_reported_at)],
      ["Attack type", pretty(i.attack_type)], ["All types", labels("attack_types").join(", ")],
      ["How they got in", pretty(i.initial_vector)],
      ["Threat actor", i.threat_actor ? `${i.threat_actor} (${pretty(i.actor_type)})` : ""],
      ["Attribution", pretty(i.attribution)], ["Attacker country", i.attacker_country_name],
      ["Records affected", bigNum(i.records_affected)], ["People affected", bigNum(i.people_affected)],
      ["Data taken", labels("data_types").join(", ")], ["Consequences", labels("impacts").join(", ")],
      ["Downtime", i.downtime_days ? `${i.downtime_days} days` : ""],
      ["Financial loss", money(i.financial_loss_usd)], ["Ransom demanded", money(i.ransom_demand_usd)],
      ["Ransom paid", i.ransom_paid === "unknown" ? "" : i.ransom_paid],
      ["Status", pretty(i.status)], ["Confirmation", pretty(i.confirmation)],
    ].filter(([, v]) => v && v !== "unknown");
    const sections = [
      el("h3", { text: i.victim_name || `Unnamed ${pretty(i.victim_type)}` }),
      el("div", { style: "margin-top:4px" }, impactChip(i.impact_level), aiBadge(i)),
      i.summary ? el("p", { text: i.summary }) : null,
      i.impact_summary ? el("p", { class: "muted", text: i.impact_summary }) : null,
      el("dl", { class: "attrs" }, attrs.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", { text: v })])),
    ];
    if (i.ai_involvement !== "none" || i.ai_description) {
      sections.push(el("h4", { text: "AI involvement" }),
        el("div", {}, `${pretty(i.ai_involvement)} · ${labels("ai_roles").join(", ")}`),
        i.ai_description ? el("p", { text: i.ai_description }) : null,
        i.ai_evidence ? el("blockquote", { class: "evidence", text: `“${i.ai_evidence}” `
          + (i.ai_evidence_verified ? "✓ found verbatim in the article" : "(not found verbatim)") }) : null);
    }
    const filters = [
      i.country && ["Filter by this country", () => setInc("country", i.country)],
      i.threat_actor && ["Filter by this actor", () => setInc("actor", i.threat_actor)],
      i.victim_entity_id && ["Show this victim's articles", () => { state.tab = "overview"; $("drawer").hidden = true;
        addEntity(i.victim_entity_id, i.victim_name); }],
    ].filter(Boolean);
    if (filters.length) sections.push(el("div", { class: "tags" }, filters.map(([t, f]) =>
      el("button", { type: "button", class: "tag", text: t, onclick: f }))));
    const box = el("div");
    sections.push(el("h4", { text: `Reported in ${i.reports.length} article(s)` }), box);
    body.replaceChildren(...sections.filter(Boolean));
    table(box, [
      { label: "Date", render: (r) => when(r.event_at) },
      { label: "Article", render: (r) => el("div", {}, r.title, el("div", { class: "muted",
        text: `${r.source_name} · ${r.stream === "attacks" ? "attack search" : "digest feed"}` })) },
      { label: "AI", render: (r) => (r.ai_involvement === "none" ? "" : r.ai_involvement) },
    ], i.reports, { onRow: (r) => openArticle(r.article_id) });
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
  for (const id of ["domain", "severity", "source", "stream"]) $(id).value = state[id];
  for (const f of INC_SELECTS) {
    const hit = state.inc.find(([k]) => k === f);
    $(`inc-${f}`).value = hit ? hit[1] : "";
  }
  document.querySelectorAll("#inc-order button").forEach((b) => b.classList.toggle("on", b.dataset.order === state.incOrder));
  $("export-csv").href = `/api/attacks/export?${params({ format: "csv" })}`;
  $("export-json").href = `/api/attacks/export?${params({ format: "json" })}`;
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
  state.inc.forEach(([f, v], i) => {
    const country = (options.attacks?.country || []).find((c) => c.value === v);
    chip(`attack ${pretty(f)}: ${country && f.includes("country") ? country.description : pretty(v)}`,
      () => { state.inc.splice(i, 1); refresh(); });
  });
  if (chips.length > 1) chips.push(el("button", { type: "button", class: "ghost", text: "Clear all",
    onclick: () => { state.labels = []; state.entities = []; state.inc = []; refresh(); } }));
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
  for (const id of ["domain", "severity", "source", "stream"]) {
    $(id).addEventListener("change", () => { state[id] = $(id).value; refresh(); });
  }
  for (const f of INC_SELECTS) $(`inc-${f}`).addEventListener("change", () => setInc(f, $(`inc-${f}`).value));
  document.querySelectorAll("#inc-order button").forEach((b) => b.addEventListener("click", () => {
    state.incOrder = b.dataset.order; refresh(); }));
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
  const vocab = options.attacks || {};
  for (const f of ["attack_type", "sector", "victim_type"]) {
    fillSelect(`inc-${f}`, (vocab[f] || []).map((v) => v.value));
  }
  fillSelect("inc-impact_level", IMPACTS);
  const countrySel = $("inc-country");
  for (const c of vocab.country || []) countrySel.appendChild(el("option", { value: c.value, text: c.description }));
  refresh();
}

init();
