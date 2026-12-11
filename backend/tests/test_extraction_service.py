"""事实抽取回归测试，覆盖合同期限与付款期限的字段边界。"""

import pytest

from app.services.extraction_service import contract_amount_evidence, extract_facts


def test_payment_period_is_not_contract_duration() -> None:
    """付款期限出现时不应填充合同存续期限。"""

    facts = extract_facts(
        "1. Payment Terms\nPayment is due within 30 days after acceptance."
    )

    assert facts["payment_days"] == 30
    assert facts["duration_days"] is None
    assert "duration_days" in facts["missing_fields"]


def test_explicit_contract_duration_is_normalized_separately() -> None:
    """显式合同期限和付款期限应分别抽取并换算为天数。"""

    facts = extract_facts(
        "Contract term: 2 years. Payment terms: 30 days after acceptance."
    )

    assert facts["duration_days"] == 730
    assert facts["payment_days"] == 30


@pytest.mark.parametrize(("text", "expected"), [
    ("履约保证金金额为10万元。合同金额为100万元。", 1_000_000),
    ("履约保证金金额为10万元。分项总价为90万元。", None),
    ("第一标包合同金额为10万元。分项合同总价为90万元。", None),
    ("第一标包 | 合同总价 | 100万元整", None),
    ("本合同总价为100万元。合同金额为人民币1,000,000元。", 1_000_000),
    ("合同金额 | 100万元整", 1_000_000),
    ("合同金额为人民币1 0 0 0 元。", None),
    ("合同总价为0.07万元。合同金额为700元。", 700),
    ("合同金额为100万元。合同总价为120万元。", None),
    ("合同总价为100万元，实际金额以补充协议为准。", None),
    ("合同总价为100万元\n最终金额以补充协议为准。", None),
    ("合同总价为100万元。合同金额调整为120万元。", None),
    ("本合同总价不得超过100万元。", None),
    ("合同总价为100万元/年。", None),
    ("合同总价：100,000", None),
    ("合同总价为100,000美元。", None),
    ("合同总价为100万元。合同金额为100,000美元。", None),
    ("合同总价为１００万元（大写：壹佰万元整）。", 1_000_000),
    ("合同金额（小写）：1000000。", None),
    ("合同金额小写：1000000\n\n大写：壹佰万元整", 1_000_000),
    ("合同金额 | 小写 | 1,000 | 大写 | 壹仟元整", 1_000),
    ("本合同价款（或者报酬）：\n人民币壹仟伍佰元零叁分（¥1,500.03）", 1_500.03),
    ("合同总价为一百万元。", 1_000_000),
    ("合同总价为一百零二十万元。", None),
    ("合同总价为100万元（大写：壹佰贰拾万元整）。", None),
    ("合同金额小写：1000000\n\n大写：壹佰贰拾万元整", None),
])
def test_amount_requires_an_unambiguous_contract_total(text, expected):
    assert extract_facts(text)["amount"] == expected


def test_amount_evidence_preserves_condition_and_original_offsets():
    """表述跨行时保留原来的全角符号、条件与金额位置。"""

    clause = "在乙方提供约定服务的前提下，本合同总金额为\n\n１００元（小写）壹佰元整（大写）。"
    header = "合同价格\n\n"
    source = header + clause + "\n\n付款另行约定。"
    evidence = contract_amount_evidence(source)
    assert evidence is not None
    amount, = evidence
    assert amount.value == 100 and amount.start == len(header)
    assert source[amount.start:amount.end] == clause


def test_payment_keeps_trigger_unit_and_installment_context():
    text = "首付款：合同生效后5个工作日内支付。尾款：验收合格后30个自然日内付款。"
    result = extract_facts(text)
    assert result["payment_days"] is None
    assert [
        (term["trigger"], term["value"], term["unit"], term["installment"])
        for term in result["payment_schedule"]
    ] == [("合同生效后", 5, "个工作日", True), ("验收合格后", 30, "个自然日", True)]
    assert all(term["quote"] in text for term in result["payment_schedule"])
    assert extract_facts("付款期限为2个月。")["payment_days"] is None
    assert extract_facts("付款期限为70个工作日。")["payment_days"] is None
    assert extract_facts("验收合格后30个自然日内付款。")["payment_days"] == 30
    assert extract_facts("收到发票并验收合格后30日内付款。")["payment_days"] is None
    assert extract_facts("付款期限为90日。尾款付款时间另行约定。")["payment_days"] is None


@pytest.mark.parametrize("text", ["合同约定不承担无限责任。", "若发生重大违约，甲方可解除合同。"])
def test_risk_level_requires_an_explicit_classification(text):
    assert extract_facts(text)["risk"] is None
