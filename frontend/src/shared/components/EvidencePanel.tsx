import { useEffect, useId, useRef, useState } from "react";
import type { Citation, Document } from "../../types";
import { PdfPreviewDialog } from "./PdfPreviewDialog";

export function EvidencePanel({ citations, selectedCitationId, documents, onClose }: {
  citations: Citation[];
  selectedCitationId: string | null;
  documents: Document[];
  onClose: () => void;
}) {
  const titleId = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const activeCitationRef = useRef<HTMLDivElement>(null);
  const [preview, setPreview] = useState<Citation | null>(null);
  // 引用列表换成其他文档或账号的结果时，卸载旧预览。
  const openCitation = preview && citations.includes(preview) ? preview : null;
  const previewDocument = openCitation && documents.find((item) => (
    item.document_id === openCitation.document_id && item.latest_version_id === openCitation.version_id
  ));

  useEffect(() => {
    if (dialogRef.current && !dialogRef.current.open) dialogRef.current.showModal();
  }, []);

  useEffect(() => {
    activeCitationRef.current?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [selectedCitationId]);

  return <>
    <dialog className="evidence-drawer" ref={dialogRef} aria-labelledby={titleId} onClose={onClose}>
      <header className="evidence-drawer-header">
        <h2 id={titleId}>原文证据 <span className="count-pill">{citations.length}</span></h2>
        <button type="button" className="citation-preview-button" autoFocus onClick={() => dialogRef.current?.close()}>关闭</button>
      </header>
      <div className="evidence-drawer-content">
        {citations.map((citation, index) => {
          const currentVersion = documents.find((item) => (
            item.document_id === citation.document_id && item.latest_version_id === citation.version_id
          ));
          const extension = currentVersion?.filename.split(".").pop()?.toLowerCase();
          const canPreviewPdf = !extension || extension === "pdf";
          const location = citation.page != null ? `第 ${citation.page} 页` : "页码待确认";
          const active = selectedCitationId === citation.citation_id;
          return <div className={`citation${active ? " active" : ""}`} ref={active ? activeCitationRef : undefined}
            key={`${citation.citation_id}-${index}`}>
            <strong>{currentVersion?.display_name ?? citation.document_id}</strong>
            <small>{location}{citation.section && ` · ${citation.section}`}</small>
            <blockquote>{citation.quote || "引用未包含可展示的原文，请打开文档人工核对。"}</blockquote>
            {canPreviewPdf && <button className="citation-preview-button" type="button" onClick={() => setPreview(citation)}>打开 PDF 原文</button>}
            <details className="citation-location">
              <summary>引用位置</summary>
              <small>版本 {citation.version_id}</small>
              {citation.char_start !== null && citation.char_end !== null && <small>字符 {citation.char_start}–{citation.char_end}</small>}
            </details>
          </div>;
        })}
      </div>
    </dialog>
    {openCitation && <PdfPreviewDialog
      key={`${openCitation.document_id}:${openCitation.version_id}:${openCitation.citation_id}`}
      citation={openCitation}
      filename={previewDocument?.filename}
      onClose={() => setPreview(null)}
    />}
  </>;
}
