import { useEffect, useId, useMemo, useRef, useState } from "react";
import type { AnnotationKind, Citation, Document, DocumentAnalysis, ParsedTextPage } from "../../../types";
import { getAnnotatedDocument } from "../../../shared/services/api";

type Annotation = DocumentAnalysis["annotations"][number];
type ReaderPage = ParsedTextPage & { offset: number; length: number };
type Range = { start: number; end: number; annotation?: Annotation; focused: boolean; citation: Citation };

const markPriority: AnnotationKind[] = ["important", "gap"];
const emptyPages: ParsedTextPage[] = [];

function pageLocations(pages: ParsedTextPage[]): ReaderPage[] {
  let offset = 0;
  return pages.map((page) => {
    // Backend offsets count Unicode code points and join pages with two newlines.
    const text = page.text ?? "";
    const pairedSurrogates = text.match(/[\uD800-\uDBFF][\uDC00-\uDFFF]/g)?.length ?? 0;
    const length = text.length - pairedSurrogates;
    const located = { ...page, text, offset, length };
    offset += length + 2;
    return located;
  });
}

function spansForPage(page: ReaderPage, annotations: Annotation[], focus?: Citation) {
  const ranges: Range[] = [];
  function include(citation: Citation, focused: boolean, annotation?: Annotation) {
    if (citation.page !== page.page || citation.char_start === null || citation.char_end === null) return;
    const start = citation.char_start - page.offset;
    const end = citation.char_end - page.offset;
    if (Number.isSafeInteger(start) && Number.isSafeInteger(end) && start >= 0 && end > start && end <= page.length) {
      ranges.push({ start, end, citation, focused, annotation });
    }
  }
  for (const annotation of annotations) include(annotation.citation, false, annotation);
  if (focus) include(focus, true);

  // Convert only the requested boundaries to JavaScript UTF-16 indexes.
  const boundaries = [...new Set(ranges.flatMap(({ start, end }) => [start, end]))].sort((a, b) => a - b);
  const utf16 = new Map<number, number>();
  let index = 0;
  let position = 0;
  for (const boundary of boundaries) {
    while (position < boundary) {
      const point = page.text.codePointAt(index) ?? 0;
      index += point > 0xffff ? 2 : 1;
      position++;
    }
    utf16.set(boundary, index);
  }
  const verified: Range[] = [];
  for (const range of ranges) {
    const start = utf16.get(range.start);
    const end = utf16.get(range.end);
    if (start !== undefined && end !== undefined && page.text.slice(start, end) === range.citation.quote) {
      verified.push({ ...range, start, end });
    }
  }
  const cuts = [...new Set([0, page.text.length, ...verified.flatMap(({ start, end }) => [start, end])])].sort((a, b) => a - b);
  return cuts.slice(0, -1).map((start, ordinal) => {
    const active = verified.filter((range) => range.start <= start && start < range.end);
    const kind = markPriority.find((value) => active.some(({ annotation }) => annotation?.kind === value));
    const detail = kind === "important" ? active.find(({ annotation }) => annotation?.kind === kind) : undefined;
    return {
      start,
      text: page.text.slice(start, cuts[ordinal + 1]),
      kind,
      focused: active.some((range) => range.focused),
      jumpHere: active.some((range) => range.focused && range.start === start),
      detail: detail?.annotation,
      detailTabStop: detail?.start === start,
      note: active.flatMap(({ annotation }) => annotation ? [`${annotation.label} · ${annotation.note}`] : []).join("\n"),
    };
  });
}

function MarkedPdf({ documentId, versionId, page }: { documentId: string; versionId: string; page: number }) {
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    let objectUrl: string | undefined;
    void getAnnotatedDocument(documentId, versionId, controller.signal).then(({ file }) => {
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(file);
      setUrl(objectUrl);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "无法打开 PDF 版式");
    });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [documentId, versionId]);

  return url ? <iframe className="reader-pdf" title="带标注的 PDF 原文" src={`${url}#page=${page}`} />
    : <p className="reader-message" role={error ? "alert" : "status"}>{error || "正在加载 PDF 原页…"}</p>;
}

export function DocumentReaderDialog({ document, annotations, focus, onClose, research = document.archive?.category === "research" || document.document_type === "research" }: {
  document: Document;
  annotations: Annotation[];
  focus?: Citation;
  onClose: () => void;
  research?: boolean;
}) {
  const title = useId();
  const annotationDetailsId = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const viewport = useRef<HTMLDivElement>(null);
  const focusSpan = useRef<HTMLElement>(null);
  const parsedPages = document.latest_version?.parsed_content?.pages ?? emptyPages;
  const pages = useMemo(() => pageLocations(parsedPages), [parsedPages]);
  const isPdf = document.filename.toLowerCase().endsWith(".pdf");
  const [index, setIndex] = useState(() => Math.max(0, pages.findIndex((page) => page.page === focus?.page)));
  const current = pages[index];
  const [view, setView] = useState<"text" | "pdf">(isPdf && (!current?.text || current.text_source === "ocr") ? "pdf" : "text");
  const [annotationId, setAnnotationId] = useState(focus?.citation_id);
  const pageNumber = current?.page ?? focus?.page ?? 1;
  const spans = useMemo(() => current ? spansForPage(current, annotations, focus) : [], [current, annotations, focus]);
  const selected = annotationId ? spans.find(({ detail }) => detail?.citation.citation_id === annotationId)?.detail : undefined;

  useEffect(() => {
    if (dialog.current && !dialog.current.open) dialog.current.showModal();
  }, []);

  useEffect(() => {
    if (view !== "text") return;
    if (focusSpan.current) focusSpan.current.scrollIntoView({ block: "center", inline: "nearest" });
    else if (viewport.current) viewport.current.scrollTop = 0;
  }, [index, view, focus]);

  useEffect(() => {
    if (view === "text" && selected) {
      viewport.current?.querySelector(".reader-annotated[aria-expanded='true']")?.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }, [selected, view]);

  return <dialog className="pdf-preview document-reader" ref={dialog} onClose={onClose} aria-labelledby={title}>
    <div className="pdf-preview-header">
      <div>
        <h2 id={title}>原文</h2>
        <p>{document.filename}</p>
      </div>
      <div className="pdf-preview-actions">
        {isPdf && <div className="choice-row" aria-label="阅读方式">
          <button type="button" aria-pressed={view === "text"} onClick={() => setView("text")}>标注正文</button>
          <button type="button" aria-pressed={view === "pdf"} onClick={() => setView("pdf")}>PDF 版式</button>
        </div>}
        <button type="button" autoFocus onClick={() => dialog.current?.close()}>关闭</button>
      </div>
    </div>
    <div className="reader-toolbar">
      <span className="reader-legend">
        <mark className="analysis-mark important">{research ? "实验数据" : "关键数据"}</mark>
        <mark className="analysis-mark gap">论据待核查</mark>
      </span>
      {view === "text" && pages.length > 1 && <nav className="pdf-preview-actions" aria-label="原文页码">
        <button type="button" disabled={index === 0} onClick={() => setIndex(index - 1)}>上一页</button>
        <span aria-live="polite">{index + 1} / {pages.length}</span>
        <button type="button" disabled={index === pages.length - 1} onClick={() => setIndex(index + 1)}>下一页</button>
      </nav>}
    </div>
    {view === "pdf" ? <MarkedPdf documentId={document.document_id} versionId={document.latest_version_id} page={pageNumber} />
      : <div className="reader-viewport" ref={viewport} tabIndex={0} aria-label="标注正文">
        {current && <article className="reader-sheet">
          {isPdf && <h3>第 {pageNumber} 页{current.text_source === "ocr" ? " · OCR 待核对" : ""}</h3>}
          {current.text ? <div className="reader-text">{spans.map(({ start, text, kind, focused, jumpHere, note, detail, detailTabStop }) => {
            const focusClass = focused ? " reader-focus" : "";
            if (detail) {
              const id = detail.citation.citation_id;
              const expanded = selected?.citation.citation_id === id;
              const toggle = () => setAnnotationId(expanded ? undefined : id);
              return <mark key={start} className={`analysis-mark ${detail.kind} reader-annotated${focusClass}`}
                title={`${detail.label} · 查看标注说明`} ref={jumpHere ? focusSpan : undefined}
                role={detailTabStop ? "button" : undefined} tabIndex={detailTabStop ? 0 : undefined}
                aria-expanded={detailTabStop ? expanded : undefined}
                aria-controls={detailTabStop ? annotationDetailsId : undefined}
                aria-label={detailTabStop ? `${detail.citation.quote}，${detail.label}，查看标注说明` : undefined}
                onClick={toggle} onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    toggle();
                  }
                }}>{text}</mark>;
            }
            return kind
              ? <mark key={start} className={`analysis-mark ${kind}${focusClass}`} title={note} ref={jumpHere ? focusSpan : undefined}>{text}</mark>
              : <span key={start} className={focusClass || undefined} ref={jumpHere ? focusSpan : undefined}>{text}</span>;
          })}</div> : <p className="muted">当前页没有提取到正文。</p>}
        </article>}
        {!current && <p className="reader-message">当前版本缺少可展示的正文。</p>}
      </div>}
    <div id={annotationDetailsId} className="reader-detail-region" aria-live="polite">
      {selected && <section className="reader-annotation-details" aria-label="原文标注说明">
        <div className="reader-detail-heading">
          <strong>{selected.label}{selected.origin === "llm" && " · AI 建议"}</strong>
          <button type="button" onClick={() => {
            viewport.current?.querySelector<HTMLElement>(".reader-annotated[aria-expanded='true']")?.focus({ preventScroll: true });
            setAnnotationId(undefined);
          }}>收起说明</button>
        </div>
        <p className="reader-annotation-note">{selected.note}</p>
      </section>}
    </div>
  </dialog>;
}
