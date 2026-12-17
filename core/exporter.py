"""导出为 Excel / CSV / JSON。

导出必须包含货物明细（cargo_rows）——这是用户下载表格的核心目的。
"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from core import normalize

FIELD_LABELS = {
    "bol_number": "B/L Number",
    "shipper": "Shipper",
    "consignee": "Consignee",
    "notify_party": "Notify Party",
    "carrier": "Carrier",
    "vessel": "Vessel",
    "voyage": "Voyage",
    "port_of_loading": "Port of Loading",
    "port_of_discharge": "Port of Discharge",
    "place_of_delivery": "Place of Delivery",
    "container_type": "Container Type",
    "no_of_originals": "No. of Original B/L",
    "incoterms": "Incoterms",
    "freight_terms": "Freight Terms",
    "shipped_on_board": "Shipped on Board",
    "place_date_issue": "Place & Date of Issue",
}

CARGO_COLS = [
    ("marks", "Marks"),
    ("packages", "Packages"),
    ("description", "Description"),
    ("net_weight", "Net Weight"),
    ("gross_weight", "Gross Weight"),
    ("measurement", "Measurement"),
    ("is_total", "Is Total"),
]


def _flatten(fields: dict, validation: dict) -> dict:
    out = {FIELD_LABELS.get(k, k): fields.get(k, "") for k in FIELD_LABELS}
    # 第5轮：字符串箱号归一化成列表，否则 ", ".join 会把箱号拆成 "M, S, K, U..."
    out["Containers"] = ", ".join(normalize.normalize_container_list(fields.get("containers")))
    out["Seals"] = ", ".join(normalize.normalize_container_list(fields.get("seals")))
    out["Validation"] = validation.get("overall", "")
    out["Validation Detail"] = validation.get("summary", "")
    return out


def _cargo_table(fields: dict) -> list[list]:
    """货物明细表格（含表头）；无明细时返回空列表。"""
    rows = fields.get("cargo_rows") or []
    if not rows:
        return []
    out = [[label for _, label in CARGO_COLS]]
    for r in rows:
        out.append([r.get(key, "") for key, _ in CARGO_COLS])
    return out


def to_json(fields: dict, validation: dict) -> str:
    return json.dumps(
        {"fields": fields, "validation": validation}, ensure_ascii=False, indent=2
    )


def _write_csv_rows(rows: list[list], buf) -> None:
    """把行写入 CSV：支持 StringIO / BytesIO / 文件路径。"""
    if isinstance(buf, io.BytesIO):
        sio = io.StringIO()
        csv.writer(sio).writerows(rows)
        buf.write(("\ufeff" + sio.getvalue()).encode("utf-8"))
    elif isinstance(buf, io.StringIO):
        csv.writer(buf).writerows(rows)
    else:
        with open(buf, "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerows(rows)


def to_csv(fields: dict, validation: dict, buf) -> None:
    """基础字段 → 货物明细 → 校验结果，三段式 CSV。"""
    flat = _flatten(fields, validation)
    rows: list[list] = [["Field", "Value"]] + [[k, v] for k, v in flat.items()]
    cargo = _cargo_table(fields)
    if cargo:
        rows.append([])
        rows.append(["CARGO DETAILS"])
        rows.extend(cargo)
    rows.append([])
    rows.append(["VALIDATION"])
    rows.append(["Overall", validation.get("overall", "")])
    for c in validation.get("containers", []):
        rows.append([f"Container {c['value']}", f"{c['status']}: {c['message']}"])
    w = validation.get("weights", {})
    rows.append(["Weights", f"{w.get('status', '')}: {w.get('message', '') or '; '.join(w.get('issues', []))}"])
    r = validation.get("required", {})
    rows.append(["Required fields", f"{r.get('status', '')}: {r.get('message', '')}"])
    _write_csv_rows(rows, buf)


def to_excel(fields: dict, validation: dict, buf) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "BOL Data"
    ws.append(["Field", "Value"])
    for k, v in _flatten(fields, validation).items():
        ws.append([k, v])

    # 货物明细独立 sheet —— 用户下载表格的核心数据
    cargo = _cargo_table(fields)
    if cargo:
        wc = wb.create_sheet("Cargo")
        for row in cargo:
            wc.append(row)
        for c in wc[1]:
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor="DDEBF7")

    # 校验明细区块
    ws2 = wb.create_sheet("Validation")
    ws2.append(["Check", "Status", "Detail"])
    overall = validation.get("overall")
    ws2.append(["Overall", overall, validation.get("summary", "")])
    for c in validation.get("containers", []):
        ws2.append(["Container " + c["value"], c["status"], c["message"]])
    w = validation.get("weights", {})
    ws2.append(["Weights", w.get("status", ""), w.get("message", "") or "; ".join(w.get("issues", []))])
    r = validation.get("required", {})
    ws2.append(["Required fields", r.get("status", ""), r.get("message", "")])

    for sheet in wb:
        for cell in sheet[1]:
            if cell.value is not None:
                cell.font = Font(bold=True)
    ws.column_dimensions["A"].width = 24
    ws.column_dimensions["B"].width = 60
    ws2.column_dimensions["A"].width = 26
    ws2.column_dimensions["B"].width = 22
    ws2.column_dimensions["C"].width = 60
    if cargo:
        for i, (_, label) in enumerate(CARGO_COLS, 1):
            wc.column_dimensions[chr(64 + i)].width = max(14, len(label) + 4)
    wb.save(buf)
