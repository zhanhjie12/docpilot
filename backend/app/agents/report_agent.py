"""仅把验证节点放行的结构化结果编排成报告。"""

from __future__ import annotations

from app.services.evidence_answer import answer_from_evidence

from .extraction_agent import field_value_from_quote
from .state import NodeResult, TaskState


def report_node(state: TaskState) -> NodeResult:
    """按 verify 结果筛选字段、风险与引用；无证据的 QA 不生成回答。"""

    verification = state.node_results.get("verify")
    if verification is None or verification.status != "succeeded":
        state.status = "waiting_human"
        return NodeResult(node="report", status="waiting_human", error="报告必须建立在验证通过的结果上")

    approved_field_indexes = set(verification.output.get("approved_field_indexes", []))
    approved_risk_ids = set(verification.output.get("approved_risk_ids", []))
    verified_citation_ids = set(verification.output.get("verified_citation_ids", []))
    evidence = [item for item in state.evidence if item.citation_id in verified_citation_ids]
    fields = [
        field.model_dump(mode="json")
        for index, field in enumerate(state.extracted_fields)
        if index in approved_field_indexes
    ]
    risks = [
        risk.model_dump(mode="json")
        for risk in state.risks
        if risk.finding_id in approved_risk_ids
    ]
    if state.task_type == "qa" and not evidence:
        state.status = "waiting_human"
        return NodeResult(node="report", status="waiting_human", error="没有已验证证据，无法回答")

    report = {
        "task_id": state.task_id,
        "task_type": state.task_type,
        "status": state.status,
        "fields": fields,
        "risks": risks,
        "citations": [item.model_dump(mode="json") for item in evidence],
    }
    retrieval = state.node_results.get("retrieve")
    if retrieval and state.task_type in {"review", "screen_and_review"}:
        report["retrieval_coverage"] = retrieval.output.get("retrieval_traces", [])
    if state.previous_task_id:
        report["supplement"] = {
            "previous_task_id": state.previous_task_id,
            "note": state.supplement_note,
            "citation_ids": [
                item.citation_id for item in state.supplemental_evidence
                if item.citation_id in verified_citation_ids
            ],
        }
    # 恢复旧任务时也只保留能回放的摘录，风险说明始终取已核验的规则。
    assistance = state.node_results.get("risk")
    if assistance is not None:
        suggestions = assistance.output.get("model_assistance")
        if isinstance(suggestions, dict):
            field_sources = {
                (field["name"], citation["citation_id"]): citation["quote"]
                for field in fields if field["status"] == "found"
                for citation in field["citations"]
            }
            risk_sources = {
                (risk["finding_id"], citation["citation_id"]): (citation["quote"], risk["explanation"])
                for risk in risks for citation in risk["citations"]
            }
            report["model_assistance"] = {
                "status": suggestions.get("status", "disabled"),
                "fields": [item for item in suggestions.get("fields", [])
                           if (quote := field_sources.get((item["name"], item["citation_id"])))
                           and item["value"] and item["value"] in quote
                           and field_value_from_quote(item["value"], item["name"]) is not None],
                "risk_explanations": [
                    {**item, "explanation": source[1]}
                    for item in suggestions.get("risk_explanations", [])
                    if (source := risk_sources.get((item["finding_id"], item["citation_id"])))
                    and item["quote_span"] and item["quote_span"] in source[0]
                ],
            }
    if state.task_type == "qa":
        answer = answer_from_evidence(state.request, report["citations"])
        # 任务运行状态和问题能否回答是两个独立字段。
        report["answer_status"] = answer.pop("status")
        report.update(answer)
    if state.task_type == "compare":
        compare = state.node_results.get("compare")
        report["changes"] = list(compare.output.get("changes", [])) if compare else []
    state.report = report
    return NodeResult(
        node="report",
        status="succeeded",
        output={"field_count": len(fields), "finding_count": len(risks)},
    )


class ReportAgent:
    """报告编排的工作流适配器。"""

    def run(self, state: TaskState) -> NodeResult:
        return report_node(state)
