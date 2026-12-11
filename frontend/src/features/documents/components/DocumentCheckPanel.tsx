import { useEffect, useState } from "react";
import {
  createDocumentCheck, decideDocumentCheck, exportDocumentCheck, findDocumentCheckCandidates,
  getDocumentCheck, listDocumentChecks, listDocumentVersions,
} from "../../../shared/services/api";
import type {
  Citation, Document, DocumentCheck, DocumentCheckAction, DocumentCheckEvidence, DocumentCheckListItem,
  DocumentCheckMode, DocumentCheckSide, DocumentCheckStatus, DocumentVersion,
} from "../../../types";

const statuses: Record<DocumentCheckStatus, string> = {
  match: "一致", difference: "有差异", basis_unconfirmed: "口径待确认", insufficient_evidence: "证据不足",
};
const actions: Record<DocumentCheckAction, string> = {
  confirmed: "确认结果", returned: "退回修改", needs_material: "待补充材料",
};
const scopeLabels: Record<string, string> = { project: "项目编号", lot: "标包", supplier: "供应商" };
type Side = "left" | "right";
type CheckView = "setup" | "versions" | "evidence" | "result" | "history";
type Draft = { page: string; quote: string };
const emptyDraft: Draft = { page: "", quote: "" };
const sideLabels: Record<Side, string> = { left: "左侧摘录", right: "右侧摘录" };
const checkModes = [["clause_text", "条款文字"], ["procurement_total", "中标或成交总价"]] as const;

function toEvidence(draft: Draft): DocumentCheckEvidence | undefined {
  if (!draft.page && !draft.quote.trim()) return undefined;
  const page = Number(draft.page);
  if (!Number.isSafeInteger(page) || page < 1 || !draft.quote.trim()) {
    throw new Error("请同时填写所选摘录的页码和原文。");
  }
  return { page, quote: draft.quote.trim() };
}

function EvidenceChoice({ side, selected, candidates, onPick, onManual }: {
  side: Side;
  selected?: DocumentCheckEvidence;
  candidates: Citation[];
  onPick: (evidence: DocumentCheckEvidence) => void;
  onManual: () => void;
}) {
  return <section className="check-side">
    <strong>{sideLabels[side]}</strong>
    {selected && <p className="chosen-quote"><small>已选 · 第 {selected.page} 页</small>{selected.quote}</p>}
    {candidates.length ? <div className="check-candidates">
      {candidates.map(({ citation_id, page, quote }) => page !== null && (
        <div className="check-candidate" key={citation_id}>
          <p>{quote}</p>
          <button type="button" aria-pressed={selected?.page === page && selected.quote === quote}
            onClick={() => onPick({ page, quote })}>采用第 {page} 页摘录</button>
        </div>
      ))}
    </div> : <p className="muted">未找到候选摘录。</p>}
    <button type="button" onClick={onManual}>手填{side === "left" ? "左侧" : "右侧"}摘录</button>
  </section>;
}

function ResultSide({ label, side, show }: { label: string; side: DocumentCheckSide; show: (citation: Citation) => void }) {
  const citation = side.citation;
  return <div className="check-side">
    <strong>{label} · {side.display_name} · 版本 {side.version_number}</strong>
    {side.value !== null && <p>{side.value} 元 · {side.tax_basis === "inclusive" ? "含税" : side.tax_basis === "exclusive" ? "未税" : "口径待确认"}</p>}
    {side.reason && <p>{side.reason}</p>}
    {citation && <><p className="check-quote">{citation.quote}</p><button type="button" onClick={() => show(citation)}>查看第 {citation.page} 页原文</button></>}
    {Object.entries(side.scope).map(([key, value]) => <button key={key} type="button" onClick={() => show(value.citation)}>{scopeLabels[key]} · {value.value}</button>)}
  </div>;
}

export function DocumentCheckPanel({ documents, selected, onShowEvidence }: {
  documents: Document[]; selected: Document; onShowEvidence: (citations: Citation[], id: string) => void;
}) {
  const [mode, setMode] = useState<DocumentCheckMode>("clause_text");
  const [view, setView] = useState<CheckView>("setup");
  const [item, setItem] = useState("");
  const [rightDocument, setRightDocument] = useState("");
  const [leftVersion, setLeftVersion] = useState(selected.latest_version_id);
  const [rightVersion, setRightVersion] = useState("");
  const [versions, setVersions] = useState<{ left: DocumentVersion[]; right: DocumentVersion[] }>({ left: [], right: [] });
  const [evidence, setEvidence] = useState<Partial<Record<Side, DocumentCheckEvidence>>>({});
  const [manualSide, setManualSide] = useState<Side | null>(null);
  const [manualDraft, setManualDraft] = useState<Draft>(emptyDraft);
  const [candidates, setCandidates] = useState<Record<"left" | "right", Citation[]>>({ left: [], right: [] });
  const [result, setResult] = useState<DocumentCheck | null>(null);
  const [history, setHistory] = useState<DocumentCheckListItem[]>([]);
  const [note, setNote] = useState("");
  const [action, setAction] = useState<DocumentCheckAction>("confirmed");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const rightSource = documents.find((entry) => entry.document_id === rightDocument);
  const leftNumber = versions.left.find((version) => version.version_id === leftVersion)?.version_number;
  const rightNumber = versions.right.find((version) => version.version_id === rightVersion)?.version_number;
  const leftStatus = leftVersion === selected.latest_version_id ? selected.status : versions.left.find((version) => version.version_id === leftVersion)?.status;
  const rightStatus = rightVersion === rightSource?.latest_version_id ? rightSource.status : versions.right.find((version) => version.version_id === rightVersion)?.status;
  const ready = Boolean(leftVersion && rightVersion && leftVersion !== rightVersion && leftStatus === "indexed" && rightStatus === "indexed");
  const scope = { left_version_id: leftVersion, right_version_id: rightVersion };

  useEffect(() => {
    let active = true;
    const left = listDocumentVersions(selected.document_id);
    const right = !rightDocument ? Promise.resolve({ items: [] }) : (
      rightDocument === selected.document_id ? left : listDocumentVersions(rightDocument)
    );
    void Promise.all([left, right]).then(([first, second]) => {
      if (active) setVersions({ left: first.items, right: second.items });
    }).catch((error: unknown) => { if (active) setMessage(error instanceof Error ? error.message : "版本加载失败"); });
    return () => { active = false; };
  }, [selected.document_id, rightDocument]);

  function clearEvidence() {
    setEvidence({});
    setManualSide(null);
    setCandidates({ left: [], right: [] });
    setMessage("");
  }

  async function run(operation: () => Promise<void>) {
    setBusy(true);
    setMessage("");
    try { await operation(); }
    catch (error) { setMessage(error instanceof Error ? error.message : "核对操作失败"); }
    finally { setBusy(false); }
  }

  async function saveCheck() {
    const input = mode === "clause_text" ? { left_evidence: evidence.left, right_evidence: evidence.right } : {};
    const check = await createDocumentCheck({ ...scope, ...input, mode, item: mode === "procurement_total" ? "采购总价" : item.trim() });
    setResult(check);
    setNote("");
    setAction("confirmed");
    setView("result");
  }

  function chooseDocument(id: string) {
    const otherVersion = versions.left.find((version) => version.version_id !== leftVersion && version.status === "indexed");
    setRightDocument(id);
    setRightVersion(id === selected.document_id ? otherVersion?.version_id ?? "" : documents.find((entry) => entry.document_id === id)?.latest_version_id ?? "");
    setVersions((previous) => ({ ...previous, right: id === selected.document_id ? previous.left : [] }));
    clearEvidence();
  }

  function editEvidence(side: Side) {
    const current = evidence[side];
    setManualDraft(current ? { page: String(current.page), quote: current.quote } : emptyDraft);
    setManualSide(side);
    setMessage("");
  }

  async function download() {
    if (!result) return;
    const blob = await exportDocumentCheck(result.check_id);
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `docpilot-${result.check_id}.json`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function show(citation: Citation) {
    if (!result) return;
    const all = [result.left, result.right].flatMap((side) => [side.citation, ...Object.values(side.scope).map((entry) => entry.citation)]);
    onShowEvidence(all.filter((item): item is Citation => item !== null), citation.citation_id);
  }

  return <section className="tool-card document-check">
    <div className="section-heading">
      <h2>{view === "versions" ? "指定文档版本" : view === "evidence" ? "选择原文摘录" : view === "result" ? "核对结果" : view === "history" ? "近期核对记录" : "跨文档核对"}</h2>
      {view === "setup" ? <button type="button" className="secondary-action" disabled={busy} onClick={() => {
        setView("history");
        void run(async () => { setHistory((await listDocumentChecks(selected.document_id)).items); });
      }}>核对记录</button> : <button type="button" className="secondary-action" disabled={busy} onClick={() => {
        setManualSide(null);
        setView("setup");
        setMessage("");
      }}>返回设置</button>}
    </div>
    <fieldset disabled={busy}>
      {view === "setup" && <>
        {selected.document_type === "contract" && <div className="choice-row" aria-label="核对方式">
          {checkModes.map(([value, label]) => (
            <button key={value} type="button" aria-pressed={mode === value} onClick={() => {
              if (mode !== value) { setMode(value); clearEvidence(); }
            }}>{label}</button>
          ))}
        </div>}
        <div className="check-grid">
          <label>对照文档<select value={rightDocument} onChange={(event) => chooseDocument(event.target.value)}>
            <option value="">选择文档</option>
            {documents.filter((entry) => entry.document_id !== selected.document_id || versions.left.some((version) => version.version_id !== selected.latest_version_id && version.status === "indexed"))
              .map((entry) => <option key={entry.document_id} value={entry.document_id}>{entry.document_id === selected.document_id ? "当前文档的其他版本" : entry.display_name}</option>)}
          </select></label>
          {mode === "clause_text" && <label>核对事项<input value={item} maxLength={180} onChange={(event) => { setItem(event.target.value); clearEvidence(); }} placeholder="例如：验收标准" /></label>}
        </div>
        {rightSource && <p className="muted check-version-note">
          左侧 {leftVersion === selected.latest_version_id ? "最新版本" : `版本 ${leftNumber ?? leftVersion}`} · 右侧 {rightVersion === rightSource.latest_version_id ? "最新版本" : rightVersion ? `版本 ${rightNumber ?? rightVersion}` : "待选择版本"}
        </p>}
        <div className="check-actions">
          <button className="primary-action" type="button" disabled={!ready || (mode === "clause_text" && !item.trim())} onClick={() => void run(async () => {
            if (mode === "procurement_total") { await saveCheck(); return; }
            setCandidates(await findDocumentCheckCandidates(scope, item.trim()));
            setView("evidence");
          })}>{mode === "clause_text" ? "查找双方原文" : "核对并保存"}</button>
          {mode === "clause_text" && <button type="button" disabled={!ready || !item.trim()} onClick={() => setView("evidence")}>手动选择原文</button>}
          <button type="button" disabled={!rightDocument} onClick={() => setView("versions")}>指定版本</button>
        </div>
        {rightDocument && !ready && <p className="muted">请选择两个不同且已建立索引的版本。</p>}
      </>}
      {view === "versions" && <div className="check-grid">
        {([["左侧版本", leftVersion, versions.left, selected, setLeftVersion], ["右侧版本", rightVersion, versions.right, rightSource, setRightVersion]] as const)
          .map(([label, value, list, source, setVersion]) => <label key={label}>{label}
            <select value={value} onChange={(event) => { setVersion(event.target.value); clearEvidence(); }}>
              {!list.some((version) => version.version_id === value) && <option value={value}>{value ? "当前版本" : "选择版本"}</option>}
              {list.map((version) => <option key={version.version_id} value={version.version_id}
                disabled={(version.version_id === source?.latest_version_id ? source.status : version.status) !== "indexed"}>
                版本 {version.version_number}{version.version_id === source?.latest_version_id ? " · 最新" : ""}
              </option>)}
            </select>
          </label>)}
      </div>}
      {view === "evidence" && (manualSide ? <div className="check-side manual-evidence">
        <strong>手填{sideLabels[manualSide]}</strong>
        <label>页码<input type="number" min="1" step="1" value={manualDraft.page} onChange={(event) => setManualDraft({ ...manualDraft, page: event.target.value })} /></label>
        <label>连续原文<textarea rows={3} maxLength={1200} value={manualDraft.quote} onChange={(event) => setManualDraft({ ...manualDraft, quote: event.target.value })} /></label>
        <div className="check-actions">
          <button className="primary-action" type="button" disabled={!manualDraft.page || !manualDraft.quote.trim()} onClick={() => {
            try {
              const chosen = toEvidence(manualDraft);
              setEvidence((previous) => ({ ...previous, [manualSide]: chosen }));
              setManualSide(null);
              setMessage("");
            } catch (error) { setMessage(error instanceof Error ? error.message : "请检查页码和原文。"); }
          }}>采用摘录</button>
          <button type="button" onClick={() => { setManualSide(null); setMessage(""); }}>返回候选</button>
        </div>
      </div> : <>
        <div className="check-grid">{(["left", "right"] as const).map((side) => (
          <EvidenceChoice key={side} side={side} selected={evidence[side]} candidates={candidates[side]}
            onPick={(chosen) => setEvidence((previous) => ({ ...previous, [side]: chosen }))} onManual={() => editEvidence(side)} />
        ))}</div>
        <button className="primary-action" type="button" disabled={!ready} onClick={() => void run(saveCheck)}>
          {evidence.left && evidence.right ? "核对并保存" : "保存为证据不足"}
        </button>
      </>)}
      {view === "history" && <>
        {history.length ? <label>核对记录<select value="" onChange={(event) => {
          const id = event.target.value;
          if (id) void run(async () => { setResult(await getDocumentCheck(id)); setNote(""); setAction("confirmed"); setView("result"); });
        }}><option value="">选择记录</option>{history.map((entry) => <option key={entry.check_id} value={entry.check_id}>{entry.item} · {statuses[entry.status]} · {new Date(entry.created_at).toLocaleString()}</option>)}</select></label>
          : !busy && <p className="muted">暂无核对记录。</p>}
      </>}
      {view === "result" && result && <div className="check-result">
        <h3>{result.item} · {result.mode === "clause_text" && result.status === "match" ? "摘录文字一致" : statuses[result.status]}</h3>
        <p>{result.reason}</p>
        <div className="check-grid"><ResultSide label="左侧" side={result.left} show={show} /><ResultSide label="右侧" side={result.right} show={show} /></div>
        <details className="inline-details" key={result.check_id}>
          <summary>人工处理{result.decisions.length > 0 && ` · ${result.decisions.length} 条记录`}</summary>
          {result.decisions.length > 0 && <div className="decision-history">
            {result.decisions.map((entry) => <p key={entry.version}>{actions[entry.decision]} · {entry.note} · {new Date(entry.created_at).toLocaleString()}</p>)}
          </div>}
          <div className="check-grid">
            <label>决定<select value={action} onChange={(event) => setAction(event.target.value as DocumentCheckAction)}>
              {Object.entries(actions).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select></label>
            <label>处理依据<input value={note} maxLength={1000} onChange={(event) => setNote(event.target.value)} /></label>
          </div>
          <button type="button" disabled={!note.trim()} onClick={() => void run(async () => { setResult(await decideDocumentCheck(result, action, note.trim())); setNote(""); })}>保存人工决定</button>
        </details>
        <button type="button" onClick={() => void run(download)}>导出 JSON</button>
      </div>}
    </fieldset>
    {busy && <p role="status">正在处理核对…</p>}
    {message && <p className="inline-message" role="status">{message}</p>}
  </section>;
}
