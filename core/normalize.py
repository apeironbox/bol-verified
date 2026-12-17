"""LLM 输出规范化层 —— 把大模型的「看着对、类型错」输出收敛成确定结构。

设计依据：能写成检查器的规则就别只写进提示词（A-2026-A0QCFE）。
不去要求 LLM 乖乖输出干净 JSON，而是拿到结果后用确定性代码清洗，
让下游 validator / exporter 只面对一种可靠的数据形态。

清洗范围：
- containers / seals：字符串 → 列表（防止一个箱号被迭代成 11 个字符）
- 占位符（N/A、-、null、无…）→ 空字符串（防止必填校验形同虚设）
- 重量/体积（"2,800.00 KGS" / "6.5 CBM"）→ float（并保留负号供异常检测）
- is_total（"false"/"true"）→ bool（防止明细行被误判为合计行）
"""
from __future__ import annotations

import re

_PLACEHOLDERS = {
    "", "-", "--", "---", "n/a", "n.a.", "na", "null", "none", "nil",
    "无", "not available", "n.a", "tbd", "unknown", "nan",
}


def clean_placeholder(v):
    """把代表「空」的占位符统一成空字符串；真实值原样保留。"""
    if v is None:
        return ""
    if isinstance(v, str):
        s = v.strip()
        return "" if s.lower() in _PLACEHOLDERS else s
    return v


def normalize_container_list(v) -> list[str]:
    """集装箱/封号字段统一为字符串列表。

    LLM 常见错误：返回单个字符串 "MSKU1234567" 而非列表，
    下游 `for c in containers` 会把每个字母当一个集装箱号。
    """
    if v is None:
        return []
    if isinstance(v, str):
        parts = re.split(r"[,;/]", v)
    elif isinstance(v, (list, tuple, set)):
        parts = list(v)
    else:
        parts = [v]
    out = []
    for p in parts:
        if p is None:
            continue
        s = "".join(str(p).split()).upper()  # 去所有空白 + 转大写
        if s:
            out.append(s)
    return out


def normalize_number(v):
    """从带单位/千分位的值里取出数值；取不到返回 None。保留负号。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if not isinstance(v, str):
        return None
    m = re.search(r"(-?\d[\d,]*(?:\.\d+)?)", v.strip())
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def normalize_bool(v) -> bool:
    """把 'false'/'true'/'yes'/'0' 等转成真正的 bool。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in {"true", "yes", "y", "1"}:
            return True
        if s in {"false", "no", "n", "0", ""}:
            return False
    return bool(v)


def normalize_cargo_rows(rows) -> list[dict]:
    """货物明细：数值字段转 float、is_total 转 bool、占位符清空。"""
    if not isinstance(rows, list):
        return []
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        nr = dict(r)
        for f in ("net_weight", "gross_weight", "measurement"):
            if f in nr:
                nr[f] = normalize_number(nr[f])
        if "is_total" in nr:
            nr["is_total"] = normalize_bool(nr["is_total"])
        for f in ("marks", "packages", "description"):
            if f in nr:
                nr[f] = clean_placeholder(nr[f])
        out.append(nr)
    return out


def normalize_fields(fields: dict) -> dict:
    """整字段规范化入口。不修改入参，返回新 dict。"""
    if not isinstance(fields, dict):
        return {}
    out = dict(fields)
    skip = {"containers", "seals", "cargo_rows", "doc_type", "_source"}
    for k, v in out.items():
        if k not in skip:
            out[k] = clean_placeholder(v)
    out["containers"] = normalize_container_list(out.get("containers"))
    out["seals"] = normalize_container_list(out.get("seals"))
    out["cargo_rows"] = normalize_cargo_rows(out.get("cargo_rows"))
    return out
