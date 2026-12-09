import {
  $,
  e,
  icon,
  button,
  guard,
  notify,
  modal,
  close,
  field,
  input,
  select,
  tag,
  box,
  details,
  table,
  api,
  scopeLabel,
  plot,
  cleanupCharts,
  restyleCharts,
} from "./ui.js";
import { documentList, rich } from "./sources.js";
import {
  contextDialog,
  reportDialog,
  settings,
  overview,
  rules,
  reports,
} from "./panels.js";

const emptyScope = {
  ship_id: null,
  voyage_id: null,
  start_time: null,
  end_time: null,
};
const state = {
  ships: [],
  scope: { ...emptyScope },
  defaultScope: { ...emptyScope },
  threads: [],
  turns: [],
  library: {
    job: null,
    query: "",
    org: "전체",
    searching: false,
  },
  id: null,
  view: "chat",
  prefs: {},
  mode: "자동 분류",
  operator: "",
};
let revision = 0,
  pollTimer,
  libraryPollTimer,
  librarySeq = 0,
  libraryListener = null,
  leaving = [],
  sending = false,
  loaded = false,
  workRevision = 0;
const pages = {
  overview: ["운항 개요", overview],
  rules: ["규정 라이브러리", rules],
  reports: ["보고서 센터", reports],
  settings: ["설정", settings],
};
const key = (s) => "maritime." + state.operator + "." + s;
function read(k) {
  try {
    return localStorage.getItem(key(k));
  } catch {
    return null;
  }
}
function save(k, v) {
  try {
    v == null
      ? localStorage.removeItem(key(k))
      : localStorage.setItem(key(k), v);
  } catch {}
}
function uid() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}
const sameScope = (a, b) =>
  Object.keys(emptyScope).every((k) => (a?.[k] || null) === (b?.[k] || null));
const shipName = (c) =>
  state.ships.find((s) => s.ship_id === c?.ship_id)?.ship_name ||
  c?.ship_id ||
  "선박 선택";
const busy = (t) => t.state === "queued" || t.state === "running";
function applyPrefs() {
  const p = state.prefs,
    theme =
      p.theme === "system"
        ? matchMedia("(prefers-color-scheme: dark)").matches
          ? "dark"
          : "light"
        : p.theme;
  document.documentElement.dataset.theme = theme === "dim" ? "dark" : theme;
  document.documentElement.dataset.dim = String(theme === "dim");
  document.documentElement.dataset.text = p.text_size;
  try {
    localStorage.setItem("maritime.theme", p.theme);
  } catch {}
  restyleCharts();
}
async function pref(k, v) {
  state.prefs = await api("/api/preferences", "POST", { [k]: v });
  applyPrefs();
}
function goChat(id) {
  const hash = "#c/" + id;
  if (location.hash === hash) return loadRoute();
  location.hash = hash;
}
function goNew() {
  if (location.hash === "#new") return loadRoute();
  location.hash = "#new";
}
function sidebar() {
  document.querySelectorAll("a.navitem").forEach((a) => {
    a.classList.toggle("active", a.hash === "#" + state.view);
  });
  const recent = $("#recent");
  recent.replaceChildren();
  $("#select-history").disabled = state.threads.length === 0;
  if (!state.threads.length)
    recent.append(tag("저장된 대화가 없습니다.", "side-empty"));
  for (const t of state.threads) {
    const row = box(
        "history-row" +
          (t.id === state.id && state.view === "chat" ? " active" : ""),
      ),
      a = e("a", t.title);
    a.href = "#c/" + t.id;
    a.title = t.title;
    const rename = button("", () => renameThread(t), "icon-button", "edit");
    rename.title = "대화 이름 변경";
    rename.setAttribute("aria-label", t.title + " 이름 변경");
    row.append(a, rename);
    recent.append(row);
  }
}
function renameThread(t) {
  const name = input("text", t.title);
  name.maxLength = 100;
  const form = e("form", null, "stack"),
    ok = e("button", "저장", "primary");
  form.append(field("대화 이름", name), box("dialog-actions", ok));
  form.onsubmit = guard(async (ev) => {
    ev.preventDefault();
    await api("/api/threads/" + t.id, "PATCH", { title: name.value });
    await reloadList();
    close();
  });
  modal("대화 이름 변경", form);
  name.focus();
  name.select();
}
function historySearch() {
  const q = input("search", "");
  q.placeholder = "제목, 질문, 답변 검색";
  q.setAttribute("aria-label", "대화 내용 검색");
  const matches = box("stack");
  let version = 0,
    delay;
  const update = async () => {
    const current = ++version,
      query = q.value.trim();
    const items = query
      ? await api("/api/threads?q=" + encodeURIComponent(query))
      : state.threads;
    if (current !== version) return;
    matches.replaceChildren();
    for (const t of items)
      matches.append(
        button(
          t.title,
          () => {
            close();
            goChat(t.id);
          },
          "thread-link",
        ),
      );
    if (!matches.childElementCount)
      matches.append(tag("일치하는 대화가 없습니다."));
  };
  q.oninput = () => {
    clearTimeout(delay);
    ++version;
    delay = setTimeout(guard(update), 160);
  };
  update();
  modal("대화 검색", box("stack", q, matches));
  q.focus();
}

let historyChannel;
let listVersion = 0;
function selectThreads(chosen = new Set(), filter = "") {
  const query = input("search", filter);
  query.placeholder = "대화 제목 검색";
  query.setAttribute("aria-label", "삭제할 대화 검색");
  const list = box("history-choices");
  const count = tag("", "caption");
  count.setAttribute("aria-live", "polite");
  function visibleThreads() {
    const term = query.value.trim().toLocaleLowerCase();
    return state.threads.filter((t) =>
      t.title.toLocaleLowerCase().includes(term),
    );
  }
  const toggleAll = button("전체 선택", () => {
    const visible = visibleThreads();
    const allChosen =
      visible.length > 0 && visible.every((t) => chosen.has(t.id));
    for (const t of visible) {
      if (allChosen) chosen.delete(t.id);
      else chosen.add(t.id);
    }
    showMatches();
    updateCount();
  });
  const remove = button(
    "선택한 대화 삭제",
    () => confirmThreads(chosen, query.value),
    "danger",
  );
  function updateCount() {
    const visible = visibleThreads();
    const allChosen =
      visible.length > 0 && visible.every((t) => chosen.has(t.id));
    toggleAll.textContent = allChosen ? "선택 해제" : "전체 선택";
    toggleAll.disabled = visible.length === 0;
    count.textContent = chosen.size + "개 선택";
    remove.disabled = !chosen.size;
  }
  function showMatches() {
    list.replaceChildren();
    for (const t of visibleThreads()) {
      const check = input("checkbox");
      check.checked = chosen.has(t.id);
      check.onchange = () => {
        if (check.checked) chosen.add(t.id);
        else chosen.delete(t.id);
        updateCount();
      };
      const label = e("label", null, "history-choice");
      label.append(check, e("span", t.title));
      list.append(label);
    }
    if (!list.childElementCount) list.append(tag("일치하는 대화가 없습니다."));
    updateCount();
  }
  showMatches();
  query.oninput = showMatches;
  modal(
    "최근 대화 선택",
    box(
      "stack",
      query,
      list,
      box("inline", toggleAll, count),
      box("dialog-actions", button("취소", close), remove),
    ),
  );
  query.focus();
}
function confirmThreads(chosen, filter) {
  const threads = state.threads.filter((t) => chosen.has(t.id));
  if (!threads.length) return selectThreads();
  const titles = e("ul", null, "delete-titles");
  for (const t of threads) titles.append(e("li", t.title));
  const back = button("돌아가기", () => selectThreads(chosen, filter));
  const remove = button(
    "삭제",
    async () => {
      remove.disabled = true;
      back.disabled = true;
      try {
        const { deleted } = await api("/api/threads/delete", "POST", {
          ids: threads.map((t) => t.id),
        });
        if (remove.isConnected && $("#dialog").open) close();
        historyChannel?.postMessage(deleted);
        await forgetThreads(deleted);
        notify("대화 " + deleted.length + "개를 삭제했습니다.");
      } catch (err) {
        if (err.status !== 404) throw err;
        await reloadList();
        if (remove.isConnected && $("#dialog").open) {
          const remaining = new Set(
            state.threads.filter((t) => chosen.has(t.id)).map((t) => t.id),
          );
          selectThreads(remaining, filter);
          notify("대화 목록이 변경되었습니다. 남은 선택을 확인해 주세요.");
        }
      } finally {
        back.disabled = false;
        remove.disabled = false;
      }
    },
    "danger",
  );
  modal(
    "대화 " + threads.length + "개를 삭제할까요?",
    box(
      "stack",
      titles,
      tag(
        "선택한 대화의 질문과 답변, 작업 기록이 영구 삭제됩니다. 생성한 보고서 파일은 출력 폴더에 보관됩니다.",
      ),
      box("dialog-actions", back, remove),
    ),
  );
  back.focus();
}
async function forgetThreads(ids) {
  const removed = new Set(ids);
  ++listVersion;
  for (const id of removed) save("draft." + id, null);
  if (removed.has(read("last"))) save("last", null);
  if (retry && removed.has(retry.thread)) retry = null;
  state.threads = state.threads.filter((t) => !removed.has(t.id));
  sidebar();
  const hash = location.hash.slice(1);
  if (
    removed.has(state.id) ||
    (hash.startsWith("c/") && removed.has(hash.slice(2)))
  ) {
    save("draft-scope", JSON.stringify(state.scope));
    state.id = null;
    state.turns = [];
    $("#question").value = read("draft.new") || "";
    resize();
    if (state.view === "chat" || hash.startsWith("c/"))
      history.replaceState(null, "", "#new");
    await loadRoute();
  } else if (state.view === "reports") {
    await renderView();
  }
}
function contextBar() {
  $("#scope-ship").textContent = shipName(state.scope);
  $("#scope-period").textContent = scopeLabel(state.scope, true);
  $("#context").title =
    shipName(state.scope) + " · " + scopeLabel(state.scope) + " UTC";
}
async function changeScope(next) {
  if (state.id) {
    const res = await api("/api/threads/" + state.id, "PATCH", {
      scope: next,
      expected_scope: state.scope,
    });
    next = res.scope;
  } else {
    next = await api("/api/validate-scope", "POST", next);
    save("draft-scope", JSON.stringify(next));
  }
  state.scope = next;
  contextBar();
  await renderView();
}
async function reloadList() {
  const version = ++listVersion;
  const threads = await api("/api/threads");
  if (version !== listVersion) return;
  state.threads = threads;
  sidebar();
}
function controls() {
  $("#send").disabled =
    !loaded ||
    sending ||
    state.turns.some(busy) ||
    !$("#question").value.trim();
  $("#mode-label").textContent = state.mode;
}
function modeDialog() {
  const inner = box("stack");
  for (const m of ["자동 분류", "규정 검색", "운항 분석", "규정 + 운항"]) {
    const b = button(
      m,
      () => {
        state.mode = m;
        controls();
        close();
        $("#question").focus();
      },
      "option" + (m === state.mode ? " chosen" : ""),
    );
    if (m === state.mode) b.append(icon("check"));
    inner.append(b);
  }
  modal("처리 방식", inner);
}
const notices = {
  partial: "일부 항목 답변",
  sources_only: "원문 발췌",
  blocked: "근거 확인 필요",
  no_evidence: "직접 근거 없음",
};
function resultNodes(j) {
  if (busy(j)) {
    const p = e(
      "p",
      j.state === "queued"
        ? "작업을 기다리는 중…"
        : j.kind === "search"
          ? "규정 원문을 검색하는 중…"
          : "선박 업무를 처리하는 중…",
      "pending",
    );
    p.setAttribute("role", "status");
    return [p];
  }
  if (j.state !== "done")
    return [
      tag(
        (j.state === "interrupted"
          ? "서버 재시작으로 작업이 중단되었습니다. "
          : "") + j.status,
        "note warn",
      ),
    ];
  const nodes = [];
  // Older results saved the entire excerpt list inside the fallback answer.
  // Keep any operational briefing ahead of that list. The reader presents the sources once.
  let answer = j.answer;
  if (j.answer_state === "sources_only" && j.documents.length && answer)
    answer = answer.split("**검색된 규정 원문 발췌**", 1)[0].trim();
  if (answer) nodes.push(rich(answer, j));
  if (j.documents.length) nodes.push(...documentList(j));
  else if (j.kind === "search")
    nodes.push(
      tag(
        "선택한 조건에서 원문을 찾지 못했습니다. 검색어 또는 발행기관을 바꿔 보세요.",
        "note",
      ),
    );
  if (j.comparison?.rows?.length) {
    const c = j.comparison,
      chart = box("chart"),
      metric = select(
        c.rows.map((r, i) => [String(i), r[0]]),
        "0",
      );
    metric.setAttribute("aria-label", "비교 그래프 항목");
    const draw = () => {
      const [name, left, right, , unit] = c.rows[Number(metric.value)];
      const values = [left, right].map((v) => {
        const cleaned = String(v ?? "").replaceAll(",", "").trim();
        return /^-?\d+(?:\.\d+)?$/.test(cleaned) ? Number(cleaned) : null;
      });
      if (!chart.isConnected) return;
      return plot(chart, {
        data: [
          {
            type: "bar",
            x: [
              "조회 · " + c.primary.start_time.slice(0, 10),
              "비교 · " + c.other.start_time.slice(0, 10),
            ],
            y: values,
            width: 0.45,
            text: [left, right],
            textposition: "outside",
            cliponaxis: false,
          },
        ],
        layout: {
          height: 235,
          showlegend: false,
          margin: { l: 55, r: 12, t: 30, b: 45 },
          yaxis: { title: { text: unit }, rangemode: "tozero" },
        },
      });
    };
    metric.onchange = guard(draw);
    requestAnimationFrame(guard(draw));
    nodes.push(
      box("section-head", e("h3", "기간별 실적 비교"), metric),
      chart,
      tag(
        "조회 " +
          scopeLabel(c.primary, true) +
          " · 비교 " +
          scopeLabel(c.other, true),
      ),
      table(["항목", "조회 기간", "비교 기간", "차이", "단위"], c.rows),
    );
  }
  if (j.download) {
    const a = e("a", j.report_type + " · DOCX 다운로드", "doc-link");
    a.prepend(icon("download"));
    a.href = j.download;
    nodes.push(a);
  }
  if (j.table?.length)
    nodes.push(
      details(
        "도구 계산값 · 단위",
        table(["항목", "계산값", "단위 및 적용 범위"], j.table),
      ),
    );
  if (j.has_plot) {
    const area = box("chart"),
      det = details("분석 차트", area);
    let drawn = false;
    det.addEventListener(
      "toggle",
      guard(async () => {
        if (!det.open) return;
        if (!drawn) {
          drawn = true;
          try {
            await plot(area, await api("/api/jobs/" + j.id + "/chart"));
          } catch (err) {
            drawn = false;
            throw err;
          }
        } else restyleCharts();
      }),
    );
    nodes.push(det);
  }
  const trace = [...j.trace, ...j.warnings];
  if (j.profile_id) trace.push("계산 설정 " + j.profile_id.slice(0, 12));
  if (trace.length)
    nodes.push(details("실행 단계와 자료 상태", ...trace.map((s) => tag(s))));
  return nodes;
}
function renderChat({ bottom = false } = {}) {
  const messages = $("#messages"),
    near =
      messages.scrollHeight - messages.scrollTop - messages.clientHeight < 100,
    scroll = messages.scrollTop;
  $("#chat").classList.toggle("empty", !state.turns.length);
  const container = $("#turns");
  // Completed messages stay mounted, preserving expanded tables and source controls during polling.
  const existing = new Map(
    [...container.children].map((n) => [n.dataset.id, n]),
  );
  for (const j of state.turns) {
    const old = existing.get(j.id);
    existing.delete(j.id);
    if (old?.dataset.state === j.state) continue;
    const article = e("article", null, "turn");
    article.dataset.id = j.id;
    article.dataset.state = j.state;
    const meta = box(
      "msg-info",
      box("msg-logo", icon("mark")),
      e("b", "MaritimeOps"),
      e(
        "span",
        (j.ship_name || shipName(j.scope)) + " · " + scopeLabel(j.scope, true),
      ),
    );
    if (notices[j.answer_state])
      meta.append(e("span", notices[j.answer_state]));
    const assistant = box("assistant-msg", meta, ...resultNodes(j));
    if (j.kind === "copilot" && j.state === "done") {
      const actions = box("sub-actions");
      if (j.answer)
        actions.append(
          button(
            "복사",
            async () => {
              if (navigator.clipboard)
                await navigator.clipboard.writeText(j.answer);
              else {
                const t = e("textarea");
                t.value = j.answer;
                document.body.append(t);
                t.select();
                const ok = document.execCommand("copy");
                t.remove();
                if (!ok)
                  throw Error("이 브라우저에서 복사를 지원하지 않습니다.");
              }
              notify("답변을 복사했습니다.");
            },
            "quiet",
            "copy",
          ),
        );
      if (j.scope.ship_id && j.scope.start_time && j.scope.end_time)
        actions.append(
          button(
            "보고서에 담기",
            () => reportDialog(app, "", null, j.id, j.scope),
            "quiet",
            "file",
          ),
        );
      assistant.append(actions);
    }
    article.append(e("div", j.query, "bubble"), assistant);
    if (old) old.replaceWith(article);
    else container.append(article);
  }
  for (const node of existing.values()) node.remove();
  cleanupCharts();
  if (bottom || near) messages.scrollTop = messages.scrollHeight;
  else messages.scrollTop = scroll;
  controls();
}
async function renderView(options = {}) {
  const version = ++workRevision;
  for (const off of leaving) off();
  leaving = [];
  const chat = state.view === "chat";
  $("#chat").hidden = !chat;
  $("#work-page").hidden = chat;
  $("#view-name").textContent = chat ? "업무 코파일럿" : pages[state.view][0];
  sidebar();
  contextBar();
  if (chat) {
    $("#work-page").replaceChildren();
    renderChat(options);
    return;
  }
  const page = e("div");
  $("#work-page").replaceChildren(page);
  cleanupCharts();
  try {
    await pages[state.view][1](page, app);
  } catch (err) {
    if (version === workRevision) page.append(tag(err.message, "note warn"));
  }
}
function remember() {
  if (state.id) save("last", state.id);
  else save("last", null);
}
async function loadRoute() {
  const seq = ++revision;
  clearTimeout(pollTimer);
  document.body.classList.remove("mobile-side");
  if ($("#dialog").open) close();
  const hash = location.hash.slice(1),
    isChat = hash.startsWith("c/");
  const next = isChat
    ? hash.slice(2)
    : hash === "new"
      ? null
      : state.id || (!hash && !state.prefs.restore_last ? null : read("last"));
  if ((next || null) !== state.id) {
    save("draft." + (state.id || "new"), $("#question").value || null);
    $("#question").value = read("draft." + (next || "new")) || "";
    resize();
  }
  state.view = pages[hash] ? hash : "chat";
  if (next) {
    try {
      const t = await api("/api/threads/" + encodeURIComponent(next));
      if (seq !== revision) return;
      state.id = t.id;
      state.scope = t.scope;
      state.turns = t.turns;
      remember();
    } catch (err) {
      if (seq !== revision) return;
      notify(err.message);
      if (err.status === 404) {
        save("draft." + next, null);
        if (isChat) history.replaceState(null, "", "#new");
        $("#question").value = read("draft.new") || "";
        resize();
        await reloadList();
        if (seq !== revision) return;
      }
      state.id = null;
      state.turns = [];
      state.scope = { ...state.defaultScope };
      remember();
    }
  } else {
    let draft = null;
    try {
      draft = JSON.parse(read("draft-scope"));
    } catch {}
    if (hash === "new" && state.id) {
      draft = { ...state.scope };
      save("draft-scope", JSON.stringify(draft));
    }
    state.id = null;
    state.turns = [];
    state.scope =
      draft && state.ships.some((s) => s.ship_id === draft.ship_id)
        ? draft
        : { ...state.defaultScope };
    remember();
    if (hash === "new") state.mode = "자동 분류";
  }
  await renderView({ bottom: true });
  if (seq === revision) watch();
}
function watch() {
  clearTimeout(pollTimer);
  const tid = state.id,
    seq = revision;
  const pending = state.turns.find(busy);
  if (!pending) return;
  pollTimer = setTimeout(async () => {
    try {
      const updated = await api("/api/jobs/" + pending.id);
      if (tid !== state.id || seq !== revision) return;
      state.turns = state.turns.map((t) => (t.id === updated.id ? updated : t));
      if (!busy(updated)) {
        await reloadList();
        if (tid !== state.id || seq !== revision) return;
        if (state.view === "chat") renderChat();
        else if (state.view === "reports") await renderView();
      } else if (state.view === "chat" && updated.state !== pending.state)
        renderChat();
    } catch (err) {
      if (seq === revision) notify(err.message);
    }
    if (tid === state.id && seq === revision) watch();
  }, 1100);
}
function notifyLibrary() {
  if (typeof libraryListener === "function") libraryListener();
}
function watchLibrary(seq = librarySeq) {
  clearTimeout(libraryPollTimer);
  const current = state.library.job;
  if (!current || !busy(current) || seq !== librarySeq) return;
  libraryPollTimer = setTimeout(async () => {
    try {
      const updated = await api(
        "/api/jobs/" + encodeURIComponent(current.id),
      );
      if (seq !== librarySeq || state.library.job?.id !== current.id) return;
      state.library.job = updated;
      notifyLibrary();
    } catch (err) {
      if (seq !== librarySeq) return;
      if (err.status === 404) {
        save("library.job", null);
        state.library.job = null;
        notifyLibrary();
        return;
      }
      notify(err.message);
    }
    if (
      seq === librarySeq &&
      state.library.job?.id === current.id &&
      busy(state.library.job)
    )
      watchLibrary(seq);
  }, 900);
}
async function searchLibrary(query, org = "전체") {
  const q = String(query || "").trim();
  if (!q) return;
  if (
    state.library.searching ||
    (state.library.job && busy(state.library.job))
  )
    throw Error("규정 검색이 끝난 뒤 다시 검색해 주세요.");
  const seq = ++librarySeq;
  clearTimeout(libraryPollTimer);
  state.library.searching = true;
  state.library.query = q;
  state.library.org = org || "전체";
  notifyLibrary();
  try {
    const scope = { ...state.scope };
    const data = await api("/api/library/search", "POST", {
      query: q,
      org: state.library.org,
      top_k: 15,
      scope,
    });
    if (seq !== librarySeq) return;
    save("library.job", data.id);
    state.library.job = {
      id: data.id,
      kind: "search",
      state: "queued",
      status: "대기",
      query: q,
      org: state.library.org,
      scope: data.scope || scope,
      ship_name: shipName(data.scope || scope),
      answer: "",
      hits: [],
      documents: [],
      cited: [],
      sent: [],
      warnings: [],
      trace: [],
      table: [],
    };
    notifyLibrary();
    try {
      const job = await api("/api/jobs/" + encodeURIComponent(data.id));
      if (seq !== librarySeq) return;
      state.library.job = job;
      notifyLibrary();
    } catch {}
    watchLibrary(seq);
  } finally {
    if (seq === librarySeq) {
      state.library.searching = false;
      notifyLibrary();
    }
  }
}
async function restoreLibrary() {
  const saved = read("library.job");
  if (!saved) return;
  const seq = ++librarySeq;
  try {
    const job = await api("/api/jobs/" + encodeURIComponent(saved));
    if (seq !== librarySeq) return;
    if (job.kind !== "search") {
      save("library.job", null);
      return;
    }
    state.library.job = job;
    state.library.query = job.query || "";
    state.library.org = job.org || "전체";
    notifyLibrary();
    if (busy(job)) watchLibrary(seq);
  } catch (err) {
    if (err.status === 404) save("library.job", null);
  }
}
let retry = null;
async function send(query, options = {}) {
  if (sending) throw Error("요청을 보내는 중입니다.");
  if (state.turns.some(busy))
    throw Error("이 대화의 작업이 끝나면 다음 요청을 보낼 수 있습니다.");
  const seq = revision,
    wantedView = state.view,
    scope = { ...state.scope };
  sending = true;
  controls();
  try {
    const sig = JSON.stringify([state.id, scope, query, options, state.mode]);
    if (!retry || retry.sig !== sig)
      retry = { sig, token: uid(), thread: state.id || uid() };
    const ticket = retry;
    const tid = ticket.thread;
    if (!state.id) await api("/api/threads", "POST", { id: tid, scope });
    const data = await api("/api/threads/" + tid + "/turns", "POST", {
      query,
      mode: state.mode,
      scope,
      token: ticket.token,
      ...options,
    });
    if (seq !== revision) {
      await reloadList();
      return;
    }
    const fromNew = !state.id;
    state.id = tid;
    remember();
    if (fromNew && wantedView === "chat")
      history.replaceState(null, "", "#c/" + tid);
    if (data.review) {
      retry = null;
      await reloadList();
      reportDialog(app, query, data.report_type, data.source_turn, data.scope);
      return;
    }
    retry = null;
    if (wantedView === "chat") {
      $("#question").value = "";
      save("draft." + tid, null);
      save("draft.new", null);
      resize();
    }
    const t = await api("/api/threads/" + tid);
    if (seq !== revision) return;
    state.scope = t.scope;
    state.turns = t.turns;
    await reloadList();
    if (seq !== revision) return;
    await renderView({ bottom: true });
    watch();
  } finally {
    sending = false;
    controls();
  }
}
function resize() {
  const q = $("#question");
  q.style.height = "auto";
  q.style.height = Math.min(180, q.scrollHeight) + "px";
  controls();
}
async function generateReport(reportType, specificScope = null) {
  const scope = { ...(specificScope || state.scope) };
  return api("/api/reports/generate", "POST", {
    report_type: reportType,
    review_ack: true,
    scope,
  });
}
const app = {
  state,
  send,
  generateReport,
  searchLibrary,
  onLibraryUpdate: (fn) => {
    libraryListener = fn;
  },
  changeScope,
  goChat,
  shipName,
  sameScope,
  refresh: renderView,
  pref,
  resultNodes,
  onLeave: (f) => leaving.push(f),
};
function toggleSide(open) {
  if (matchMedia("(max-width:760px)").matches)
    document.body.classList.toggle("mobile-side", open);
  else {
    document.body.classList.toggle("fold", !open);
    save("side", open ? "open" : "closed");
  }
  setTimeout(restyleCharts, 30);
}
for (const n of document.querySelectorAll("[data-icon]"))
  n.append(icon(n.dataset.icon));
$("#dismiss").onclick = close;
$("#dialog").addEventListener("click", (ev) => {
  if (ev.target === $("#dialog")) {
    const r = $("#dialog").getBoundingClientRect();
    if (
      ev.clientX < r.left ||
      ev.clientX > r.right ||
      ev.clientY < r.top ||
      ev.clientY > r.bottom
    )
      close();
  }
});
$("#new-chat").onclick = goNew;
$("#search-chats").onclick = historySearch;
$("#select-history").onclick = () => selectThreads();
$("#mode-button").onclick = modeDialog;
$("#context").onclick = guard(() => contextDialog(app));
$("#open-side").onclick = () => toggleSide(true);
$("#close-side").onclick = $("#scrim").onclick = () => toggleSide(false);
$("#question").oninput = () => {
  resize();
  save("draft." + (state.id || "new"), $("#question").value || null);
};
$("#question").addEventListener("keydown", (ev) => {
  if (ev.key !== "Enter" || ev.isComposing || ev.keyCode === 229 || ev.shiftKey)
    return;
  if (state.prefs.send_key === "modified" && !(ev.ctrlKey || ev.metaKey))
    return;
  ev.preventDefault();
  if (!$("#send").disabled) $("#compose").requestSubmit();
});
$("#compose").addEventListener(
  "submit",
  guard(async (ev) => {
    ev.preventDefault();
    const q = $("#question").value.trim();
    if (q) await send(q);
  }),
);
for (const b of document.querySelectorAll("[data-prompt]"))
  b.onclick = () => {
    $("#question").value = b.dataset.prompt;
    resize();
    $("#question").focus();
  };
$("[data-action=report]").onclick = () => reportDialog(app);
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
  if (state.prefs.theme === "system") applyPrefs();
});
window.addEventListener("hashchange", guard(loadRoute));
async function start() {
  const info = await api("/api/bootstrap");
  state.ships = info.ships;
  state.defaultScope = info.scope;
  state.prefs = info.prefs;
  state.operator = info.operator;
  if ("BroadcastChannel" in window) {
    historyChannel = new BroadcastChannel(key("history"));
    historyChannel.onmessage = guard((event) => {
      if (
        Array.isArray(event.data) &&
        event.data.every((id) => typeof id === "string")
      )
        return forgetThreads(event.data);
    });
  }
  state.threads = info.threads;
  $("#operator").textContent = info.operator;
  applyPrefs();
  if (read("side") === "closed") document.body.classList.add("fold");
  $("#question").value = read("draft.new") || "";
  loaded = true;
  restoreLibrary();
  await loadRoute();
  if (info.notice) notify(info.notice);
  controls();
}
start().catch((err) => {
  notify(err.message);
  $("#welcome h1").textContent = "업무 공간을 열 수 없습니다";
  $("#suggestions").replaceChildren(
    button("다시 연결", () => location.reload()),
  );
});
