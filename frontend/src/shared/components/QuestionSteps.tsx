import type { QuestionTrace } from "../../types";

const labels = {
  search: "检索原文", rewrite: "改写补检", neighbors: "补查上下文", check: "核验证据",
  plan: "选择工具", answer: "摘录原文", recall: "回看依据",
  parts: "分项检索", coverage: "逐项核验", refill: "缺项补检",
};

export function QuestionSteps({ trace }: { trace: QuestionTrace }) {
  return <details className="qa-steps">
    <summary>查看问答过程 · {trace.tool_calls} 次工具调用 · {Math.round(trace.elapsed_ms)} ms</summary>
    <ol>{trace.steps.map((step, index) => <li key={index}>
      <strong>{labels[step.node]}</strong>
      <span>{step.detail}</span>
      <small>{step.ms} ms</small>
    </li>)}</ol>
  </details>;
}
