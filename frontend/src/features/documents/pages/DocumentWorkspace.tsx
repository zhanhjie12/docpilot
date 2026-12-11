import type { Document } from "../../../types";
import { DocumentUploader, type UploadedDocument } from "../components/DocumentUploader";

const documentStatus: Record<Document["status"], string> = { uploaded: "已上传", parsing: "解析中", parsed: "已解析", indexed: "已建立索引", failed: "处理失败" };

export function DocumentWorkspace({ documents, selectedId, onSelect, onUploaded, uploadDisabled, nextCursor, loadingMore, onLoadMore }: {
  documents: Document[]; selectedId: string | null; onSelect: (id: string) => void;
  onUploaded: (result: UploadedDocument) => void | Promise<void>; uploadDisabled: boolean;
  nextCursor: string | null; loadingMore: boolean; onLoadMore: () => void;
}) {
  // selectedId 由页面容器控制，列表只负责展示和回传用户选择。
  const groups = new Map<string, { label: string; items: Document[] }>();
  for (const document of documents) {
    const category = document.archive?.category ?? "other";
    const group = groups.get(category) ?? { label: document.archive?.label ?? "其他", items: [] };
    group.items.push(document);
    groups.set(category, group);
  }
  const orderedGroups = [...groups].sort(([first], [second]) => {
    return Number(second === "research") - Number(first === "research");
  });
  return <section className="workspace-grid">
    <div className="section-heading archive-heading"><h2>文档归档</h2><span className="count-pill">{documents.length}</span></div>
    <DocumentUploader onUploaded={onUploaded} disabled={uploadDisabled} />
    <div className="document-list">{!documents.length ? <div className="empty-state">上传一份文档开始分析。</div> : orderedGroups.map(([category, { label, items }]) => (
      <section className="document-group" key={category}>
        <h3>{label}</h3>
        {items.map((document) => <button type="button" aria-pressed={selectedId === document.document_id}
          className={`document-row ${selectedId === document.document_id ? "active" : ""}`} key={document.document_id}
          onClick={() => onSelect(document.document_id)}>
          <span className="file-mark">{document.filename.split(".").pop()?.toUpperCase()}</span>
          <span className="document-copy"><strong title={document.display_name}>{document.display_name}</strong><small>{documentStatus[document.status]}</small></span>
          <span className={`status-dot ${document.status}`} />
        </button>)}
      </section>
    ))}</div>
    {nextCursor && <button className="secondary-action archive-more" type="button" onClick={onLoadMore} disabled={loadingMore}>
      {loadingMore ? "正在加载…" : "加载更多文档"}
    </button>}
  </section>;
}
