"""把模型输出转成领域字段的适配层。

职责边界：只做「拼提示词 → 调模型 → 解析 JSON → 按模板拍平字段」，不做页面分段、
不做核对。页面分段在 collector，核对在 consistency。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.agent.output_validation import (
    validate_classification,
    validate_house,
    validate_manifest,
    validate_manifest_empty_review,
)
from app.prompts.loader import (
    load_house_bill_extraction_prompt,
    load_house_zoom_prompt,
    load_manifest_empty_verification_prompt,
    load_manifest_extraction_prompt,
    load_page_transcription_prompt,
    load_segment_classification_prompt,
)
from app.schemas.documents import PageRecord
from app.schemas.fields import (
    CORE_HOUSE_KEYS,
    HAWB_UNRECOGNIZED,
    HOUSE_FIELD_KEYS,
    HOUSE_KEY_BY_COMPARE_KEY,
    MANIFEST_FIELD_KEYS,
    PARTY_FIELD_NAMES,
    PARTY_GROUPS,
    PARTY_INTERFACE_KEYS,
    flatten_party_fields,
)
from app.service.normalizers import normalize_hawb, normalize_mawb, normalize_phone
from app.service.ports import normalize_port_fields

logger = logging.getLogger(__name__)

PAGE_HEADER = "<<<PAGE {index}>>>"

# 分单页会同时带「局部精读 + 整页转写」，上限放宽；仍保留截断防止超长页打爆上下文
MAX_PAGE_CHARS = 12000
_EXPLICIT_HOUSE_ROW = re.compile(r"^\s*(?:\|\s*)?H\s*\|", re.IGNORECASE | re.MULTILINE)
_MANIFEST_EMPTY_QUOTE = re.compile(
    r"\b(?:HAWB|AWB|MAWB|MASTER|TOTAL)\b|(?:^|\|)\s*[MT]\s*\||分单号|主单号|汇总|合计",
    re.IGNORECASE,
)

# 标准键保持「舱单 / 核对口径」；分单接口名（mdg/zdpiece…）作为别名，
# 分单归一化时再统一改写成接口字段名，避免舱单字段被分单命名吃掉。
FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    # 主单号：分单接口名就叫 mawb，模型也可能写成 master_awb / 主单号
    "mawb": ("mawb_no", "master_awb", "master_air_waybill_no", "master_bill_no", "主单号"),
    "hawb_no": ("hawb", "hawbno", "hawb_number", "house_no", "house_bill_no", "分单号"),
    "sfg": ("origin_port", "origin", "pol", "origin_airport", "始发港", "起运港"),
    "dest_port": ("mdg", "destination", "dest", "pod", "destination_airport", "目的港"),
    "hbh": ("flight_no", "flight", "flight_number", "flt", "航班号"),
    "hbrq": ("flight_date", "date", "etd", "departure_date", "航班日期"),
    "pieces": ("zdpiece", "rcp_pieces", "pieces_rcp", "pcs", "piece", "件数"),
    "weight": ("zdweight", "rcp_gross_weight", "rcp_weight", "gross_weight", "重量", "毛重"),
    "volume": ("zdvolume", "rcp_volume", "declared_volume", "cbm", "体积"),
    "currency": ("currency_code", "ccy", "币种", "货币"),
    "handlinginfo": ("handling_info", "handling_information", "handling", "操作信息", "处理信息"),
    "ratelevel": ("rate_class", "rateclass", "class", "运价类别"),
    "rate": ("rate_charge", "unit_price", "unitprice", "单价"),
    "ratetotal": ("rate_total", "total", "total_charge", "amount", "总价", "总额"),
    "pm": (
        "goods_description",
        "goods",
        "nature_and_quantity_of_goods",
        "description",
        "品名",
        "货物描述",
    ),
}

# 舱单里「总运单汇总行」的行类型标记：这些行不产出分单
_MASTER_ROW_TYPES = frozenset(
    {"M", "MAWB", "MASTER", "T", "TOTAL", "主单", "总单", "合计", "汇总"}
)

_HOUSE_ROW_TYPES = frozenset({"H", "HAWB", "HOUSE", "分单"})
_MANIFEST_DETAIL_FIELDS = (
    "pieces",
    "weight",
    "volume",
    "pm",
    *PARTY_INTERFACE_KEYS["shipper"].values(),
    *PARTY_INTERFACE_KEYS["consignee"].values(),
)

# 汇总行的品名特征：没有分单号、品名又是「随附舱单/拼装」这类说明时按汇总行跳过
_SUMMARY_PM_MARKERS = ("ATTACHED MANIFEST", "CONSOLIDATION")


def _looks_like_summary_row(canonical: dict[str, Any]) -> bool:
    text = str(canonical.get("pm") or "").upper()
    return any(marker in text for marker in _SUMMARY_PM_MARKERS)


NESTED_PARTY_ALIASES: dict[str, tuple[str, ...]] = {
    "name": ("company", "company_name", "companyname", "名称"),
    "address": ("addr", "地址"),
    "city": ("city_name", "城市", "城市名称"),
    "postal_code": ("postcode", "zip", "zipcode", "postal", "邮编", "邮政编码"),
    "country": (
        "country_code",
        "countrycode",
        "country_name",
        "nation",
        "国家",
        "国家二字码",
        "国家代码",
    ),
    "state": ("province", "state_name", "州", "州名", "省", "省份"),
    "contact": ("contact_person", "contactperson", "attn", "attention", "联系人"),
    "phone": ("tel", "telephone", "mobile", "phone_no", "cell", "电话", "手机号"),
    "email": ("mail", "e-mail", "邮箱"),
    "fax": ("fax_no", "faxno", "传真", "传真号"),
}

_PARTY_CN = {"shipper": "发货人", "consignee": "收货人"}

PARTY_ALIASES: dict[str, tuple[str, ...]] = {
    f"{party}_{name}": (*alias, PARTY_INTERFACE_KEYS[party][name])
    for party, cn in _PARTY_CN.items()
    for name, alias in (
        ("name", (f"{party}_name", f"{party}_company", f"{party}_company_name", cn, f"{cn}名称")),
        ("address", (f"{party}_address", f"{party}_addr", f"{cn}地址")),
        ("city", (f"{party}_city", f"{party}_city_name", f"{cn}城市", f"{cn}城市名称")),
        ("postal_code", (f"{party}_postal_code", f"{party}_postcode", f"{party}_zip", f"{cn}邮编")),
        (
            "country",
            (
                f"{party}_country",
                f"{party}_country_code",
                f"{party}_companycode",
                f"{cn}国家",
                f"{cn}国家二字码",
            ),
        ),
        ("state", (f"{party}_state", f"{party}_province", f"{cn}州名", f"{cn}省份")),
        (
            "contact",
            (f"{party}_contact", f"{party}_contact_person", f"{party}_attn", f"{cn}联系人"),
        ),
        (
            "phone",
            (f"{party}_phone", f"{party}_tel", f"{party}_mobile", f"{cn}电话", f"{cn}手机号"),
        ),
        ("email", (f"{party}_email", f"{party}_mail", f"{cn}邮箱")),
        ("fax", (f"{party}_fax", f"{party}_fax_no", f"{cn}传真")),
    )
}


class ExtractionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def _complete_validated(gateway, label, system_prompt, human_prompt, validate, code):
    try:
        if hasattr(gateway, "complete_json"):
            return await gateway.complete_json(label, system_prompt, human_prompt, validate)
        # 兼容离线测试和已有自定义网关。
        return validate(await gateway.complete(label, system_prompt, human_prompt))
    except Exception as exc:
        raise ExtractionError(code, f"{label}结果不可用：{exc}") from exc


def _page_content(page: PageRecord) -> str:
    """页面内容：分单页优先给局部精读，整页转写留作版面参考。"""

    text = page.text.strip()
    zoom = (page.zoom_text or "").strip()
    if not zoom:
        return text
    return (
        "### 局部放大精读（优先采信）\n"
        + zoom
        + "\n\n### 整页转写（版面参考）\n"
        + text
    )


def format_pages(pages: list[PageRecord], indexes: list[int] | None = None) -> str:
    selected = [page for page in pages if indexes is None or page.index in indexes]
    chunks: list[str] = []
    for page in selected:
        text = _page_content(page)
        if len(text) > MAX_PAGE_CHARS:
            text = text[:MAX_PAGE_CHARS] + "\n…（本页内容过长已截断）"
        chunks.append(PAGE_HEADER.format(index=page.index) + "\n" + (text or "（本页无文本）"))
    return "\n\n".join(chunks)


async def transcribe_page(gateway, page: PageRecord, image_path: str) -> str:
    """VLM 逐字转写单页。"""

    return await gateway.complete_vision(
        "页面图像转写",
        load_page_transcription_prompt(),
        f"请逐字转写第 {page.index} 页的全部内容。",
        [image_path],
    )


async def transcribe_house_zoom(
    gateway,
    page: PageRecord,
    image_bytes: list[bytes],
    doc_label: str = "分单",
) -> str:
    """单页四象限局部精读（分单 / 舱单通用）：四张放大图一次调用，逐块逐字转写。

    舱单常是整票缩排的表格，小字比分单更糊，同样走这套四象限放大。
    图片只在内存里转 base64，不落盘到任务目录。
    """

    return await gateway.complete_vision(
        f"{doc_label}局部精读",
        load_house_zoom_prompt(),
        f"以下是第 {page.index} 页（{doc_label}）的四个局部放大图，"
        "请按左上、右上、左下、右下顺序逐字转写。",
        image_bytes=image_bytes,
    )


async def classify_pages_with_llm(gateway, pages: list[PageRecord]) -> dict[int, dict[str, Any]]:
    """把规则无法判定的页面交给 LLM 分类，返回 {页号: 判定}。"""

    if not pages:
        return {}
    blocks = []
    for page in pages:
        text = page.text.strip() or "（无文本，可能是扫描页）"
        if len(text) > 3000:
            text = text[:3000] + "…"
        blocks.append(f"PAGE {page.index}\n{text}")
    human = "请对以下页面逐页分类：\n\n" + "\n\n".join(blocks)
    items = await _complete_validated(
        gateway, "页面分类", load_segment_classification_prompt(), human,
        lambda text: validate_classification(text, {page.index for page in pages}),
        "CLASSIFY_INVALID",
    )

    result: dict[int, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("page"))
        except (TypeError, ValueError):
            continue
        kind = str(item.get("kind") or "other")
        if kind not in {"master_bill", "house_bill", "manifest", "other"}:
            kind = "other"
        result[index] = {
            "kind": kind,
            "doc_no": (str(item.get("doc_no")).strip() or None) if item.get("doc_no") else None,
            "continuation": bool(item.get("continuation")),
            "confidence": _to_float(item.get("confidence"), 0.6),
            "reason": str(item.get("reason") or ""),
        }
    return result


async def extract_house_bill(
    gateway, pages: list[PageRecord], indexes: list[int]
) -> dict[str, Any]:
    """抽取一份分单，返回 {fields, confidence, warnings}。"""

    human = (
        "以下是同一份分单（HAWB）的全部页面内容，请按单证模板抽取字段："
        "分单号与运输信息、发货人、收货人、通知人、申报与保险、制单与货物信息。"
        "缺失字段填 null，不要猜测。\n\n" + format_pages(pages, indexes)
    )
    payload = await _complete_validated(
        gateway, "分单字段抽取", load_house_bill_extraction_prompt(), human,
        validate_house, "EXTRACT_INVALID",
    )
    return _normalize_house_bill_payload(payload)


async def extract_manifest(gateway, pages: list[PageRecord], indexes: list[int]) -> dict[str, Any]:
    """抽取舱单表格，返回 {entries, confidence, warnings}。"""

    human = (
        "以下是舱单（Cargo Manifest）的全部页面内容，请逐行抽取。"
        "每个数据行输出一条记录，行顺序与舱单一致。\n\n" + format_pages(pages, indexes)
    )
    payload = await _complete_validated(
        gateway, "舱单表格抽取", load_manifest_extraction_prompt(), human,
        validate_manifest, "EXTRACT_INVALID",
    )
    entries = payload["entries"]

    normalized_entries: list[dict[str, Any]] = []
    summary_rows: list[int] = []
    unrecognized_rows: list[int] = []
    for position, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            continue
        row_type = str(entry.get("row_type") or entry.get("type") or "").strip().upper()
        raw_fields = entry.get("fields")
        fields_source = raw_fields if isinstance(raw_fields, dict) else entry
        canonical = canonical_payload(fields_source)
        # 分单号：舱单里常见 `H-1077968462` / `HAWB-1077968462` 这种写法，
        # 前缀与连字符都不是号本身，先清掉再判断是不是主单行 / 有没有分单号。
        cleaned_hawb = normalize_hawb(canonical.get("hawb_no"))
        if cleaned_hawb:
            canonical["hawb_no"] = cleaned_hawb
        else:
            canonical.pop("hawb_no", None)
        hawb_no = str(canonical.get("hawb_no") or "").strip()
        confirmed_house = row_type in _HOUSE_ROW_TYPES
        if row_type in _MASTER_ROW_TYPES or (
            not confirmed_house and re.fullmatch(r"\d{11}", hawb_no)
        ):
            continue
        if not confirmed_house and not hawb_no and _looks_like_summary_row(canonical):
            summary_rows.append(_to_int(entry.get("line_no"), position))
            continue

        entry_fields = flatten_party_fields(
            canonical, keys=MANIFEST_FIELD_KEYS, parties=("shipper", "consignee")
        )
        if not hawb_no:
            # 兼容旧版没有 row_type 的输出：必须有本行的业务字段才能视为明细。
            if not confirmed_house and not any(
                entry_fields.get(key) for key in _MANIFEST_DETAIL_FIELDS
            ):
                continue
            entry_fields["hawb_no"] = HAWB_UNRECOGNIZED
            unrecognized_rows.append(_to_int(entry.get("line_no"), position))
        # 表格转写会把单元格里的换行写成 `|`（列分隔符），落库前统一换成空格，
        # 与分单的地址/名称口径一致；顺带把多行合并成一行，前端输入框不再出现竖线。
        entry_fields = {
            key: _clean_cell_text(value) for key, value in entry_fields.items()
        }
        normalize_port_fields(entry_fields, keys=("sfg", "dest_port"))
        normalized_entries.append(
            {
                "line_no": _to_int(entry.get("line_no"), position),
                "fields": entry_fields,
                "confidence": _to_float(
                    entry.get("confidence"), payload.get("confidence", 0.6)
                ),
                "warnings": _to_warnings(entry.get("warnings")),
            }
        )
    warnings = _to_warnings(payload.get("warnings"))
    if summary_rows:
        lines = "、".join(str(item) for item in summary_rows)
        warnings.append(f"第 {lines} 行没有分单号且是汇总行，已跳过")
    if unrecognized_rows:
        lines = "、".join(str(item) for item in unrecognized_rows)
        warnings.append(f"第 {lines} 行没有分单号，已填「{HAWB_UNRECOGNIZED}」")
    return {
        "entries": normalized_entries,
        "confidence": _to_float(payload.get("confidence"), 0.6),
        "warnings": warnings,
    }


async def verify_empty_manifest(
    gateway: Any, pages: list[PageRecord], indexes: list[int]
) -> bool:
    """只有全部舱单页都能用原文复核，才确认没有分单明细。"""

    page_indexes = set(indexes)
    source_text = {page.index: _page_content(page) for page in pages if page.index in page_indexes}
    if not page_indexes or source_text.keys() != page_indexes or any(
        not text or len(text) > MAX_PAGE_CHARS or _EXPLICIT_HOUSE_ROW.search(text)
        for text in source_text.values()
    ):
        return False

    review = await _complete_validated(
        gateway,
        "舱单空结果复核",
        load_manifest_empty_verification_prompt(),
        format_pages(pages, indexes),
        lambda text: validate_manifest_empty_review(text, page_indexes),
        "MANIFEST_UNCONFIRMED",
    )
    for page in review.pages:
        quote = " ".join((page.quote or "").split()).casefold()
        if page.status != "no_details" or not _MANIFEST_EMPTY_QUOTE.search(quote):
            return False
        if quote not in " ".join(source_text[page.page].split()).casefold():
            return False
    return True


def canonical_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """把模型可能使用的同义键名归一到标准结构（运输字段平铺 + 参与人嵌套）。"""

    lowered = {str(key).strip().lower(): value for key, value in payload.items()}
    canonical: dict[str, Any] = {}
    for key, aliases in FIELD_ALIASES.items():
        for candidate in (key, *aliases):
            value = lowered.get(candidate)
            if value not in (None, ""):
                canonical[key] = value
                break

    for party in PARTY_GROUPS:
        raw = lowered.get(party)
        nested: dict[str, Any] = {}
        if isinstance(raw, dict):
            nested = {str(key).lower(): value for key, value in raw.items()}
        elif isinstance(raw, str) and raw.strip():
            nested = {"name": raw}
        for name in PARTY_FIELD_NAMES:
            value = nested.get(name)
            if value in (None, ""):
                for alias in NESTED_PARTY_ALIASES.get(name, ()):
                    candidate = nested.get(alias)
                    if candidate not in (None, ""):
                        value = candidate
                        break
            if value in (None, ""):
                for alias in PARTY_ALIASES.get(f"{party}_{name}", ()):
                    candidate = lowered.get(alias)
                    if candidate not in (None, ""):
                        value = candidate
                        break
            if value not in (None, ""):
                canonical.setdefault(party, {})[name] = value
    return canonical


def _normalize_house_bill_payload(payload: dict[str, Any]) -> dict[str, Any]:
    raw_fields = payload.get("fields")
    fields_source = raw_fields if isinstance(raw_fields, dict) else payload
    canonical = canonical_payload(fields_source)
    # 分单接口字段名与舱单口径不同：按映射表补齐接口键（hawb / mdg / zdpiece …）
    for compare_key, house_key in HOUSE_KEY_BY_COMPARE_KEY.items():
        if canonical.get(compare_key) not in (None, ""):
            canonical[house_key] = canonical[compare_key]
    fields = flatten_party_fields(canonical, keys=HOUSE_FIELD_KEYS, parties=PARTY_GROUPS)
    # 手机号只保留数字：去掉 + 号，中国号码再去掉 86 前缀（+8651257382098 → 51257382098）
    for party in PARTY_GROUPS:
        phone_key = PARTY_INTERFACE_KEYS[party]["phone"]
        if fields.get(phone_key):
            fields[phone_key] = normalize_phone(fields[phone_key]) or None

    # 主单号：AWB 左上角常写成「前缀 + 机场三字码 + 序号」（416PVG52331591），
    # 模型容易把它当成非主单号而置空 —— 这里统一归一成 416-52331591；
    # 值为空时再回退到 evidence 里引用的原文（模型有时把值只写进 quote）。
    evidence_meta = _candidate_meta(payload.get("evidence"))
    mawb_meta = evidence_meta.get("mawb") or {}
    mawb = normalize_mawb(fields.get("mawb")) or normalize_mawb(mawb_meta.get("quote"))
    if mawb:
        fields["mawb"] = mawb

    # 分单号：去掉「H-」「HAWB-」「MAWB-」这类前缀和所有连字符，只留字母数字
    # （纯数字为主，少数带英文前缀如 EDC2037060）；值为空时同样回退到 quote。
    hawb_meta = evidence_meta.get("hawb") or {}
    raw_hawb = normalize_hawb(fields.get("hawb")) or normalize_hawb(
        hawb_meta.get("quote")
    )
    if raw_hawb:
        fields["hawb"] = raw_hawb
    # 需求：分单号读不出来时不置空，填占位值，单据照常产出（主单号缺失才会让任务失败）
    hawb_missing = not fields.get("hawb")
    if hawb_missing:
        fields["hawb"] = HAWB_UNRECOGNIZED
    warnings = _to_warnings(payload.get("warnings"))
    missing = [key for key in CORE_HOUSE_KEYS if not fields.get(key)]
    if missing:
        warnings.append(f"分单有 {len(missing)} 个核心字段未取到值")
    if hawb_missing:
        warnings.append(f"未识别到分单号，已填「{HAWB_UNRECOGNIZED}」")
    confidence = _to_float(payload.get("confidence"), 0.6)
    return {
        "fields": fields,
        "candidates": _build_candidates(fields, payload.get("evidence"), confidence),
        "confidence": confidence,
        "warnings": warnings,
    }


def _candidate_meta(raw: Any) -> dict[str, dict[str, Any]]:
    """把模型输出的 evidence 归一成 {字段: {quote/status/confidence/alternatives}}。"""

    result: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                result[str(key).strip()] = value
            elif value not in (None, ""):
                result[str(key).strip()] = {"quote": str(value).strip()}
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("field_key"):
                result[str(item["field_key"]).strip()] = item
    return result


def _build_candidates(
    fields: dict[str, str | None], raw_evidence: Any, overall_confidence: float
) -> list[dict[str, Any]]:
    """为全部字段生成候选（含 missing），保留 quote/status/confidence。"""

    meta_map = _candidate_meta(raw_evidence)
    candidates: list[dict[str, Any]] = []
    for key in HOUSE_FIELD_KEYS:
        value = fields.get(key)
        meta = meta_map.get(key) or {}
        quote = meta.get("quote")
        quote_text = str(quote).strip()[:200] if quote else None
        status = str(meta.get("status") or "").strip().lower()
        if not value:
            status = "missing"
        elif status not in {"confirmed", "needs_review", "conflict"}:
            status = "confirmed"
        raw_alternatives = meta.get("alternatives")
        if isinstance(raw_alternatives, str):
            alternatives = [raw_alternatives.strip()] if raw_alternatives.strip() else []
        elif isinstance(raw_alternatives, list):
            alternatives = [
                str(item).strip() for item in raw_alternatives if str(item).strip()
            ]
        else:
            alternatives = []
        raw_value = meta.get("raw_value")
        candidates.append(
            {
                "field_key": key,
                "value": value,
                "raw_value": str(raw_value).strip() if raw_value else None,
                "status": status,
                "confidence": _to_float(
                    meta.get("confidence"), overall_confidence
                ),
                "evidence": ([{"quote": quote_text}] if quote_text else []),
                "alternatives": alternatives,
                "warnings": [],
            }
        )
    return candidates


def _to_float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return min(max(number, 0.0), 1.0)


def _clean_cell_text(value: Any) -> str | None:
    """单元格文本归一：`|` 与换行都变成单个空格。

    舱单是表格，模型常把单元格内的换行写成 `|`（如 `4900 W. HWY 83 | SUITE 103`），
    直接落库会在地址栏里留下竖线。分单侧没有这个问题，这里对齐同一口径。
    """

    if value is None:
        return None
    text = str(value).replace("|", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _to_int(value: Any, default: int | None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_warnings(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    return []
