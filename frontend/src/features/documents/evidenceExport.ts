import type { Citation, PaperBrief } from "../../types";

export const paperFields = [
  ["objective", "研究目的"],
  ["method", "研究方法"],
  ["data", "数据与样本"],
  ["result", "主要结果"],
  ["limitations", "作者自述局限"],
] as const satisfies ReadonlyArray<readonly [keyof PaperBrief, string]>;

export function saveFile(file: Blob, filename: string) {
  const url = URL.createObjectURL(file);
  const link = window.document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function escapeHtml(text: string): string {
  return text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
}

export function citationLocation(citation: Citation): string {
  return [citation.page != null ? `第 ${citation.page} 页` : "", citation.section].filter(Boolean).join(" · ") || "正文";
}

export function reportEvidence(citation: Citation): string {
  const positions = citation.char_start !== null ? ` · 字符 ${citation.char_start}–${citation.char_end}` : "";
  const quote = citation.quote.split("\n").map((line) => `> ${escapeHtml(line)}`).join("\n");
  return `${escapeHtml(citationLocation(citation))}${positions}\n\n${quote}`;
}
