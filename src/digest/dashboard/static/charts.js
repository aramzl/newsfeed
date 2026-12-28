// Minimal SVG charts. Every label is set with textContent (titles come from feeds).
const NS = "http://www.w3.org/2000/svg";
const tooltip = () => document.getElementById("tooltip");

export function svg(tag, attrs = {}, parent) {
  const node = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  if (parent) parent.appendChild(node);
  return node;
}

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(typeof child === "string" || typeof child === "number"
      ? document.createTextNode(String(child)) : child);
  }
  return node;
}

export const fmt = (n) => (n ?? 0).toLocaleString();
export const pretty = (s) => String(s ?? "").replaceAll("_", " ");

// --------------------------------------------------------------------------- tooltip

export function showTip(event, title, rows) {
  const tip = tooltip();
  tip.replaceChildren(el("div", { class: "tt-title", text: title }));
  for (const r of rows) {
    const key = el("span", { class: "tt-key" });
    key.style.background = r.color || "var(--text-secondary)";
    tip.appendChild(el("div", { class: "tt-row" }, key, el("b", { text: fmt(r.value) }),
      el("span", { text: pretty(r.name) })));
  }
  tip.hidden = false;
  const pad = 14;
  const { innerWidth: w, innerHeight: h } = window;
  const box = tip.getBoundingClientRect();
  let x = event.clientX + pad, y = event.clientY + pad;
  if (x + box.width > w - 8) x = event.clientX - box.width - pad;
  if (y + box.height > h - 8) y = event.clientY - box.height - pad;
  tip.style.left = `${x}px`; tip.style.top = `${y}px`;
}
export const hideTip = () => { tooltip().hidden = true; };

function empty(container, text = "No data in this range.") {
  container.replaceChildren(el("div", { class: "empty", text }));
}

// Counts are integers: pick an integer tick step (1, 2, 5 × 10^k) so 4 ticks cover v.
function niceMax(v, ticks = 4) {
  if (v <= 0) return ticks;
  const raw = v / ticks;
  const p = 10 ** Math.floor(Math.log10(raw));
  let step = 10 * p;
  for (const m of [1, 2, 5]) if (m * p >= raw) { step = m * p; break; }
  return Math.max(1, step) * ticks;
}

function legend(series, colorFor, kind = "rect") {
  return el("div", { class: "legend" }, series.map((s) => {
    const key = el("span", { class: kind === "line" ? "key line" : "key" });
    key.style.background = colorFor(s.name);
    return el("span", {}, key, `${pretty(s.name)} (${fmt(s.total)})`);
  }));
}

function shortDate(iso, grain) {
  const d = new Date(`${iso}T00:00:00`);
  const opts = { month: "short", day: "numeric" };
  return (grain === "week" ? "wk " : "") + d.toLocaleDateString(undefined, opts);
}

function xTicks(n, width) {
  const every = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(width / 70))));
  return (i) => i % every === 0;
}

function frame(container, height) {
  const width = Math.max(280, container.clientWidth || 600);
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img" });
  return { width, height, root };
}

function yAxis(root, { left, right, top, bottom, max, width }) {
  const ticks = 4;
  for (let i = 0; i <= ticks; i++) {
    const v = (max / ticks) * i;
    const y = bottom - ((bottom - top) * i) / ticks;
    svg("line", { x1: left, x2: width - right, y1: y, y2: y,
      class: i === 0 ? "baseline" : "grid-line" }, root);
    const t = svg("text", { x: left - 6, y: y + 4, "text-anchor": "end" }, root);
    t.textContent = Number.isInteger(v) ? fmt(v) : v.toFixed(1);
  }
}

// --------------------------------------------------------------------------- stacked bars

export function stackedBars(container, data, { colorFor, onClick, height = 230 } = {}) {
  const series = data.series.filter((s) => s.total > 0);
  if (!series.length) return empty(container);
  const n = data.buckets.length;
  const totals = data.buckets.map((_, i) => series.reduce((a, s) => a + s.values[i], 0));
  const { width, root } = frame(container, height);
  const m = { left: 40, right: 8, top: 8, bottom: height - 22 };
  const max = niceMax(Math.max(...totals));
  yAxis(root, { ...m, max, width });
  const band = (width - m.left - m.right) / n;
  const barW = Math.max(2, Math.min(28, band - 2));
  const y = (v) => m.bottom - ((m.bottom - m.top) * v) / max;
  const showTick = xTicks(n, width - m.left);

  data.buckets.forEach((bucket, i) => {
    const x = m.left + band * i + (band - barW) / 2;
    let acc = 0;
    const group = svg("g", {}, root);
    series.forEach((s, si) => {
      const v = s.values[i];
      if (!v) return;
      const y0 = y(acc), y1 = y(acc + v);
      acc += v;
      const top = si === series.length - 1 || !series.slice(si + 1).some((t) => t.values[i]);
      // 2px surface gap between stacked segments; rounded top on the last one.
      const h = Math.max(1, y0 - y1 - (top ? 0 : 2));
      svg("rect", { x, y: y1 + (top ? 0 : 2), width: barW, height: h,
        rx: top ? Math.min(4, barW / 2) : 0, fill: colorFor(s.name), class: "mark" }, group);
      if (top && h > 4) {  // square off the bottom of a rounded top segment
        svg("rect", { x, y: y1 + Math.min(4, h / 2), width: barW, height: h - Math.min(4, h / 2),
          fill: colorFor(s.name), class: "mark" }, group);
      }
    });
    const hit = svg("rect", { x: m.left + band * i, y: m.top, width: band, height: m.bottom - m.top,
      class: "hit", tabindex: 0 }, root);
    const rows = series.map((s) => ({ name: s.name, value: s.values[i], color: colorFor(s.name) }))
      .filter((r) => r.value).reverse();
    const tip = (e) => showTip(e, `${shortDate(bucket, data.grain)} · ${fmt(totals[i])} total`, rows);
    hit.addEventListener("pointermove", tip);
    hit.addEventListener("focus", (e) => { const b = hit.getBoundingClientRect();
      tip({ clientX: b.right, clientY: b.top }); });
    hit.addEventListener("pointerleave", hideTip);
    hit.addEventListener("blur", hideTip);
    if (onClick) hit.addEventListener("click", () => onClick(bucket));
    if (showTick(i)) {
      const t = svg("text", { x: m.left + band * i + band / 2, y: height - 6, "text-anchor": "middle" }, root);
      t.textContent = shortDate(bucket, data.grain);
    }
  });
  container.replaceChildren(legend(series, colorFor), root);
}

// --------------------------------------------------------------------------- lines

export function lines(container, data, { colorFor, height = 230 } = {}) {
  const series = data.series.filter((s) => s.total > 0);
  if (!series.length) return empty(container);
  const n = data.buckets.length;
  const { width, root } = frame(container, height);
  const m = { left: 40, right: 12, top: 8, bottom: height - 22 };
  const max = niceMax(Math.max(...series.flatMap((s) => s.values)));
  yAxis(root, { ...m, max, width });
  const x = (i) => (n === 1 ? (m.left + width - m.right) / 2
    : m.left + ((width - m.left - m.right) * i) / (n - 1));
  const y = (v) => m.bottom - ((m.bottom - m.top) * v) / max;
  const showTick = xTicks(n, width - m.left);

  for (const s of series) {
    const d = s.values.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
    svg("path", { d, fill: "none", stroke: colorFor(s.name), "stroke-width": 2,
      "stroke-linejoin": "round", "stroke-linecap": "round", class: "mark" }, root);
  }
  data.buckets.forEach((b, i) => {
    if (!showTick(i)) return;
    const t = svg("text", { x: x(i), y: height - 6, "text-anchor": "middle" }, root);
    t.textContent = shortDate(b, data.grain);
  });
  const cross = svg("line", { y1: m.top, y2: m.bottom, class: "crosshair", visibility: "hidden" }, root);
  const dots = series.map((s) => svg("circle", { r: 4, fill: colorFor(s.name),
    stroke: "var(--surface-1)", "stroke-width": 2, visibility: "hidden" }, root));
  const hit = svg("rect", { x: m.left, y: m.top, width: width - m.left - m.right,
    height: m.bottom - m.top, class: "hit", tabindex: 0 }, root);
  hit.addEventListener("pointermove", (e) => {
    const box = root.getBoundingClientRect();
    const px = ((e.clientX - box.left) / box.width) * width;
    const i = Math.max(0, Math.min(n - 1, Math.round(((px - m.left) / (width - m.left - m.right)) * (n - 1))));
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i));
    cross.setAttribute("visibility", "visible");
    series.forEach((s, si) => { dots[si].setAttribute("cx", x(i)); dots[si].setAttribute("cy", y(s.values[i]));
      dots[si].setAttribute("visibility", "visible"); });
    const rows = series.map((s) => ({ name: s.name, value: s.values[i], color: colorFor(s.name) }))
      .sort((a, b) => b.value - a.value);
    showTip(e, shortDate(data.buckets[i], data.grain), rows);
  });
  hit.addEventListener("pointerleave", () => { hideTip(); cross.setAttribute("visibility", "hidden");
    dots.forEach((d) => d.setAttribute("visibility", "hidden")); });
  container.replaceChildren(legend(series, colorFor, "line"), root);
}

// --------------------------------------------------------------------------- horizontal bars

export function hbars(container, rows, { onClick, color = "var(--series-1)", labelWidth = 150,
  showDelta = true, colorFor } = {}) {
  if (!rows.length) return empty(container);
  const rowH = 24;
  const height = rows.length * rowH + 6;
  const { width, root } = frame(container, height);
  const deltaW = showDelta ? 56 : 0;
  const valueW = 44;
  const plot = width - labelWidth - valueW - deltaW - 8;
  const max = Math.max(...rows.map((r) => Math.max(r.n, r.prev ?? 0)), 1);
  rows.forEach((r, i) => {
    const y = i * rowH + 3;
    const g = svg("g", { class: onClick ? "clickable" : "" }, root);
    const label = svg("text", { x: labelWidth - 8, y: y + 15, "text-anchor": "end", class: "row-label" }, g);
    const text = r.label || pretty(r.value);
    label.textContent = text.length > 24 ? `${text.slice(0, 23)}…` : text;
    const w = Math.max(2, (plot * r.n) / max);
    svg("rect", { x: labelWidth, y: y + 4, width: w, height: rowH - 10, rx: 3,
      fill: colorFor ? colorFor(r.value) : color, class: "mark" }, g);
    if (showDelta && r.prev) {  // previous period as a tick on the same scale
      const px = labelWidth + (plot * r.prev) / max;
      svg("line", { x1: px, x2: px, y1: y + 1, y2: y + rowH - 3, stroke: "var(--text-primary)",
        "stroke-width": 2, "stroke-linecap": "round" }, g);
    }
    const v = svg("text", { x: labelWidth + w + 6, y: y + 15, class: "value-label" }, g);
    v.textContent = fmt(r.n);
    if (showDelta) {
      const d = svg("text", { x: width - 4, y: y + 15, "text-anchor": "end" }, g);
      const delta = r.n - (r.prev ?? 0);
      d.textContent = r.prev ? `${delta >= 0 ? "+" : ""}${fmt(delta)}` : "new";
      d.setAttribute("style", `fill: ${delta > 0 ? "var(--up)" : delta < 0 ? "var(--down)" : "var(--text-secondary)"}`);
    }
    const hit = svg("rect", { x: 0, y, width, height: rowH, class: "hit", tabindex: onClick ? 0 : -1 }, g);
    hit.addEventListener("pointermove", (e) => showTip(e, text, [
      { name: "this period", value: r.n, color: colorFor ? colorFor(r.value) : color },
      ...(showDelta ? [{ name: "previous period", value: r.prev ?? 0, color: "var(--text-primary)" }] : []),
    ]));
    hit.addEventListener("pointerleave", hideTip);
    if (onClick) {
      hit.addEventListener("click", () => onClick(r.value));
      hit.addEventListener("keydown", (e) => { if (e.key === "Enter") onClick(r.value); });
    }
  });
  const kids = [root];
  if (showDelta) {
    kids.unshift(el("div", { class: "legend" },
      el("span", {}, Object.assign(el("span", { class: "key" }), { style: `background:${color}` }), "this period"),
      el("span", {}, Object.assign(el("span", { class: "key line" }), { style: "background:var(--text-primary)" }),
        "previous period")));
  }
  container.replaceChildren(...kids);
}

// --------------------------------------------------------------------------- heatmap

export function heatmap(container, data, { onClick, maxRows = 14, maxCols = 12 } = {}) {
  const rows = data.rows.slice(0, maxRows), cols = data.cols.slice(0, maxCols);
  if (!rows.length || !cols.length) return empty(container);
  const lookup = new Map(data.cells.map((c) => [`${c.row}|${c.col}`, c.n]));
  const max = Math.max(...rows.flatMap((r) => cols.map((c) => lookup.get(`${r}|${c}`) || 0)), 1);
  const labelW = 130, headH = 92;
  const fullW = Math.max(280, container.clientWidth || 600);
  const cell = Math.max(18, Math.min(44, (fullW - labelW) / cols.length));
  const width = labelW + cell * cols.length, height = headH + cell * rows.length;
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img" });
  root.style.maxWidth = `${width}px`;
  cols.forEach((c, j) => {
    const t = svg("text", { transform: `translate(${labelW + cell * j + cell / 2 + 4},${headH - 6}) rotate(-50)` }, root);
    t.textContent = pretty(c);
  });
  rows.forEach((r, i) => {
    const t = svg("text", { x: labelW - 8, y: headH + cell * i + cell / 2 + 4, "text-anchor": "end",
      class: "row-label" }, root);
    t.textContent = pretty(r);
    cols.forEach((c, j) => {
      const n = lookup.get(`${r}|${c}`) || 0;
      const step = n === 0 ? 0 : 1 + Math.min(6, Math.floor((Math.sqrt(n / max)) * 6.99));
      const rect = svg("rect", { x: labelW + cell * j + 1, y: headH + cell * i + 1, width: cell - 2,
        height: cell - 2, rx: 3, fill: `var(--seq-${step})`, class: "mark clickable", tabindex: 0 }, root);
      rect.addEventListener("pointermove", (e) => showTip(e, `${pretty(r)} × ${pretty(c)}`,
        [{ name: "articles", value: n, color: "var(--seq-5)" }]));
      rect.addEventListener("pointerleave", hideTip);
      if (onClick) rect.addEventListener("click", () => onClick(r, c));
      if (n && cell >= 26) {
        const v = svg("text", { x: labelW + cell * j + cell / 2, y: headH + cell * i + cell / 2 + 4,
          "text-anchor": "middle" }, root);
        v.textContent = fmt(n);
        v.setAttribute("style", `fill: var(--seq-ink-${step}); pointer-events: none`);
      }
    });
  });
  container.replaceChildren(root);
}
