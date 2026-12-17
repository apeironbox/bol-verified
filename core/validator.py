"""确定性校验规则 —— 产品的护城河（AI 会读错，规则不会）。

第5轮优化：校验入口自身做防御性归一化。即使调用方绕过 parser 的规范化层，
直接把 LLM 脏数据（字符串箱号/占位符/带单位重量/'false'字符串）传进来，
也不会产出「11 个假集装箱异常」这类静默错误。
"""
from core import normalize

# ISO 6346: 集装箱号校验位算法
# 字母取值规则：A=10, B=12, C=13 ... 每 11 跳过一次（即不含 11 的倍数）
_LETTER_VALUES = {}
_v = 10
for _ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    if _v % 11 == 0:
        _v += 1
    _LETTER_VALUES[_ch] = _v
    _v += 1


def iso6346_check_digit(container_no: str) -> int | None:
    """返回集装箱号前 10 位计算出的校验位（0-9）；输入非法返回 None。"""
    s = "".join(container_no.upper().split())
    # 标准格式：4 位字母 + 6 位数字 + 1 位校验 = 11 位
    if len(s) != 11 or not s[:4].isalpha() or not s[4:].isdigit():
        return None
    total = 0
    for i, ch in enumerate(s[:10]):
        value = _LETTER_VALUES[ch] if ch.isalpha() else int(ch)
        total += value * (2 ** i)
    return (total % 11) % 10


def validate_container(container_no: str) -> dict:
    """校验单个集装箱号，返回结构化结果。"""
    s = "".join(container_no.upper().split())
    computed = iso6346_check_digit(s)
    if computed is None:
        return {
            "value": container_no,
            "valid": False,
            "status": "FORMAT_ERROR",
            "computed_check_digit": None,
            "message": "格式不符：应为 4 位字母 + 6 位数字 + 1 位校验位（共 11 位）",
        }
    stated = int(s[10])
    valid = computed == stated
    return {
        "value": s,
        "valid": valid,
        "status": "OK" if valid else "CHECK_DIGIT_MISMATCH",
        "computed_check_digit": computed,
        "stated_check_digit": stated,
        "message": (
            "校验通过"
            if valid
            else f"校验位错误：标示 {stated}，按 ISO 6346 应为 {computed}"
        ),
    }


def _to_number(v):
    """LLM 常把重量抽成带逗号/单位的值（如 "2,800.00 KGS"），统一转 float。

    第5轮：改用 normalize.normalize_number，兼顾千分位、单位后缀、负号。
    """
    return normalize.normalize_number(v)


def _as_bool(v) -> bool:
    """第5轮：is_total 可能是字符串 'false'/'true'，统一转 bool。"""
    return normalize.normalize_bool(v)


def _present(v) -> bool:
    """第5轮：N/A / - / null 等占位符视为「字段缺失」。"""
    return bool(normalize.clean_placeholder(v))


def _is_total_row(row: dict) -> bool:
    """识别合计行（可能是 description='Total'，或由解析器打标记）。

    第5轮：is_total 用 _as_bool，否则字符串 'false' 会被 bool('false') 误判为 True。
    """
    desc = str(row.get("description", "")).strip().lower()
    return desc in {"total", "totals", "合计", "总计"} or _as_bool(row.get("is_total"))


def validate_weights(rows: list[dict]) -> dict:
    """核对明细行毛重/净重/体积之和与合计行是否一致（容差 0.01）。

    关键：必须把 Total 合计行从明细中排除，否则会变成「合计行自己跟自己比」的假通过。
    只有同时存在 >=2 条真实明细 AND 一条合计行时，才执行对账；否则标记 NOT_CHECKED。
    """
    result = {"status": "NOT_CHECKED", "issues": [], "checked": False, "reason": ""}

    rows = [{**r, **{f: _to_number(r.get(f)) for f in ("gross_weight", "net_weight", "measurement")}} for r in rows]
    detail_rows = [r for r in rows if not _is_total_row(r) and r.get("gross_weight") is not None]
    total_row = next((r for r in rows if _is_total_row(r)), None)

    # 负数重量是物理上不可能的异常，无论能否对账都要抓出来
    negative_rows = [
        (i, f)
        for i, r in enumerate(rows)
        if not _is_total_row(r)
        for f in ("gross_weight", "net_weight", "measurement")
        if isinstance(r.get(f), (int, float)) and r[f] < 0
    ]
    if negative_rows:
        result["status"] = "MISMATCH"
        result["issues"].extend(
            f"明细第 {i+1} 行 {f} 为负数（{v}），不合常理" for i, f in negative_rows
            for v in [rows[i][f]]
        )

    if len(detail_rows) < 2:
        result["reason"] = result["reason"] or "不足 2 条真实明细，无法对账"
        return result
    if not total_row or total_row.get("gross_weight") is None:
        result["reason"] = result["reason"] or "未识别到合计行，无法对账"
        return result

    result["checked"] = True
    if result["status"] != "MISMATCH":
        result["status"] = "OK"
    result["detail_count"] = len(detail_rows)

    for field in ("gross_weight", "net_weight", "measurement"):
        parts = [r[field] for r in detail_rows if r.get(field) is not None]
        stated = total_row.get(field)
        if not parts or stated is None:
            continue
        detail_sum = round(sum(parts), 2)
        if abs(detail_sum - stated) > 0.01:
            result["status"] = "MISMATCH"
            result["issues"].append(
                f"{field}: 明细合计 {detail_sum} 与合计行 {stated} 不一致（差 {round(detail_sum - stated, 2)}）"
            )

    if result["status"] == "OK":
        result["message"] = f"{len(detail_rows)} 条明细的重量/体积之和与合计行一致"
    return result


def infer_doc_type(fields: dict) -> str:
    """根据字段内容推断单据类型，不依赖解析器是否输出 doc_type。

    这样规则模式和 LLM 模式校验口径一致：有港口/船名/集装箱 → 海运，否则陆运。
    """
    explicit = fields.get("doc_type")
    if explicit in ("ocean", "road"):
        return explicit
    ocean_signals = any(
        fields.get(k)
        for k in ("port_of_loading", "port_of_discharge", "vessel", "voyage", "containers")
    )
    return "ocean" if ocean_signals else "road"


def validate_required(fields: dict) -> dict:
    """检查关键字段。按单据子类型区分：海运必须有港口，陆运不需要。"""
    common = ["bol_number", "shipper", "consignee"]
    doc_type = infer_doc_type(fields)
    if doc_type == "ocean":
        required = common + ["port_of_loading", "port_of_discharge"]
    else:
        required = common  # 陆运/直运 BOL 通常没有港口、船名、集装箱
    missing = [k for k in required if not _present(fields.get(k))]
    return {
        "status": "OK" if not missing else "MISSING_FIELDS",
        "doc_type": doc_type,
        "missing": missing,
        "message": "关键字段齐全" if not missing else f"缺少字段：{', '.join(missing)}",
    }


def run_all_validations(fields: dict) -> dict:
    """汇总所有校验，产出整体状态与逐项明细。"""
    # 第5轮：字符串箱号归一化成列表，否则一个 11 位箱号会被迭代成 11 个字符
    containers = normalize.normalize_container_list(fields.get("containers"))
    container_results = [validate_container(c) for c in containers if c]
    weight_result = validate_weights(fields.get("cargo_rows") or [])
    # 回填推断类型，保证 LLM 模式下导出的 doc_type 也与规则模式一致
    fields["doc_type"] = infer_doc_type(fields)
    required_result = validate_required(fields)

    bad_containers = [r for r in container_results if not r["valid"]]
    if bad_containers or weight_result["status"] == "MISMATCH" or required_result["status"] != "OK":
        overall = "NEEDS_REVIEW"
    else:
        overall = "PASSED"

    return {
        "overall": overall,
        "containers": container_results,
        "containers_valid": not bad_containers,
        "weights": weight_result,
        "required": required_result,
        "summary": _build_summary(overall, container_results, weight_result, required_result),
    }


def _build_summary(overall, containers, weights, required) -> str:
    parts = []
    if containers:
        bad = [c for c in containers if not c["valid"]]
        parts.append(
            f"集装箱 {len(containers)} 个，{'全部通过' if not bad else f'{len(bad)} 个异常'}"
        )
    if weights.get("checked"):
        parts.append("重量/体积对账" + ("通过" if weights["status"] == "OK" else "异常"))
    parts.append(required["message"])
    return "；".join(parts) if parts else "无校验项"
