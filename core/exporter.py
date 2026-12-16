"""导出为 Excel / CSV / JSON。"""

from __future__ import annotations

import csv
import json
from pathlib import Path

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


def _flatten(fields: dict, validation: dict) -> dict:
    out = {FIELD_LABELS.get(k, k): fields.get(k, "") for k in FIELD_LABELS}
    out["Containers"] = ", ".join(fields.get("containers") or [])
    out["Seals"] = ", ".join(fields.get("seals") or [])
    out["Validation"] = validation.get("overall", "")
    out["Validation Detail"] = validation.get("summary", "")
    return out


def to_json(fields: dict, validation: dict) -> str:
    return json.dumps(
        {"fields": fields, "validation": validation}, ensure_ascii=False, indent=2
    )


def to_csv(fields: dict, validation: dict, target) -> None:
    """target 可为文件路径或已打开的文本/字节流。"""
    import io

    flat = _flatten(fields, validation)
    rows = [["Field", "Value"]] + [[k, v] for k, v in flat.items()]

    if isinstance(target, io.BytesIO):
        # 写文本到字节流：用 StringIO 中转，追加 BOM
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerows(rows)
        target.write(("\ufeff" + sio.getvalue()).encode("utf-8"))
        return

    with open(target, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerows(rows)


def to_excel(fields: dict, validation: dict, path: str | Path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    flat = _flatten(fields, validation)
    wb = Workbook()
    ws = wb.active
    ws.title = "BOL Data"
    ws.append(["Field", "Value"])
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="DDEBF7")
    for k, v in flat.items():
        ws.append([k, v])

    # 校验明细区块
    ws2 = wb.create_sheet("Validation")
    ws2.append(["Check", "Status", "Detail"])
    for c in ws2[1]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="DDEBF7")
    overall = validation.get("overall")
    ws2.append(["Overall", overall, validation.get("summary", "")])
    for c in validation.get("containers", []):
        ws2.append(["Container " + c["value"], c["status"], c["message"]])
    w = validation.get("weights", {})
    ws2.append(["Weights", w.get("status", ""), w.get("message", "") or "; ".join(w.get("issues", []))])
    r = validation.get("required", {})
    ws2.append(["Required fields", r.get("status", ""), r.get("message", "")])

    ws.column_dimensions["A"].width = 24
    ws.column_dimensions["B"].width = 60
    ws2.column_dimensions["A"].width = 26
    ws2.column_dimensions["B"].width = 22
    ws2.column_dimensions["C"].width = 60
    wb.save(path)
