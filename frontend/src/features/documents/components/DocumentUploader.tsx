import { useState } from "react";
import { uploadDocument } from "../../../shared/services/api";
import type { DocumentType } from "../../../types";

// taskId 为 null 表示服务端发现重复文件，已有文档无需重新处理。
export interface UploadedDocument { documentId: string; taskId: string | null; }

export function DocumentUploader({ onUploaded, disabled = false }: { onUploaded: (result: UploadedDocument) => void | Promise<void>; disabled?: boolean }) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [documentType, setDocumentType] = useState<DocumentType>("other");
  async function submit(file?: File) {
    if (!file) return;
    setBusy(true); setMessage("");
    try {
      // 上传组件只负责选择文件和回传结果，轮询由页面容器统一管理。
      const result = await uploadDocument(file, undefined, documentType);
      setMessage(result.task_id ? "上传成功，正在解析并建立索引。" : "该文件已存在，已载入现有文档。");
      await onUploaded({ documentId: result.document_id, taskId: result.task_id });
    }
    catch (error) { setMessage(error instanceof Error ? error.message : "上传失败"); }
    finally { setBusy(false); }
  }
  return <div className="upload-card">
    <label className="upload-kind">文档用途
      <select value={documentType} disabled={busy || disabled} onChange={(event) => setDocumentType(event.target.value as DocumentType)}>
        <option value="other">自动归档</option><option value="research">科研论文</option><option value="contract">合同审阅</option><option value="tender">招标文件</option>
        <option value="bid">投标文件</option><option value="policy">制度文件</option>
      </select>
    </label>
    <label className={`drop-zone${busy || disabled ? " disabled" : ""}`}>
      <input type="file" accept=".pdf,.docx,.md,.txt"
        disabled={busy || disabled} onChange={(event) => {
          const file = event.target.files?.[0];
          event.target.value = "";
          void submit(file);
        }} />
      <span className="upload-icon" aria-hidden="true">+</span>
      <span className="upload-copy">
        <strong>{busy ? "正在上传…" : disabled ? "请等待当前任务完成" : "上传文档"}</strong>
        <small>PDF、DOCX、MD、TXT</small>
      </span>
    </label>
    {message && <p className="inline-message" role="status">{message}</p>}
  </div>;
}
