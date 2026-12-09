export const $ = (s) => document.querySelector(s);
export const e = (tag, text, cls) => {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
};
const glyphs = {
  mark: '<path d="m3 15 9-12 9 12-9-4z"/><path d="M3 19q3 3 6 0 3 3 6 0 3 3 6 0"/>',
  panel: '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16"/>',
  compose:
    '<path d="M13 5H6a2 2 0 0 0-2 2v11a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-7M10 14l1-4 7-7 3 3-7 7z"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
  activity: '<path d="M3 18V5M3 18h18M5 14l4-5 4 3 6-8"/>',
  book: '<path d="M3 5q5-2 9 1v14q-4-3-9-1zM21 5q-5-2-9 1v14q4-3 9-1z"/>',
  file: '<path d="M6 3h8l4 4v14H6zM14 3v5h4M9 12h6M9 16h6"/>',
  ship: '<path d="M5 13V7h14v6M9 7V4h6v3M3 14l9-3 9 3-3 5M3 20q3 2 6 0 3 2 6 0 3 2 6 0"/>',
  user: '<circle cx="12" cy="8" r="3.5"/><path d="M5 20v-2a7 7 0 0 1 14 0v2"/>',
  settings:
    '<path d="m10 3-.7 2.1-1.8 1L5.2 6 3.6 8.8l1.5 1.8v2.8l-1.5 1.8L5.2 18l2.3-.1 1.8 1L10 21h4l.7-2.1 1.8-1 2.3.1 1.6-2.8-1.5-1.8v-2.8l1.5-1.8L18.8 6l-2.3.1-1.8-1L14 3z"/><circle cx="12" cy="12" r="3"/>',
  sliders:
    '<path d="M4 7h7m4 0h5M4 17h2m4 0h10"/><circle cx="13" cy="7" r="2"/><circle cx="8" cy="17" r="2"/>',
  chevron: '<path d="m7 10 5 5 5-5"/>',
  "arrow-up": '<path d="M12 19V5m-6 6 6-6 6 6"/>',
  x: '<path d="m6 6 12 12m0-12L6 18"/>',
  check: '<path d="m4 12 5 5L20 6"/>',
  copy: '<rect x="8" y="8" width="12" height="13" rx="2"/><path d="M15 8V4H4v12h4"/>',
  edit: '<path d="m4 20 4-1 12-12-3-3L5 16z"/>',
  download: '<path d="M12 3v12m-5-5 5 5 5-5M4 17v4h16v-4"/>',
};
export function icon(name) {
  const slot = e("span");
  slot.innerHTML =
    '<svg aria-hidden="true" viewBox="0 0 24 24" class="icon ' +
    (name === "mark" ? "mark-icon" : "") +
    '">' +
    (glyphs[name] || "") +
    "</svg>";
  return slot.firstChild;
}
export function button(label, action, cls = "outline", glyph) {
  const b = e("button", null, cls);
  b.type = "button";
  if (glyph) b.append(icon(glyph));
  b.append(label);
  b.addEventListener("click", guard(action));
  return b;
}
export function guard(action) {
  return async (...args) => {
    try {
      await action(...args);
    } catch (err) {
      notify(err.message || String(err));
    }
  };
}
let noticeTimer;
export function notify(message) {
  const n = $("#toast");
  n.textContent = message;
  n.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => (n.hidden = true), 6500);
  if ($("#dialog").open) {
    let m = $("#dialog-body .response-note");
    if (!m) {
      m = e("p", null, "note response-note");
      m.setAttribute("role", "status");
      $("#dialog-body").append(m);
    }
    m.textContent = message;
  }
}
export function modal(title, ...nodes) {
  const d = $("#dialog");
  $("#dialog-title").textContent = title;
  $("#dialog-body").replaceChildren(...nodes);
  if (!d.open) d.showModal();
  return d;
}
export const close = () => $("#dialog").close();
export function field(name, node) {
  const l = e("label", null, "field");
  l.append(e("span", name), node);
  return l;
}
export function select(items, value) {
  const s = e("select");
  for (const item of items) {
    const [v, k] = Array.isArray(item) ? item : [item, item];
    s.append(new Option(k, v));
  }
  s.value = value ?? "";
  return s;
}
export function input(type, value) {
  const i = e("input");
  i.type = type;
  i.value = value ?? "";
  if (type === "number") i.step = "any";
  return i;
}
export function tag(txt, cls = "hint") {
  return e("p", txt, cls);
}
export function box(cls, ...nodes) {
  const d = e("div", null, cls);
  d.append(...nodes);
  return d;
}
export function details(title, ...nodes) {
  const d = e("details");
  d.append(e("summary", title), ...nodes);
  return d;
}
export function table(headers, rows) {
  const t = e("table"),
    h = e("thead"),
    tr = e("tr");
  for (const c of headers) tr.append(e("th", c));
  h.append(tr);
  t.append(h);
  const body = e("tbody");
  for (const row of rows) {
    const line = e("tr");
    for (const c of row) line.append(e("td", String(c ?? "—")));
    body.append(line);
  }
  t.append(body);
  return box("table-scroll", t);
}
export async function api(url, method = "GET", body) {
  const res = await fetch(url, {
    method,
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      "X-Maritime-Client": "workspace",
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    let msg = "요청을 처리하지 못했습니다 (" + res.status + ").";
    try {
      const j = await res.json();
      if (typeof j.detail === "string") msg = j.detail;
    } catch {}
    const error = new Error(msg);
    error.status = res.status;
    throw error;
  }
  return res.json();
}
export function scopeLabel(c, short = false) {
  if (!c?.start_time || !c.end_time) return "조회 기간 선택";
  const midnight = [c.start_time, c.end_time].every(
    (t) => t.slice(11) === "00:00:00",
  );
  return [c.start_time, c.end_time]
    .map((t) =>
      t.slice(0, short && midnight ? 10 : t.endsWith(":00") ? 16 : 19),
    )
    .join(" ~ ");
}
let chartLibrary;
function plotly() {
  if (!chartLibrary)
    chartLibrary = new Promise((resolve, reject) => {
      const s = e("script");
      s.src = "/plotly.js";
      s.onload = () => resolve(window.Plotly);
      s.onerror = () => {
        chartLibrary = null;
        reject(Error("로컬 차트 파일을 불러오지 못했습니다."));
      };
      document.head.append(s);
    });
  return chartLibrary;
}
const charts = new Map();
export function cleanupCharts() {
  for (const [target] of charts)
    if (!target.isConnected) {
      window.Plotly?.purge(target);
      charts.delete(target);
    }
}
export async function plot(target, fig) {
  const lib = await plotly();
  if (!target.isConnected) return;
  const css = getComputedStyle(document.documentElement),
    color = (k) => css.getPropertyValue(k).trim();
  const layout = {
    ...fig.layout,
    template: {},
    paper_bgcolor: color("--bg"),
    plot_bgcolor: color("--bg"),
    font: { color: color("--mid"), size: 12 },
    autosize: true,
  };
  for (const key of Object.keys(layout))
    if (/^[xy]axis\d*$/.test(key))
      layout[key] = {
        ...layout[key],
        gridcolor: color("--border"),
        linecolor: color("--border"),
        zerolinecolor: color("--border"),
        automargin: true,
      };
  const colors =
    document.documentElement.dataset.theme === "dark"
      ? ["#87d5b7", "#95b7f7", "#ecbd79"]
      : ["#24735a", "#416eaa", "#966721"];
  const data = fig.data.map((s, i) =>
    s.type === "scatter"
      ? { ...s, line: { ...s.line, color: colors[i % 3] } }
      : s.type === "bar"
        ? { ...s, marker: { ...s.marker, color: colors.slice(0, 2) } }
        : s,
  );
  charts.set(target, fig);
  await lib.react(target, data, layout, {
    responsive: true,
    displayModeBar: false,
    displaylogo: false,
  });
}
export function restyleCharts() {
  cleanupCharts();
  for (const [el, fig] of charts)
    if (el.offsetWidth) plot(el, fig).catch((err) => notify(err.message));
}
export function safeHtml(source) {
  const node = e("div");
  node.innerHTML = source;
  return node;
} // HTML escaped and formatted by local dashboard functions.
