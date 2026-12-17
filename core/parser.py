"""提单字段抽取：LLM 结构化输出 + 规则兜底。

设计原则：
- 优先走视觉/文本大模型，用固定 JSON schema 输出，适配任意承运人格式。
- 无 API key 时降级为基于 PyMuPDF 文本 + 标签匹配的规则解析，保证 MVP 可离线跑通。
- 输出统一字段结构，交给 validator 做确定性校验。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

FIELD_SCHEMA = {
    "bol_number": "Bill of Lading Number / B/L No",
    "shipper": "Shipper / exporter（多行地址合并）",
    "consignee": "Consignee（多行地址合并）",
    "notify_party": "Notify party",
    "carrier": "Carrier Name",
    "vessel": "Vessel / Aircraft",
    "voyage": "Voyage / Flight No",
    "port_of_loading": "Port of Loading",
    "port_of_discharge": "Port of Discharge",
    "place_of_delivery": "Place of Delivery",
    "containers": "Container No(s) 列表（可能多个）",
    "seals": "Seal No(s) 列表",
    "container_type": "Container Type",
    "no_of_originals": "No. of original B/L",
    "incoterms": "Incoterms 2020",
    "freight_terms": "Freight Charges (Prepaid/Collect)",
    "shipped_on_board": "Shipped on Board 日期",
    "place_date_issue": "Place and Date of Issue",
    "cargo_rows": "货物明细行：marks, packages, description, net_weight, gross_weight, measurement；如果单据有 Total/合计行，也必须作为一行包含在列表中，并把 description 设为 Total（用于对账）",
}


# 规则兜底用的字段标签模式（覆盖常见提单英文标签及真实承运人变体）
_LABELS = {
    "bol_number": [r"Bill of Lading\s*(?:Number|No\.?)", r"B/L\s*(?:No\.?|Number)?", r"BOL\s*(?:No\.?|Number)?"],
    "shipper": [r"Shipper(?:\s*/\s*exporter)?", r"Shipper / Exporter"],
    "consignee": [r"Consignee", r"Ship-to", r"Ship to"],
    "notify_party": [r"Notify\s*Party", r"^Notify$"],
    "carrier": [r"Carrier\s*Name", r"Carrier"],
    "vessel": [r"Vessel\s*/\s*Aircraft", r"Vessel(?:\s*&\s*Voyage)?"],
    "voyage": [r"Voyage\s*/\s*Flight\s*(?:No\.?)?", r"Voyage(?:\s*(?:No\.?))?", r"Voyage"],
    "port_of_loading": [r"Port of Loading", r"^POL$", r"POL"],
    "port_of_discharge": [r"Port of Disch(?:arge|harge)", r"Port of Discharge", r"^POD$", r"POD"],
    "place_of_delivery": [r"Place of Delivery"],
    "container_type": [r"Container Type"],
    "no_of_originals": [r"No\.\s*of original B/L", r"Number of Originals", r"No\. of Originals"],
    "incoterms": [r"Incoterms®?\s*2020", r"Incoterms®?", r"Incoterms"],
    "freight_terms": [r"Freight\s*(?:Charges|Terms)", r"^Freight$"],
    "shipped_on_board": [r"Shipped on Board"],
    "place_date_issue": [r"Place\s*&\s*Date of Issue", r"Place and Date of Issue"],
}


def extract_text(pdf_path: str | Path) -> str:
    """从 PDF 提取纯文本（数字版 PDF 直接取文本层）。"""
    import pymupdf

    doc = pymupdf.open(str(pdf_path))
    text = "\n".join(page.get_text() for page in doc)
    doc.close()
    return text


def extract_text_with_ocr_fallback(pdf_path: str | Path) -> str:
    """先取文本层；若是扫描件（文本层为空），渲染页面为图片走 OCR。"""
    text = extract_text(pdf_path)
    if text.strip():
        return text
    # 扫描件：渲染每页为图片后 OCR
    import pymupdf
    from core import ocr
    import tempfile

    doc = pymupdf.open(str(pdf_path))
    parts = []
    for page in doc:
        pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2))
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            pix.save(tmp.name)
            img_path = tmp.name
        try:
            parts.append(ocr.image_to_text(Path(img_path)))
        finally:
            Path(img_path).unlink(missing_ok=True)
    doc.close()
    return "\n".join(parts)


def _lab(patterns: list[str]) -> str:
    """把标签模式组合成一个可嵌入匹配的捕获组。"""
    return "(?:" + "|".join(f"(?:{p})" for p in patterns) + ")"


def _find_label_value(lines: list[str], patterns: list[str], max_lines: int = 1) -> str:
    """支持三种布局：
    A) 标签独占一行，值在下一行（ovrseas 模板）
    B) 标签: 值 同行（真实承运人常见）
    C) 一行内「标签: 值   标签2: 值2」，取本标签到下一个已知标签之间的值
    """
    lab = _lab(patterns)

    # "遇到标签就停"的边界词表：不仅含要抽取的字段，还含常见但本产品不抽取的
    # 结构性标签（否则多行地址会把后面的 Pre-Carriage By / Description 等吞进来）。
    _BOUNDARY_EXTRA = [
        r"Pre-?Carriage By", r"Place of Receipt", r"Description of (?:Goods|Packages)",
        r"Gross Weight", r"Net Weight", r"Measurement", r"Marks and Numbers",
        r"No\.? of Packages", r"Number of Packages", r"Total", r"Freight",
        r"Shipper's Reference", r"Carrier's Reference", r"Unique Consignment Ref",
    ]
    any_label = _lab(
        [p for pats in _LABELS.values() for p in pats]
        + [r"Seal No\.?", r"Container No\.?", r"Container No\(s\)"] + _BOUNDARY_EXTRA
    )
    for line in lines:
        m = re.search(rf"(?<!\w){lab}\s*:\s*(.+)$", line, flags=re.I)
        if not m:
            continue
        val = m.group(1).strip()
        # 截断到同行里出现的下一个标签
        nxt = re.search(rf"\s{{2,}}{any_label}\b\s*:", val, flags=re.I)
        if nxt:
            val = val[: nxt.start()].strip()
        return val

    # Pass B2：标签 + 空格 + 值（无冒号），如 "BOL BOL-1048"
    for line in lines:
        m = re.match(rf"(?<!\w){lab}\s+(.+)$", line.strip(), flags=re.I)
        if m:
            val = m.group(1).strip()
            # 值若是纯标签词（如 "Carrier Name" 被拆成 Carrier+Name），跳过
            if re.fullmatch(any_label, val, flags=re.I):
                continue
            # 值太短或只是 "Name/Number/No" 等标签残片，跳过
            if re.fullmatch(r"(?:name|number|no\.?|code|type|date)", val, flags=re.I):
                continue
            # 值里含冒号 → 是另一个 "标签:值" 结构的残片（如 "account: SAMPLE"），跳过
            if ":" in val:
                continue
            # 值以 "/" 开头，或形如 "标签词 / 标签词"（如 Shipper / Exporter 整行是标签），
            # 说明这是标签自身的复合写法而非真实值，应交给 Pass A 取下一行
            if val.startswith("/") or re.fullmatch(
                r"[A-Za-z][A-Za-z ]*\s*/\s*[A-Za-z][A-Za-z ]*", val
            ):
                continue
            nxt = re.search(rf"\s{{2,}}{any_label}\b\s*:", val, flags=re.I)
            if nxt:
                val = val[: nxt.start()].strip()
            return val

    # Pass A：标签独占一行，值在后面 1..max_lines 行
    for i, line in enumerate(lines):
        stripped = line.strip()
        if re.fullmatch(lab, stripped, flags=re.I):
            vals = []
            for j in range(i + 1, min(i + 1 + max_lines, len(lines))):
                v = lines[j].strip()
                if not v:
                    continue
                # 遇到下一个标签就停
                if re.fullmatch(any_label, v, flags=re.I):
                    break
                vals.append(v)
            return " ".join(vals)
    return ""


def parse_with_rules(text: str) -> dict:
    """规则解析：适用于标签独占一行的标准/模板化提单（如 ovrseas 样本）。"""
    lines = [ln for ln in text.splitlines()]
    fields: dict = {k: "" for k in FIELD_SCHEMA}

    # 地址类字段：标签独占行时，地址常跨多行（公司名/街道/城市/国家），
    # 合并到下一个已知标签为止；其余字段仍只取 1 行。
    _ADDRESS_FIELDS = {"shipper", "consignee", "notify_party"}
    for key, patterns in _LABELS.items():
        max_lines = 6 if key in _ADDRESS_FIELDS else 1
        fields[key] = _find_label_value(lines, patterns, max_lines=max_lines)

    # 合并标签 "Vessel / Voyage: EVER GIVEN / 118E" —— 值用 " / " 拆成船名 + 航次
    for i, line in enumerate(lines):
        m = re.search(r"Vessel\s*/\s*Voyage\s*:\s*(.+)$", line, flags=re.I)
        if m:
            parts = [p.strip() for p in m.group(1).split("/")]
            fields["vessel"] = parts[0] if parts else ""
            if len(parts) > 1 and not fields.get("voyage"):
                fields["voyage"] = parts[1]
            break

    # Container Type 的值形如 40' HC / 20' GP，单独识别，避免误取集装箱号
    for i, line in enumerate(lines):
        if re.match(r"^Container Type$", line.strip(), flags=re.I):
            for j in range(i + 1, min(i + 5, len(lines))):
                v = lines[j].strip()
                if re.match(r"^\d{2}'\s*[A-Z]{2,3}$", v):
                    fields["container_type"] = v
                    break
            break

    # 多值字段：集装箱号 —— 严格 ISO 6346 格式（4 字母 + 6 数字 + 1 校验位 = 11 位）
    # 排除出现在 "SEAL NO" 标签后的值，避免把封号误当集装箱号
    container_re = re.compile(r"\b([A-Z]{4}\s?\d{7})\b")
    containers = container_re.findall(text.upper())

    # 找出被标注为 SEAL 的编号；仅当它不是合法 ISO 集装箱号时才从 containers 剔除
    # （有些单证会把第二个集装箱误标在 SEAL 栏，凡是 4字母+7数字的一律保留为集装箱）
    def looks_like_container(code: str) -> bool:
        return bool(re.fullmatch(r"[A-Z]{4}\d{7}", code.replace(" ", "")))

    seal_marked = set()
    seal_re = re.compile(r"SEAL\s*(?:NO\.?\s*)?:?\s*([A-Z0-9-]{4,20})", flags=re.I)
    for m in seal_re.finditer(text):
        val = m.group(1).strip().upper()
        if not looks_like_container(val):
            seal_marked.add(val)

    fields["containers"] = [
        c.replace(" ", "") for c in containers if c.replace(" ", "") not in seal_marked
    ]

    # 封号：常见 ALPHA+数字，取 Seal No(s) 后面几行里像编号的
    seal_re = re.compile(r"\b[A-Z]{2,4}\d{3,8}\b")
    all_codes = seal_re.findall(text)
    fields["seals"] = [c for c in all_codes if c.replace(" ", "") not in fields["containers"]][:5]

    # 封号：仅在出现明确 Seal 标签时才取其后值；不再全篇正则瞎猜（避免把 B/L 号当封号）
    fields["seals"] = []
    for i, line in enumerate(lines):
        if re.match(r"^Seal No\(?s?\)?$", line.strip(), flags=re.I):
            for j in range(i + 1, min(i + 4, len(lines))):
                v = lines[j].strip()
                if re.match(r"^[A-Z0-9-]{4,20}$", v) and not re.match(r"^\d[\d,]*\.", v):
                    fields["seals"].append(v)
            break

    # 货物明细：抓取 "数字,xxx.xx" 形态的重量行，做粗解析
    num_re = re.compile(r"^\d[\d,]*\.\d{1,3}$")
    numerics = [ln.strip() for ln in lines if num_re.match(ln.strip())]
    rows = []

    def to_f(x):
        try:
            return float(x.replace(",", ""))
        except ValueError:
            return None

    # 每 3 个数字一组（净重/毛重/体积）。最后一组若紧邻 Total 标签则标记为合计行。
    groups = [numerics[i:i + 3] for i in range(0, len(numerics) - 2, 3)]
    total_line_idx = next(
        (i for i, l in enumerate(lines) if l.strip().lower() in {"total", "totals", "合计", "总计"}),
        None,
    )
    for gi, g in enumerate(groups):
        row = {
            "description": "",
            "net_weight": to_f(g[0]),
            "gross_weight": to_f(g[1]),
            "measurement": to_f(g[2]),
            "is_total": False,
        }
        # 若该组是最后一组，且文本里存在 Total 标签，视为合计行
        if gi == len(groups) - 1 and total_line_idx is not None:
            row["is_total"] = True
            row["description"] = "Total"
        rows.append(row)
    fields["cargo_rows"] = rows

    # 单据子类型：海运(有港口) / 陆运(无港口)
    fields["doc_type"] = "ocean" if (fields.get("port_of_loading") or fields.get("vessel")) else "road"
    fields["_source"] = "rules"
    return fields


def parse_with_llm(text: str, api_config: dict | None = None) -> dict:
    """LLM 解析：调用兼容 OpenAI 接口的模型，按 JSON schema 输出。

    api_config 需含: base_url, api_key, model。未配置时抛 ValueError 由调用方降级。
    """
    if not api_config or not api_config.get("api_key"):
        raise ValueError("no llm api_config")

    import urllib.request

    schema_desc = "\n".join(f"- {k}: {v}" for k, v in FIELD_SCHEMA.items())
    prompt = (
        "你是海运提单数据抽取助手。请从下面的提单文本中抽取字段，"
        "只输出 JSON（不要解释），字段如下：\n" + schema_desc + "\n\n提单文本：\n" + text[:12000]
    )
    payload = {
        "model": api_config["model"],
        "messages": [
            {"role": "system", "content": "你是结构化数据抽取器，只输出合法 JSON。"},
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        api_config["base_url"].rstrip("/") + "/chat/completions",
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_config['api_key']}",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    fields = json.loads(content)
    fields["_source"] = "llm"
    return fields


def parse(text: str, api_config: dict | None = None) -> dict:
    """统一入口：优先 LLM，失败/未配置则规则解析；出口统一做规范化。

    规范化（core.normalize）把 LLM 的「看着对、类型错」输出收敛成确定结构：
    字符串箱号→列表、占位符→空、带单位重量→float、'false'→bool。
    这样下游 validator / exporter 只面对一种可靠形态（第4轮优化）。
    """
    from core import normalize

    fields: dict
    if api_config and api_config.get("api_key"):
        try:
            fields = parse_with_llm(text, api_config)
        except Exception:
            fields = parse_with_rules(text)
    else:
        fields = parse_with_rules(text)
    return normalize.normalize_fields(fields)
