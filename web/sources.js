import {
  e,
  api,
  box,
  button,
  details,
  field,
  modal,
  select,
  tag,
} from "./ui.js";

export function rich(text, job) {
  const block = e("div", null, "prose");
  function inline(parent, s) {
    const tokenRe = /(\[\d+\]|\*\*(?!\s)(?:[^*\n]|\*(?!\*))+?(?<!\s)\*\*|`[^`\n]+`)/g;
    for (const part of String(s).split(tokenRe)) {
      if (!part) continue;
      const m = part.match(/^\[(\d+)\]$/);
      if (m && job.hits?.[+m[1] - 1])
        parent.append(button(part, () => sourceDialog(job, +m[1]), "citation"));
      else if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
        const bold = e("strong");
        inline(bold, part.slice(2, -2));
        parent.append(bold);
      } else if (part.startsWith("`") && part.endsWith("`") && part.length > 2)
        parent.append(e("code", part.slice(1, -1)));
      else parent.append(part);
    }
  }

  const parseTableRow = (row) =>
    row
      .trim()
      .replace(/^\||\|$/g, "")
      .split(/(?<!\\)\|/)
      .map((cell) => cell.trim().replaceAll("\\|", "|"));
  const isTableSep = (row) =>
    /^\|?\s*:?-{2,}:?(?:\s*\|\s*:?-{2,}:?)+\s*\|?$/.test(row.trim());

  const lines = String(text || "").split("\n");
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.trim().startsWith("```")) {
      const codeLines = [];
      for (i++; i < lines.length && !lines[i].trim().startsWith("```"); i++) {
        codeLines.push(lines[i]);
      }
      block.append(e("pre", codeLines.join("\n")));
      continue;
    }
    if (line.startsWith("    ") && line.trim()) {
      const indented = [line.slice(4)];
      while (
        i + 1 < lines.length &&
        (lines[i + 1].startsWith("    ") || !lines[i + 1].trim())
      ) {
        i++;
        indented.push(lines[i].startsWith("    ") ? lines[i].slice(4) : "");
      }
      block.append(e("pre", indented.join("\n").trimEnd()));
      continue;
    }
    if (!line.trim()) continue;
    if (
      line.includes("|") &&
      i + 1 < lines.length &&
      isTableSep(lines[i + 1])
    ) {
      const headers = parseTableRow(line);
      i += 2;
      const tbl = e("table"),
        thead = e("thead"),
        trHead = e("tr"),
        tbody = e("tbody");
      for (const h of headers) {
        const th = e("th");
        inline(th, h);
        trHead.append(th);
      }
      thead.append(trHead);
      tbl.append(thead);
      for (; i < lines.length && lines[i].trim().includes("|"); i++) {
        if (isTableSep(lines[i])) continue;
        const cells = parseTableRow(lines[i]);
        const tr = e("tr");
        for (let c = 0; c < headers.length; c++) {
          const td = e("td");
          inline(td, cells[c] ?? "");
          tr.append(td);
        }
        tbody.append(tr);
      }
      i--;
      tbl.append(tbody);
      block.append(box("table-scroll", tbl));
      continue;
    }
    if (/^\s*>\s?/.test(line)) {
      const quoteLines = [line.replace(/^\s*>\s?/, "")];
      while (i + 1 < lines.length && /^\s*>\s?/.test(lines[i + 1])) {
        i++;
        quoteLines.push(lines[i].replace(/^\s*>\s?/, ""));
      }
      const bq = e("blockquote", null, "prose-quote");
      inline(bq, quoteLines.join("\n"));
      block.append(bq);
      continue;
    }
    const headMatch = line.match(/^(#{1,5})\s+(.+)$/);
    if (headMatch) {
      const hTag = headMatch[1].length <= 2 ? "h3" : "h4";
      const hNode = e(hTag, null, "prose-head");
      inline(hNode, headMatch[2].trim());
      block.append(hNode);
      continue;
    }
    const p = e("p");
    inline(p, line.replace(/^[-*]\s+/, "• "));
    block.append(p);
  }
  return block;
}

const pageLabel = (p) => (p === null ? "쪽 미기록" : "PDF " + p + "쪽");
const refsLabel = (refs) => refs.map((n) => "[" + n + "]").join(" ");
const citedRefs = (job, page) => page.refs.filter((n) => job.cited.includes(n));

function docTitle(job, doc) {
  if (
    !job.documents.some((other) => other !== doc && other.source === doc.source)
  )
    return doc.source;
  const version = doc.edition && doc.edition !== "미제공" ? doc.edition : "";
  return [
    doc.source,
    version,
    doc.digest ? "판본 " + doc.digest.slice(0, 8) : "판본 미기록",
  ]
    .filter(Boolean)
    .join(" · ");
}

export function documentList(job) {
  const docs = job.documents;
  const list = box("doc-list");
  let pages = 0,
    unknown = false;
  for (const doc of docs) {
    const choices = box("page-choices");
    const count = doc.pages.filter((p) => p.page !== null).length;
    pages += count;
    if (count !== doc.pages.length) unknown = true;
    let hasCited = false;
    for (const page of doc.pages) {
      const cited = citedRefs(job, page);
      hasCited ||= cited.length > 0;
      const label =
        pageLabel(page.page) + (cited.length ? " · " + refsLabel(cited) : "");
      const b = button(
        label,
        () => sourceDialog(job, cited[0] || page.refs[0]),
        "page-choice",
      );
      if (cited.length) {
        b.classList.add("is-cited");
        b.title = "답변에 인용한 쪽";
      }
      choices.append(b);
    }
    const authorities = [
      ...new Set(
        doc.pages.flatMap((p) =>
          p.refs.map((n) => job.hits?.[n - 1]?.authority).filter(Boolean),
        ),
      ),
    ];
    const group = details("", choices);
    group.className = "source-doc";
    const summary = group.querySelector("summary");
    summary.append(
      e("strong", docTitle(job, doc)),
      e(
        "small",
        [
          authorities.join(" · "),
          count ? count + "쪽 검색됨" : "쪽 미기록",
          hasCited ? "답변 인용" : "",
        ]
          .filter(Boolean)
          .join(" · "),
      ),
    );
    list.append(group);
  }
  const title =
    "검색한 원문 · 문서 " +
    docs.length +
    "개" +
    (pages ? " · 총 " + pages + "쪽" : "") +
    (unknown ? " · 쪽 미기록 포함" : "");
  if (job.kind === "search" || job.answer_state === "sources_only") {
    if (docs.length === 1) list.firstElementChild.open = true;
    return [tag(title, "caption"), list];
  }
  return [details(title, list)];
}

function pdfPage(view, url, data, ref) {
  const hasText = data.segments.length > 0;
  const text = e("pre", null, "source-text pdf-text");
  text.tabIndex = 0;
  text.setAttribute("aria-label", pageLabel(data.page) + " 원문");
  for (const part of data.segments) {
    if (part.refs.length) {
      const mark = e("mark", part.text);
      mark.title = refsLabel(part.refs);
      if (part.refs.includes(ref)) mark.className = "focused-ref";
      text.append(mark);
    } else text.append(part.text);
  }
  if (hasText) {
    if (text.querySelector("mark"))
      view.append(
        tag("색으로 표시한 부분이 이 쪽에서 찾은 발췌입니다.", "caption"),
      );
    if (!text.querySelector(".focused-ref"))
      view.append(
        tag(
          "선택한 발췌의 정확한 위치를 식별하기 어려워 이 쪽의 본문을 표시합니다.",
        ),
      );
    view.append(text);
    requestAnimationFrame(() => {
      const first = text.querySelector(".focused-ref");
      if (first && text.isConnected)
        text.scrollTop =
          first.getBoundingClientRect().top -
          text.getBoundingClientRect().top -
          24;
    });
  } else
    view.append(
      tag("텍스트가 없는 쪽입니다. 아래에서 원본 지면을 확인할 수 있습니다."),
    );
  const picture = details("원본 지면 보기");
  const loadPicture = () => {
    if (!picture.open || picture.querySelector("img, .note")) return;
    const img = e("img", null, "pdf-image");
    img.alt = pageLabel(data.page) + " 원본 지면";
    img.onerror = () =>
      img.replaceWith(
        tag("지면을 불러오지 못했습니다. PDF에서 이 쪽을 열어 주세요.", "note"),
      );
    img.src = url + "/image";
    picture.append(img);
  };
  picture.addEventListener("toggle", loadPicture);
  picture.open = !hasText;
  view.append(picture);
  if (picture.open) loadPicture();
  const link = e("a", "PDF에서 이 쪽 열기", "doc-link");
  link.target = "_blank";
  link.rel = "noopener";
  link.href = url + "/pdf#page=" + data.page;
  view.append(link);
}

function indexPage(view, data) {
  view.append(e("h3", "대화에 저장된 발췌"));
  for (const fragment of data.fragments)
    view.append(
      tag(refsLabel(fragment.refs), "caption"),
      e("pre", fragment.text, "source-text"),
    );
  for (const item of data.ambiguous) {
    const pages = item.other_pages.map(pageLabel).join(", ");
    view.append(
      tag(
        refsLabel(item.refs) +
          " 발췌는 " +
          pages +
          "에도 동일하게 저장되어 이 쪽의 본문으로 구분할 수 없습니다.",
        "note",
      ),
    );
  }
  if (!data.fragments.length && !data.ambiguous.length)
    view.append(tag("저장된 발췌가 없습니다."));
}

export function sourceDialog(job, initialRef) {
  const doc = job.documents.find((d) =>
    d.pages.some((p) => p.refs.includes(initialRef)),
  );
  if (!doc) return;
  const initial = doc.pages.findIndex((p) => p.refs.includes(initialRef));
  const which = select(
    doc.pages.map((p, i) => {
      const cited = citedRefs(job, p);
      return [
        String(i),
        pageLabel(p.page) + (cited.length ? " · 답변 인용" : ""),
      ];
    }),
    String(initial),
  );
  const panel = box("page-body");
  const body = box("stack source-reader", field("문서 안의 쪽", which), panel);
  if (doc.paths.length > 1)
    body.append(
      details("동일한 PDF 파일명", ...doc.paths.map((path) => tag(path))),
    );
  const dialog = modal(docTitle(job, doc), body);
  async function show(ref) {
    const page = doc.pages[Number(which.value)];
    const url = "/api/jobs/" + encodeURIComponent(job.id) + "/sources/" + ref;
    const view = box("stack", tag("원문을 여는 중…"));
    panel.replaceChildren(view);
    let data;
    try {
      data = await api(url + "/page");
    } catch (error) {
      if (view.isConnected && dialog.open)
        view.replaceChildren(
          tag(error.message, "note"),
          button("다시 열기", () => show(ref)),
        );
      return;
    }
    if (!view.isConnected || !dialog.open) return;
    const cited = citedRefs(job, page);
    const rest = page.refs.filter((n) => !cited.includes(n));
    const labels = [
      cited.length ? "답변 인용 " + refsLabel(cited) : "",
      rest.length ? "검색 근거 " + refsLabel(rest) : "",
    ].filter(Boolean);
    view.replaceChildren(tag(labels.join(" · "), "caption"));
    if (data.notice) view.append(tag(data.notice, "note"));
    if (data.mode === "pdf") pdfPage(view, url, data, ref);
    else indexPage(view, data);
    const records = page.refs.map((n) => job.hits[n - 1]);
    const metadata = [
      ...new Set(
        records
          .flatMap((hit) => [
            hit.authority && "발행기관 " + hit.authority,
            hit.edition && "판본 " + hit.edition,
            hit.clause && hit.clause !== "미제공" && "조항 " + hit.clause,
            ...(hit.warnings || []),
          ])
          .filter(Boolean),
      ),
    ];
    if (metadata.length)
      view.append(details("자료 상태", ...metadata.map((s) => tag(s))));
  }
  which.onchange = () => {
    const page = doc.pages[Number(which.value)];
    return show(citedRefs(job, page)[0] || page.refs[0]);
  };
  return show(initialRef);
}
