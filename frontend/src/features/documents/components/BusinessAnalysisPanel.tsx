import { useState } from "react";
import type { Citation, Document, PolicyAnswer, TenderCheckResult } from "../../../types";
import { askPolicy, checkTender, listTenderRequirements, setPolicyMetadata } from "../../../shared/services/api";

interface AnalysisProps {
  documents: Document[];
  selected: Document;
  onShowEvidence: (citations: Citation[], citationId: string) => void;
}

function PolicyAnalysis({ selected, onShowEvidence }: Omit<AnalysisProps, "documents">) {
  const [view, setView] = useState<"ask" | "identity" | "scope">("ask");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [family, setFamily] = useState("");
  const [issuer, setIssuer] = useState("");
  const [org, setOrg] = useState("");
  const [effectiveFrom, setEffectiveFrom] = useState("");
  const [asOf, setAsOf] = useState(new Date().toISOString().slice(0, 10));
  const [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState<PolicyAnswer | null>(null);
  const ready = !busy && selected.status === "indexed";

  async function confirmPolicy() {
    if (!ready || !family.trim() || !issuer.trim() || !org.trim() || !effectiveFrom) return;
    setBusy(true);
    setMessage("");
    try {
      await setPolicyMetadata(selected.latest_version_id, {
        policy_family_id: family.trim(), issuer: issuer.trim(), org_scope: org.trim(),
        effective_from: effectiveFrom, effective_to: null, status: "active",
      });
      setAnswer(null);
      setView("ask");
      setMessage("版本已确认，可以按日期查询。");
    } catch (error) { setMessage(error instanceof Error ? error.message : "保存失败"); }
    finally { setBusy(false); }
  }

  async function queryPolicy() {
    if (!ready || !org.trim() || !asOf || !question.trim()) return;
    setBusy(true);
    setMessage("");
    setAnswer(null);
    try { setAnswer(await askPolicy(selected.document_id, org.trim(), asOf, question.trim())); }
    catch (error) { setMessage(error instanceof Error ? error.message : "查询失败"); }
    finally { setBusy(false); }
  }

  return <section className="tool-card">
    <div className="section-heading">
      <h2>{view === "ask" ? "按日期查询制度" : view === "identity" ? "确认制度信息" : "确认适用范围"}</h2>
      <button type="button" className="secondary-action" disabled={busy} onClick={() => {
        setMessage("");
        setView(view === "ask" ? "identity" : "ask");
      }}>{view === "ask" ? "确认版本" : "返回问答"}</button>
    </div>
    {view === "identity" && <form className="compact-form" onSubmit={(event) => {
      event.preventDefault();
      if (family.trim() && issuer.trim()) setView("scope");
    }}>
      <div className="check-grid">
        <label>制度系列<input value={family} onChange={(event) => setFamily(event.target.value)} placeholder="例如：采购管理" /></label>
        <label>发布部门<input value={issuer} onChange={(event) => setIssuer(event.target.value)} /></label>
      </div>
      <button className="primary-action" type="submit" disabled={!family.trim() || !issuer.trim()}>下一步</button>
    </form>}
    {view === "scope" && <form className="compact-form" onSubmit={(event) => { event.preventDefault(); void confirmPolicy(); }}>
      <div className="check-grid">
        <label>适用组织<input value={org} onChange={(event) => setOrg(event.target.value)} /></label>
        <label>生效日期<input type="date" value={effectiveFrom} onChange={(event) => setEffectiveFrom(event.target.value)} /></label>
      </div>
      <div className="check-actions">
        <button className="primary-action" type="submit" disabled={!ready || !org.trim() || !effectiveFrom}>保存版本</button>
        <button className="secondary-action" type="button" disabled={busy} onClick={() => { setMessage(""); setView("identity"); }}>上一步</button>
      </div>
    </form>}
    {view === "ask" && <>
      <form className="compact-form" onSubmit={(event) => { event.preventDefault(); void queryPolicy(); }}>
        <div className="check-grid">
          <label>适用组织<input value={org} onChange={(event) => setOrg(event.target.value)} /></label>
          <label>查询日期<input type="date" value={asOf} onChange={(event) => setAsOf(event.target.value)} /></label>
        </div>
        <label>制度问题<input placeholder="例如：采购审批金额门槛是多少？" value={question} onChange={(event) => setQuestion(event.target.value)} /></label>
        <button className="primary-action" type="submit" disabled={!ready || !org.trim() || !asOf || !question.trim()}>查询</button>
      </form>
      {answer && <div>
        <p className="answer">{answer.status === "answered" && answer.answer ? answer.answer : answer.reason ?? "无依据。指定日期和组织范围内证据不足。"}</p>
        <div className="check-actions">{answer.citations.map((cite, index) => (
          <button className="secondary-action" type="button" key={cite.citation_id} onClick={() => onShowEvidence(answer.citations, cite.citation_id)}>查看原文 {index + 1}</button>
        ))}</div>
      </div>}
    </>}
    {message && <p className="inline-message" role="status">{message}</p>}
  </section>;
}

function TenderAlignment({ documents, selected, onShowEvidence }: AnalysisProps) {
  const [otherVersion, setOtherVersion] = useState("");
  const [requirements, setRequirements] = useState("");
  const [result, setResult] = useState<TenderCheckResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const currentIsTender = selected.document_type === "tender";
  const otherLabel = currentIsTender ? "投标文件" : "招标文件";
  const available = documents.filter((item) => item.document_type === (currentIsTender ? "bid" : "tender") && item.status === "indexed");
  const fixedVersion = selected.status === "indexed" ? selected.latest_version_id : "";
  const tenderVersion = currentIsTender ? fixedVersion : otherVersion;
  const bidVersion = currentIsTender ? otherVersion : fixedVersion;
  const queries = requirements.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);

  async function run(operation: () => Promise<void>) {
    setBusy(true);
    setMessage("");
    setResult(null);
    try { await operation(); }
    catch (error) { setMessage(error instanceof Error ? error.message : "处理失败"); }
    finally { setBusy(false); }
  }

  return <section className="tool-card">
    <div className="section-heading"><h2>对齐招标要求与投标证据</h2></div>
    <form className="compact-form" onSubmit={(event) => {
      event.preventDefault();
      if (!busy && tenderVersion && bidVersion && queries.length > 0 && queries.length <= 20) {
        void run(async () => setResult(await checkTender(tenderVersion, bidVersion, queries)));
      }
    }}>
      <label>{otherLabel}<select value={otherVersion} disabled={busy} onChange={(event) => {
        setOtherVersion(event.target.value);
        setResult(null);
        if (!currentIsTender) setRequirements("");
      }}><option value="">选择{otherLabel}</option>{available.map((item) => (
        <option key={item.document_id} value={item.latest_version_id}>{item.display_name}</option>
      ))}</select></label>
      <label>核对要求<textarea rows={3} placeholder="每行一条，最多 20 条" value={requirements} disabled={busy} onChange={(event) => setRequirements(event.target.value)} /></label>
      {queries.length > 20 && <p className="muted">每次最多核对 20 条要求。</p>}
      <div className="check-actions">
        <button className="primary-action" type="submit" disabled={busy || !tenderVersion || !bidVersion || !queries.length || queries.length > 20}>对齐证据</button>
        <button className="secondary-action" type="button" disabled={busy || !tenderVersion} onClick={() => void run(async () => {
          const found = await listTenderRequirements(tenderVersion);
          setRequirements(found.items.slice(0, 20).map((item) => item.requirement_query).join("\n"));
          setMessage(found.items.length ? "已填入候选要求，请核对后提交。" : "未找到候选要求，可手动填写。");
        })}>提取要求</button>
      </div>
    </form>
    {result && <div className="screen-result">{result.items.map((item) => <div className="screen-result-item" key={item.requirement_query}>
      <strong>{item.requirement_query}</strong>
      <span>{item.status === "needs_review" ? "找到双方候选，待审核" : item.status === "bid_evidence_missing" ? "未检索到投标证据" : "未核实招标原文"}</span>
      {[...item.tender_citations, ...item.bid_citations].map((cite) => <button type="button" key={cite.citation_id}
        onClick={() => onShowEvidence([...item.tender_citations, ...item.bid_citations], cite.citation_id)}>
        查看{cite.version_id === tenderVersion ? "招标" : "投标"}原文
      </button>)}
    </div>)}</div>}
    {message && <p className="inline-message" role="status">{message}</p>}
  </section>;
}

export function BusinessAnalysisPanel({ documents, selected, onShowEvidence }: AnalysisProps) {
  return selected.document_type === "policy"
    ? <PolicyAnalysis selected={selected} onShowEvidence={onShowEvidence} />
    : <TenderAlignment documents={documents} selected={selected} onShowEvidence={onShowEvidence} />;
}
