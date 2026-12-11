import { useEffect, useRef, useState } from "react";
import type { Citation } from "../../types";
import { getDocumentPdf } from "../services/api";

/** 在工作台内打开引用的 PDF，使用浏览器的阅读器定位和浏览原页。 */
export function PdfPreviewDialog({ citation, filename, onClose }: {
  citation: Citation;
  filename?: string;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [source, setSource] = useState<string | null>(null);
  const [error, setError] = useState("");
  const { document_id, version_id, page } = citation;

  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) dialog.showModal();

    const controller = new AbortController();
    let objectUrl: string | undefined;
    void getDocumentPdf(document_id, version_id, controller.signal)
      .then((pdf) => {
        if (controller.signal.aborted) return;
        objectUrl = URL.createObjectURL(pdf);
        setSource(objectUrl);
      })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) {
          setError(failure instanceof Error ? failure.message : "无法加载 PDF 原件");
        }
      });
    // 关闭预览或切换证据时取消读取并释放浏览器中的文件。
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [document_id, version_id]);

  const hasPage = page !== null && Number.isSafeInteger(page) && page > 0;
  const pdfUrl = source && (hasPage ? `${source}#page=${page}` : source);
  return <dialog className="pdf-preview" ref={dialogRef} onClose={onClose} aria-labelledby="pdf-preview-title">
    <div className="pdf-preview-header">
      <div>
        <h2 id="pdf-preview-title">PDF 原文{hasPage ? ` · 第 ${page} 页` : ""}</h2>
        <p>{filename ?? version_id}</p>
      </div>
      <div className="pdf-preview-actions">
        {pdfUrl && <a href={pdfUrl} target="_blank" rel="noopener noreferrer">在新标签页打开</a>}
        <button type="button" autoFocus onClick={() => dialogRef.current?.close()}>关闭</button>
      </div>
    </div>
    {pdfUrl ? <iframe className="pdf-preview-frame" title="PDF 原件" src={pdfUrl} />
      : <p className="pdf-preview-message" role={error ? "alert" : "status"}>{error || "正在读取 PDF 原件……"}</p>}
  </dialog>;
}
