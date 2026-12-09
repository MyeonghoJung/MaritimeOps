import {
  $,
  e,
  button,
  guard,
  modal,
  close,
  field,
  select,
  input,
  tag,
  box,
  table,
  api,
  notify,
  scopeLabel,
  safeHtml,
  plot,
  details,
} from "./ui.js";

export async function contextDialog(app) {
  const state = app.state;
  const ship = select(
    [["", "선박 선택"], ...state.ships.map((s) => [s.ship_id, s.ship_name])],
    state.scope.ship_id,
  );
  const voyage = select([["", "항차 전체"]], ""),
    preset = select([["", "직접 지정"]], "");
  const a = input("datetime-local", ""),
    b = input("datetime-local", "");
  a.step = b.step = "1";
  let options,
    version = 0;
  const setRange = (x, y) => {
    a.value = (x || "").trim().replace(" ", "T").slice(0, 19);
    b.value = (y || "").trim().replace(" ", "T").slice(0, 19);
  };
  const basisHint = tag(
    "FuelCast는 공개 원본에 부여한 표시용 날짜를 사용합니다.",
  );
  function updateBasisHint() {
    const chosen = state.ships.find((s) => s.ship_id === ship.value);
    basisHint.textContent =
      chosen && chosen.time_basis !== "DISPLAY_OFFSET"
        ? "운영 DB 선박은 UTC 기준 계측 시각으로 기간을 조회합니다."
        : "FuelCast는 공개 원본에 부여한 표시용 날짜를 사용합니다.";
  }
  async function changeShip(initial = false) {
    const current = ++version;
    options = null;
    updateBasisHint();
    voyage.replaceChildren(new Option("항차 전체", ""));
    preset.replaceChildren(new Option("직접 지정", ""));
    setRange("", "");
    if (!ship.value) return;
    const info = await api("/api/ships/" + encodeURIComponent(ship.value));
    if (current !== version) return;
    options = info;
    for (const v of info.voyages)
      voyage.append(
        new Option(
          v.voyage_id +
            " · " +
            (v.departure_port || "") +
            " → " +
            (v.arrival_port || ""),
          v.voyage_id,
        ),
      );
    for (const k of Object.keys(info.presets)) preset.append(new Option(k, k));
    if (initial && state.scope.ship_id === ship.value) {
      voyage.value = state.scope.voyage_id || "";
      setRange(state.scope.start_time, state.scope.end_time);
    } else {
      preset.value = info.default;
      setRange(...info.presets[info.default]);
    }
  }
  ship.onchange = guard(() => changeShip());
  voyage.onchange = () => {
    const v = options?.voyages.find((x) => x.voyage_id === voyage.value);
    if (v) {
      preset.value = "";
      setRange(
        v.departure_time,
        v.arrival_time || options.presets["원본 전체 기록"][1],
      );
    } else if (options) {
      preset.value = options.default;
      setRange(...options.presets[options.default]);
    }
  };
  preset.onchange = () => {
    if (preset.value && options) {
      voyage.value = "";
      setRange(...options.presets[preset.value]);
    }
  };
  a.oninput = b.oninput = () => (preset.value = "");
  const apply = button(
    "적용",
    async () => {
      if (!ship.value || !a.value || !b.value)
        throw Error("선박과 시작·종료 시각을 입력해 주세요.");
      if (a.value >= b.value)
        throw Error("종료 시각은 시작 시각보다 뒤여야 합니다.");
      function utc(v) {
        return v.replace("T", " ") + (v.length === 16 ? ":00" : "");
      }
      await app.changeScope({
        ship_id: ship.value,
        voyage_id: voyage.value || null,
        start_time: utc(a.value),
        end_time: utc(b.value),
      });
      close();
    },
    "primary",
  );
  modal(
    "선박과 조회 기간",
    box(
      "stack",
      field("선박", ship),
      box("form-grid", field("항차", voyage), field("조회 범위", preset)),
      field("시작 · UTC", a),
      field("종료 · UTC", b),
      basisHint,
      box("dialog-actions", apply),
    ),
  );
  await changeShip(true);
}

function availableReportTypes(app, scope) {
  const chosen = app.state.ships.find((s) => s.ship_id === scope?.ship_id);
  return chosen && chosen.time_basis !== "DISPLAY_OFFSET"
    ? ["정오보고서 초안", "EU MRV 항차 초안"]
    : ["공개 운항자료 분석", "정오보고서 초안", "EU MRV 항차 초안"];
}

export function reportDialog(
  app,
  query = "",
  template = null,
  source = null,
  specificScope = null,
  options = {},
) {
  const { standalone = false, onCreated = null } = options;
  const scope = specificScope || app.state.scope;
  const templates = availableReportTypes(app, scope);
  const defaultTemplate =
    template && templates.includes(template) ? template : templates[0];
  const selected = select(templates, defaultTemplate);
  const ack = input("checkbox", ""),
    ackLabel = e("label");
  ackLabel.append(ack, " 선박·기간을 확인했으며 검토용 초안으로 생성합니다.");
  const submit = button(
    "DOCX 초안 생성",
    async () => {
      submit.disabled = true;
      try {
        if (standalone) {
          await app.generateReport(selected.value, scope);
          close();
          notify(selected.value + " 초안 생성을 시작했습니다.");
          if (typeof onCreated === "function") await onCreated();
        } else {
          await app.send(query || selected.value + " 생성", {
            kind: "report",
            review_ack: true,
            report_type: selected.value,
            source_turn: source,
          });
          close();
        }
      } catch (err) {
        submit.disabled = false;
        throw err;
      }
    },
    "primary",
  );
  submit.disabled = true;
  ack.onchange = () => (submit.disabled = !ack.checked);
  modal(
    "보고서 초안 작성",
    box(
      "stack",
      tag(app.shipName(scope) + " · " + scopeLabel(scope) + " UTC", "note"),
      field("서식", selected),
      ...(source
        ? [
            tag(
              "선택한 답변과 인용 근거, 기간 비교표가 초안에 함께 들어갑니다.",
            ),
          ]
        : standalone
          ? [
              tag(
                "보고서 센터에서 바로 생성하며, 대화 목록에는 기록되지 않습니다.",
              ),
            ]
          : []),
      ackLabel,
      box("dialog-actions", submit),
    ),
  );
}

export async function profileDialog(app) {
  const scope = { ...app.state.scope },
    initial = await api("/api/profile", "POST", scope);
  const isStandard = initial.adapter === "standard";
  const p = initial.profile,
    x = initial.extra,
    fields = {};
  const specs = isStandard
    ? [
        ["eexi_attained", "달성 EEXI"],
        ["eexi_required", "요구 EEXI"],
        ["eexi_source_ref", "EEXI 기술파일 출처", "text"],
      ]
    : [
        [
          "reference_year",
          "CII·ETS 비교 연도",
          Array.from({ length: 8 }, (_, i) => String(2023 + i)),
        ],
        ["gt", "총톤수 · GT"],
        ["cf_dm", "DM 배출계수"],
        ["cf_rm180", "RM 180 배출계수"],
        ["cf_rm380", "RM 380 배출계수"],
        [
          "ets_scope_fraction",
          "ETS 항로 비율",
          [
            ["0", "0%"],
            ["0.5", "50%"],
            ["1", "100%"],
          ],
        ],
        ["eua_price_eur", "EUA 단가 · EUR"],
        ["eexi_attained", "달성 EEXI"],
        ["eexi_required", "요구 EEXI"],
        ["eexi_source_ref", "EEXI 기술파일 출처", "text"],
      ];
  const period = isStandard
    ? [
        ["transport_work", "수송작업량"],
        ["transport_unit", "수송 단위", ["t·nm", "passenger·nm"]],
        ["source_ref", "수송작업량 자료 출처", "text"],
      ]
    : [
        ["transport_work", "수송작업량"],
        ["transport_unit", "수송 단위", ["passenger·nm", "t·nm"]],
        ["ch4_mt", "CH₄ 질량 · t"],
        ["n2o_mt", "N₂O 질량 · t"],
        ["departure_port", "출항항", "text"],
        ["arrival_port", "입항항", "text"],
        ["source_ref", "추가 자료 출처", "text"],
      ];
  const defaultUnit = isStandard ? "t·nm" : "passenger·nm";
  function group(list, values) {
    return box(
      "form-grid",
      ...list.map(([k, label, kind]) => {
        const v = values[k] ?? (k === "transport_unit" ? defaultUnit : "");
        fields[k] = Array.isArray(kind)
          ? select(kind, String(v))
          : input(kind || "number", v);
        return field(label, fields[k]);
      }),
    );
  }
  function values(list) {
    return Object.fromEntries(
      list.map(([k, , kind]) => [
        k,
        kind === "text" || k === "transport_unit"
          ? fields[k].value
          : fields[k].value === ""
            ? null
            : Number(fields[k].value),
      ]),
    );
  }
  const save = button(
    "계산 기준 저장",
    async () => {
      await api("/api/profile", "PUT", {
        scope,
        id: initial.id,
        profile: values(specs),
        extra: values(period),
      });
      close();
      notify("계산 기준을 저장했습니다.");
      await app.refresh();
    },
    "primary",
  );
  modal(
    "계산 기준",
    box(
      "stack",
      tag(app.shipName(scope) + " · " + scopeLabel(scope) + " UTC", "note"),
      group(specs, p),
      e("h3", "선택 기간의 추가 자료"),
      group(period, x),
      box("dialog-actions", save),
    ),
  );
}

function setting(name, explain, ctrl) {
  return box(
    "row-setting",
    box("", e("strong", name), ...(explain ? [tag(explain)] : [])),
    ctrl,
  );
}
function fresh(page) {
  return page.isConnected;
}
export function settings(page, app) {
  const p = app.state.prefs;
  const option = (key, list) => {
    const node = select(list, String(p[key]));
    node.setAttribute("aria-label", list === themes ? "테마" : key);
    node.onchange = guard(async () => {
      const v =
        typeof p[key] === "boolean" ? node.value === "true" : node.value;
      try {
        await app.pref(key, v);
      } catch (err) {
        node.value = String(app.state.prefs[key]);
        throw err;
      }
    });
    return node;
  };
  const themes = [
    ["system", "시스템 설정"],
    ["light", "라이트"],
    ["dark", "다크"],
    ["dim", "야간 저휘도"],
  ];
  page.append(
    e("h1", "설정"),
    e("h2", "화면과 대화"),
    setting(
      "테마",
      "기기 설정을 따르거나 직접 선택하세요.",
      option("theme", themes),
    ),
    setting(
      "답변 글자 크기",
      "",
      option("text_size", [
        ["standard", "기본"],
        ["large", "크게"],
      ]),
    ),
    setting(
      "메시지 전송 키",
      "한글 입력을 마친 뒤 전송합니다.",
      option("send_key", [
        ["enter", "Enter"],
        ["modified", "Ctrl / ⌘ + Enter"],
      ]),
    ),
    setting(
      "시작 화면",
      "",
      option("restore_last", [
        ["true", "마지막 대화 이어보기"],
        ["false", "새 대화로 시작"],
      ]),
    ),
    e("h2", "운항 개요"),
    setting(
      "기본 차트 간격",
      "",
      option("interval", ["자동", "5분", "1시간", "1일"]),
    ),
    setting(
      "자동 새로고침",
      "운항 개요를 보는 동안 30초마다 갱신합니다.",
      option("auto_refresh", [
        ["true", "사용"],
        ["false", "사용 안 함"],
      ]),
    ),
    setting(
      "운항 계산 기준",
      "연료 계수, 비교 연도, EEOI·EEXI 추가 자료",
      button("열기", () => profileDialog(app)),
    ),
    e("h2", "시스템 연결"),
  );
  const health = box("");
  const check = async () => {
    const info = await api("/api/diagnostics");
    if (fresh(page)) health.replaceChildren(safeHtml(info.html));
  };
  const reloadShips = async () => {
    const data = await api("/api/bootstrap");
    app.state.ships = data.ships;
    app.state.defaultScope = data.scope;
    await app.refresh();
    notify(data.notice || "선박 목록을 갱신했습니다.");
  };
  page.append(
    box(
      "controls",
      button("연결 상태 확인", check),
      button("선박 목록 갱신", reloadShips),
    ),
    health,
  );
}

export async function overview(page, app) {
  const scope = { ...app.state.scope },
    iv = select(["자동", "5분", "1시간", "1일"], app.state.prefs.interval);
  iv.setAttribute("aria-label", "차트 간격");
  const results = box(""),
    reload = button("새로고침", load),
    csv = button("CSV 내보내기", download),
    status = tag("", "caption");
  let busy = false,
    rev = 0;
  page.append(
    e("h1", "운항 개요"),
    box(
      "controls",
      field("차트 간격", iv),
      reload,
      csv,
      button("계산 기준", () => profileDialog(app)),
    ),
    status,
    results,
  );
  async function download() {
    csv.disabled = true;
    try {
      const res = await fetch("/api/csv", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Maritime-Client": "workspace",
        },
        body: JSON.stringify(scope),
      });
      if (!res.ok)
        throw Error((await res.json()).detail || "CSV 생성에 실패했습니다.");
      const url = URL.createObjectURL(await res.blob()),
        a = e("a");
      a.href = url;
      a.download =
        "MaritimeOps_" +
        scope.start_time.slice(0, 10) +
        "_" +
        scope.end_time.slice(0, 10) +
        ".csv";
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
    } finally {
      csv.disabled = false;
    }
  }
  async function load() {
    if (!scope.ship_id) {
      status.textContent = "상단에서 선박과 조회 기간을 선택해 주세요.";
      return;
    }
    busy = true;
    const sequence = ++rev;
    reload.disabled = true;
    status.textContent = "선택 기간의 운항 기록을 불러오는 중…";
    try {
      const data = await api(
        "/api/dashboard?interval=" + encodeURIComponent(iv.value),
        "POST",
        scope,
      );
      if (sequence !== rev || !fresh(page)) return;
      const chart = box("chart");
      results.replaceChildren(
        safeHtml(data.summary),
        e("h2", "선택 기간 운항 추세"),
        chart,
        tag(data.caption),
        safeHtml(data.notice),
        details("마지막 계측값", safeHtml(data.metrics)),
        ...(data.daily
          ? [details("일별 운항 실적", safeHtml(data.daily))]
          : []),
      );
      await plot(chart, data.figure);
      status.textContent = "";
    } catch (err) {
      if (fresh(page)) status.textContent = err.message;
    } finally {
      if (sequence === rev) {
        busy = false;
        reload.disabled = false;
      }
    }
  }
  iv.onchange = guard(load);
  if (app.state.prefs.auto_refresh) {
    const timer = setInterval(() => {
      if (!fresh(page)) clearInterval(timer);
      else if (!busy && !document.hidden) load();
    }, 30000);
    app.onLeave(() => clearInterval(timer));
  }
  await load();
}

export function rules(page, app) {
  const lib = app.state.library;
  const inputBox = input("search", lib.query || "");
  inputBox.placeholder = "설비명, 규정 또는 조항 검색";
  inputBox.setAttribute("aria-label", "규정 검색어");
  inputBox.classList.add("grow");
  const org = select(
    ["전체", "KR", "IMO", "DNV", "ABS", "LR"],
    lib.org || "전체",
  );
  org.setAttribute("aria-label", "발행기관");
  const form = e("form", null, "controls"),
    go = e("button", "원문 검색", "primary");
  go.type = "submit";
  form.append(org, inputBox, go);
  const results = box("");

  inputBox.oninput = () => {
    lib.query = inputBox.value;
  };
  org.onchange = () => {
    lib.org = org.value;
  };

  function renderResults() {
    if (!fresh(page)) return;
    const job = lib.job;
    const active =
      lib.searching ||
      (job && (job.state === "queued" || job.state === "running"));
    go.disabled = Boolean(active);
    if (!inputBox.value && lib.query && document.activeElement !== inputBox)
      inputBox.value = lib.query;
    if (job) {
      const meta = [
        job.org && job.org !== "전체" ? "발행기관 " + job.org : "전체 기관",
        job.ship_name || "",
      ]
        .filter(Boolean)
        .join(" · ");
      results.replaceChildren(
        e("h2", "검색 결과"),
        tag("검색어: " + job.query + " · " + meta, "caption"),
        ...app.resultNodes(job),
      );
    } else if (lib.searching) {
      const p = e("p", "규정 원문을 검색하는 중…", "pending");
      p.setAttribute("role", "status");
      results.replaceChildren(p);
    } else {
      results.replaceChildren(
        tag(
          "발행기관을 선택하거나 전체 규정에서 자연어로 원문을 찾을 수 있습니다. 검색 기록은 대화 목록에 남지 않습니다.",
        ),
      );
    }
  }

  form.onsubmit = guard(async (ev) => {
    ev.preventDefault();
    const q = inputBox.value.trim();
    if (!q) return;
    await app.searchLibrary(q, org.value);
  });

  page.append(e("h1", "규정 라이브러리"), form, results);
  app.onLibraryUpdate(renderResults);
  app.onLeave(() => app.onLibraryUpdate(null));
  renderResults();
}
function reportRowLabel(r) {
  return [
    r.title,
    r.ship_name,
    r.period || r.date.slice(0, 10),
    r.state,
  ]
    .filter(Boolean)
    .join(" · ");
}

function selectReportsDialog(rows, onDeleted, chosen = new Set(), filter = "") {
  const query = input("search", filter);
  query.placeholder = "보고서 제목, 선박명, 날짜 검색";
  query.setAttribute("aria-label", "삭제할 보고서 검색");
  const list = box("history-choices");
  const count = tag("", "caption");
  count.setAttribute("aria-live", "polite");
  const toggleAll = button("전체 선택", () => {
    const visible = visibleDeletable();
    const allChosen =
      visible.length > 0 && visible.every((r) => chosen.has(r.id));
    for (const r of visible) {
      if (allChosen) chosen.delete(r.id);
      else chosen.add(r.id);
    }
    showMatches();
    updateCount();
  });
  const remove = button(
    "선택한 기록 삭제",
    () => confirmReportsDialog(rows, chosen, query.value, onDeleted),
    "danger",
  );
  function isBusyReport(r) {
    return r.raw_state === "queued" || r.raw_state === "running";
  }
  function filteredRows() {
    const term = query.value.trim().toLocaleLowerCase();
    return rows.filter((r) =>
      reportRowLabel(r).toLocaleLowerCase().includes(term),
    );
  }
  function visibleDeletable() {
    return filteredRows().filter((r) => !isBusyReport(r));
  }
  function updateCount() {
    const visible = visibleDeletable();
    const allChosen =
      visible.length > 0 && visible.every((r) => chosen.has(r.id));
    toggleAll.textContent = allChosen ? "선택 해제" : "전체 선택";
    toggleAll.disabled = visible.length === 0;
    count.textContent = chosen.size + "개 선택";
    remove.disabled = chosen.size === 0;
  }
  function showMatches() {
    list.replaceChildren();
    for (const r of filteredRows()) {
      const check = input("checkbox");
      const busyItem = isBusyReport(r);
      check.disabled = busyItem;
      check.checked = !busyItem && chosen.has(r.id);
      check.onchange = () => {
        if (check.checked) chosen.add(r.id);
        else chosen.delete(r.id);
        updateCount();
      };
      const label = e("label", null, "history-choice");
      label.append(
        check,
        e(
          "span",
          reportRowLabel(r) + (busyItem ? " (생성 중)" : ""),
        ),
      );
      list.append(label);
    }
    if (!list.childElementCount)
      list.append(tag("일치하는 보고서 기록이 없습니다."));
    updateCount();
  }
  showMatches();
  query.oninput = showMatches;
  modal(
    "생성 기록 선택",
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

function confirmReportsDialog(rows, chosen, filter, onDeleted) {
  const targets = rows.filter((r) => chosen.has(r.id));
  if (!targets.length) return selectReportsDialog(rows, onDeleted);
  const titles = e("ul", null, "delete-titles");
  for (const r of targets) titles.append(e("li", reportRowLabel(r)));
  const back = button("돌아가기", () =>
    selectReportsDialog(rows, onDeleted, chosen, filter),
  );
  const remove = button(
    "삭제",
    async () => {
      remove.disabled = true;
      back.disabled = true;
      try {
        const { deleted } = await api("/api/reports/delete", "POST", {
          ids: targets.map((r) => r.id),
        });
        if (remove.isConnected && $("#dialog").open) close();
        notify("보고서 기록 " + deleted.length + "개를 삭제했습니다.");
        if (typeof onDeleted === "function") await onDeleted();
      } catch (err) {
        if (err.status === 404 && typeof onDeleted === "function") {
          await onDeleted();
          if (remove.isConnected && $("#dialog").open) close();
          notify("이미 삭제된 기록이 있어 목록을 갱신했습니다.");
          return;
        }
        throw err;
      } finally {
        back.disabled = false;
        remove.disabled = false;
      }
    },
    "danger",
  );
  modal(
    "보고서 기록 " + targets.length + "개를 삭제할까요?",
    box(
      "stack",
      titles,
      tag("선택한 보고서 생성 기록과 생성된 DOCX 파일이 영구 삭제됩니다."),
      box("dialog-actions", back, remove),
    ),
  );
  back.focus();
}

export async function reports(page, app) {
  let latestRows = [];
  let pollTimer = null;
  let loadSeq = 0;

  const selectBtn = button(
    "선택",
    () => selectReportsDialog(latestRows, () => loadHistory()),
    "quiet",
  );
  selectBtn.setAttribute("aria-label", "삭제할 보고서 기록 선택");
  selectBtn.disabled = true;

  const historyList = box("");

  function renderHistory(rows) {
    if (!fresh(page)) return;
    latestRows = rows;
    selectBtn.disabled = rows.length === 0;
    if (!rows.length) {
      historyList.replaceChildren(tag("아직 생성한 보고서가 없습니다."));
      return;
    }
    const items = rows.map((r) => {
      const meta = [
        r.ship_name,
        r.period,
        r.date.slice(0, 10),
        r.state,
      ]
        .filter(Boolean)
        .join(" · ");
      const actions = box("row-actions");
      if (r.ready) {
        const a = e("a", "DOCX 다운로드", "outline");
        a.href = "/api/jobs/" + encodeURIComponent(r.id) + "/document";
        actions.append(a);
      }
      if (r.thread_id) {
        actions.append(
          button("대화 열기", () => app.goChat(r.thread_id), "quiet"),
        );
      }
      return box(
        "row-setting",
        box("", e("strong", r.title), tag(meta)),
        actions,
      );
    });
    historyList.replaceChildren(...items);
  }

  async function loadHistory() {
    const seq = ++loadSeq;
    clearTimeout(pollTimer);
    const rows = await api("/api/reports");
    if (seq !== loadSeq || !fresh(page)) return;
    renderHistory(rows);
    if (
      rows.some(
        (r) => r.raw_state === "queued" || r.raw_state === "running",
      )
    ) {
      pollTimer = setTimeout(guard(loadHistory), 1500);
    }
  }

  app.onLeave(() => clearTimeout(pollTimer));

  page.append(
    e("h1", "보고서 센터"),
    box(
      "stack",
      ...availableReportTypes(app, app.state.scope).map(
        (name) =>
          button(
            name,
            () =>
              reportDialog(app, "", name, null, null, {
                standalone: true,
                onCreated: loadHistory,
              }),
            "report-option",
            "file",
          ),
      ),
    ),
    box("section-head", e("h2", "생성 기록"), selectBtn),
    historyList,
  );

  await loadHistory();
}
