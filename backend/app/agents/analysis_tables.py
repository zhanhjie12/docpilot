"""Read-only analytics on bounded, replayable native tables. No model SQL."""
import io
import re
from decimal import Decimal
import operator as comparisons

from app.agents.task_planning import METRICS

from app.agents.document_comparison import _cite

NUMBER = re.compile(r"([+-]?(?:\d{1,14}|\d{1,3}(?:,\d{3}){1,4})(?:\.\d{1,8})?)\s*(%|％|万元|元|天|日|人|次|件|个|ms|秒)?")
KEY = re.compile(r"编号|序号|电话|账号|邮编|日期|^id$|^year$|年份", re.I)


def table_blocks(source):
    pos = 0
    for page in source["pages"]:
        text = page.get("text") or ""
        if page.get("text_source") != "ocr":
            for block in page.get("blocks", []):
                rows = block.get("table_rows")
                raw, start = block.get("text", ""), block.get("char_start", -1)
                offset = start - pos
                if (rows and len(rows) > 1 and raw and offset >= 0
                        and text[offset:offset+len(raw)] == raw == source["extracted_text"][start:start+len(raw)]):
                    yield rows, _cite(source, page, start, raw)
        pos += len(text) + 2


def numeric(series):
    values, units = [], set()
    for cell in series:
        raw = str(cell).strip()
        if not raw:
            continue
        match = NUMBER.fullmatch(raw)
        if not match:
            return None
        values.append(match[1].replace(",", ""))
        units.add((match[2] or "").replace("％", "%"))
    if len(units) != 1:
        return None
    return values, units.pop()


def summarize(sources, column="", where_column="", equals="", group_by="",
              operator="", threshold="", threshold_unit="", document_numbers=None):
    import duckdb
    import pandas as pd

    stats, warnings = [], []
    # Only fixed SQL on a single validated numeric column in an ephemeral database.
    with duckdb.connect(":memory:", config={"enable_external_access": "false", "threads": "1"}) as con:
        for doc, source in enumerate(sources):
            for number, (rows, cite) in enumerate(table_blocks(source), 1):
                display = document_numbers[doc] if document_numbers else doc+1
                label = f"文档 {display} 表 {number}"
                if number > 8 or len(stats) >= 60:
                    warnings.append(label + " 及后续表格超出分析上限")
                    break
                headers = [str(h).strip() for h in rows[0]]
                if (len(rows) > 2001 or len(headers) > 40 or len(set(headers)) != len(headers)
                        or not all(headers) or any(len(r) != len(headers) for r in rows)
                        or len(cite["quote"]) > 20000):
                    warnings.append(label + " 过大或表头、行列不规则，已跳过")
                    continue
                frame = pd.DataFrame(rows[1:], columns=headers)
                if where_column:
                    if where_column not in headers:
                        warnings.append(label + " 未找到筛选列")
                        continue
                    frame = frame[frame[where_column].astype(str).str.strip() == equals]
                if group_by and (group_by not in headers or group_by == column):
                    warnings.append(label + " 分组列不存在或与统计列重复")
                    continue
                included = 0
                groups = frame.groupby(group_by, sort=False, dropna=False) if group_by else [(None, frame)]
                for group, part in groups:
                    if len(stats) >= 60:
                        break
                    for name in headers:
                        if name == group_by or (column and name != column) or KEY.search(name):
                            continue
                        cleaned = numeric(part[name])
                        if not cleaned:
                            continue
                        values, unit = cleaned
                        if not unit and ("%" in name or "％" in name):
                            unit = "%"
                        empty = len(part) - len(values)
                        if operator:
                            if threshold_unit and threshold_unit != unit and not (
                                    threshold_unit == "元" and not unit and name == "金额"):
                                warnings.append(label + " 的单位与筛选门槛不一致，已跳过")
                                continue
                            fn = {">": comparisons.gt, ">=": comparisons.ge,
                                  "<": comparisons.lt, "<=": comparisons.le}[operator]
                            values = [v for v in values if fn(Decimal(v), Decimal(threshold))]
                            empty = 0
                            if not values:
                                continue
                        con.register("numbers", pd.DataFrame({"amount": values}))
                        total, smallest, largest = con.execute(
                            "SELECT sum(v), min(v), max(v) FROM (SELECT cast(amount AS DECIMAL(28,8)) v FROM numbers)"
                        ).fetchone()
                        con.unregister("numbers")
                        def fmt(n):
                            return format(n.quantize(Decimal("0.00000001")), "f").rstrip("0").rstrip(".")
                        stats.append({"document": doc, "table": number, "column": name, "unit": unit,
                                      "count": len(values), "empty": empty,
                                      "total": fmt(total) if unit != "%" else None, "mean": fmt(total/len(values)),
                                      "group_by": group_by, "group": str(group) if group_by else "",
                                      "operator": operator, "threshold": threshold, "threshold_unit": threshold_unit,
                                      "min": fmt(smallest), "max": fmt(largest), "citation": cite})
                        included += 1
                        if len(stats) >= 60:
                            warnings.append("最多显示 60 列统计")
                            break
                if not included:
                    warnings.append(label + " 未找到满足筛选条件且单位一致的数值列")
    return {"stats": stats, "warnings": warnings, "where": [where_column, equals] if where_column else []}


def percentage_changes(comparison, metrics=()):
    """Only compare the same named percentage with an identical sample description."""
    items = comparison.get("documents", [])
    groups = {}
    for doc in items:
        proof = doc["evidence"]
        data, result = proof.get("data"), proof.get("result")
        if not data or not result or not re.search(r"数据集|dataset", data["quote"], re.I):
            continue
        matches = re.findall(
            r"(?<![a-z-])(准确率|召回率|精确率|accuracy|precision|recall)\s*(?:为|是|[:：=]|was|is|of)?\s*(\d+(?:\.\d+)?)[%％]",
            result["quote"], re.I)
        if len(matches) != 1 or len(re.findall("[%％]", result["quote"])) != 1:
            continue
        metric, value = matches[0]
        if Decimal(value) > 100 or re.search(r"提升|下降|增加|降低|improv|decreas|increas", result["quote"], re.I):
            continue
        normalized = next((k for k, v in METRICS.items() if metric.lower() in (k, v)), metric.lower())
        if metrics and normalized not in metrics:
            continue
        key = (data["quote"].strip(), normalized)
        groups.setdefault(key, []).append((doc["index"], Decimal(value)))
    return [{"base": rows[0][0], "target": index, "metric": metric,
             "difference": format(value - rows[0][1], "f"), "sample": sample}
            for (sample, metric), rows in groups.items() for index, value in rows[1:]]


def workbook(report):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.utils import get_column_letter

    book = Workbook()
    book.remove(book.active)

    def excel_number(value):
        # Excel only preserves 15 significant digits in numeric cells.
        if value is None or len(Decimal(value).as_tuple().digits) > 15:
            return value
        return float(value)

    def sheet(title, widths, headers, rows):
        ws = book.create_sheet(title)
        ws.freeze_panes = "A2"
        for i, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = width
        for row, fields in enumerate([headers, *rows], 1):
            for col, v in enumerate(fields, 1):
                cell = ws.cell(row, col)
                if isinstance(v, str):
                    cell.value = ILLEGAL_CHARACTERS_RE.sub("", v)[:32760]
                    cell.data_type = "s"  # Never allow formulas from documents or user inputs.
                else:
                    cell.value = v
                cell.alignment = Alignment(wrap_text=True, vertical="top")
                cell.font = Font(name="Microsoft YaHei", size=10, bold=row == 1,
                                 color="FFFFFF" if row == 1 else "163553")
                cell.fill = PatternFill("solid", fgColor="164674" if row == 1 else ("EAF3FA" if row % 2 == 0 else "FFFFFF"))
        ws.auto_filter.ref = ws.dimensions

    sheet("任务", [22, 88], ["项目", "内容"], [
        ["任务", report["goal"]], ["处理结果", report["summary"]],
        *[[t["id"], t["objective"] + " · " + ("已通过" if t["status"] == "done" else "未完成")
           + " · " + t["reason"]] for t in report.get("tasks", [])],
        *[[i+1, d["title"] + " · " + d["version_id"]] for i, d in enumerate(report["documents"])],
        *[["注意", w] for w in report["warnings"]]])
    sheet("数值统计", [10, 8, 24, 12, 10, 10, 20, 20, 18, 18, 26],
          ["文档", "表", "列", "单位", "有效数", "空值", "合计", "平均", "最小", "最大", "筛选条件"],
          [[s["document"]+1, s["table"], s["column"], s["unit"], s["count"], s["empty"],
            *[excel_number(s[k]) for k in ("total","mean","min","max")],
            "、".join(filter(None, [" = ".join(s["where"]),
                (s["group_by"] + " = " + s["group"]) if s.get("group_by") else "",
                (s["operator"] + s["threshold"] + s["threshold_unit"]) if s.get("operator") else ""]))]
           for s in report["stats"]])
    sheet("指标差值", [12, 12, 22, 20, 75], ["基准文档", "目标文档", "指标", "差值（百分点）", "相同样本描述，实验设置仍需核对"],
          [[v["base"]+1,v["target"]+1,v["metric"],excel_number(v["difference"]),v["sample"]] for v in report["changes"]])
    sheet("原文证据", [10, 24, 10, 14, 14, 86, 40], ["文档","维度","页","开始","结束","原文","版本"],
          [[e["document"]+1,e["label"],c["page"],c["char_start"],c["char_end"],c["quote"],c["version_id"]]
           for e in report["evidence"] for c in [e["citation"]]])
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()
