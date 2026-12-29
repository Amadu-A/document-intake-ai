# tests/requisites_comparison.py
"""Частичный ручной эталон: строгие сравнения без fuzzy и без подсказок распознавателю."""

import hashlib
import json
import re
import unicodedata
from collections import Counter
from contextlib import ExitStack, closing
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import pymupdf
from openpyxl import load_workbook
from pydantic import ValidationError

from app.domain.extractions import DetailedResult
from app.domain.registry import RegistryResult
from app.domain.schema import BatchResult
from tests.live_support import field_value

MISSING = object()
_KINDS = {
    "акт оказанных услуг": {"акт", "акт оказанных услуг", "акт об оказании услуг"},
    "акт выполненных работ": {"акт", "акт выполненных работ"},
    "счет на оплату": {"счет", "счет на оплату"},
    "упд": {"упд", "универсальный передаточный документ"},
    "счет-фактура": {"счет-фактура", "счет фактура"},
    "товарно-транспортная накладная": {"товарно-транспортная накладная", "ттн"},
}
_ROLES = {
    "total": {"total", "total_amount", "итого", "всего", "сумма документа"},
    "subtotal_excluding_vat": {"subtotal_excluding_vat", "subtotal", "без ндс", "сумма без ндс"},
    "vat": {"vat", "ндс", "сумма ндс"},
}


def spaces(value: str) -> str:
    """Нормализует только Unicode NFC и пробельные символы, не меняет буквы/знаки номера."""
    return " ".join(unicodedata.normalize("NFC", value).split())


def label(value) -> str:
    """Нормализует регистр/ё для справочных названий, но никогда для официального номера."""
    return spaces(value).casefold().replace("ё", "е") if isinstance(value, str) else ""


def party(value) -> str:
    """Сохраняет идентичность имени, унифицирует кавычки и полную/краткую правовую форму."""
    value = spaces(value).casefold() if isinstance(value, str) else ""
    for full, short in (
        ("общество с ограниченной ответственностью", "ооо"),
        ("непубличное акционерное общество", "нао"),
        ("публичное акционерное общество", "пао"),
        ("акционерное общество", "ао"),
        ("индивидуальный предприниматель", "ип"),
    ):
        value = value.replace(full, short)
    value = spaces(value.translate(str.maketrans("", "", '"«»“”„')))
    suffix = re.fullmatch(r"(.+?)(?:,\s*|\s+\()(ооо|нао|пао|ао|ип)\)?", value)
    if suffix:
        value = suffix[2] + " " + suffix[1]
    return value


def iso_date(value):
    """Принимает только однозначный ISO/ДД.ММ.ГГГГ; null не является отсутствующим ключом."""
    if value is None or isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValueError("Дата должна быть строкой")
    for pattern in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise ValueError("Некорректная дата")


def exact(actual, expected) -> bool:
    """Сравнивает типы рекурсивно: false не совпадает с 0, отсутствующий ключ — с null."""
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            exact(actual[k], v) for k, v in expected.items()
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            exact(a, e) for a, e in zip(actual, expected, strict=True)
        )
    return actual == expected


def get(value, path):
    """Использует общий dotted-path reader; отсутствие не подменяется правильным null."""
    try:
        return field_value(value, path)
    except (KeyError, TypeError, IndexError, StopIteration):
        return MISSING


def _role(actual, expected) -> bool:
    """Использует закрытые явные эквиваленты денежных ролей, не смешивает НДС и итог."""
    return label(actual) in _ROLES.get(label(expected), {label(expected)})


def _currency(value):
    """Унифицирует только явные обозначения рубля; отсутствие остаётся отсутствием."""
    return "RUB" if label(value) in {"rub", "rur", "руб", "руб.", "рубль", "рублей", "₽"} else value


def compare_value(actual, expected, mode: str) -> bool:
    """Реализует восемь режимов ТЗ; неизвестный режим является ошибкой эталона."""
    if actual is MISSING:
        return False
    if mode == "exact":
        return exact(actual, expected)
    if mode == "document_number":
        return (
            actual is None
            if expected is None
            else (
                isinstance(actual, str)
                and isinstance(expected, str)
                and spaces(actual) == spaces(expected)
            )
        )
    if mode == "iso_date":
        try:
            return iso_date(actual) == iso_date(expected)
        except ValueError:
            return False
    if mode == "kind_semantic":
        return isinstance(actual, str) and label(actual) in _KINDS.get(
            label(expected), {label(expected)}
        )
    if mode == "party_name":
        return (
            isinstance(actual, str)
            and isinstance(expected, str)
            and party(actual) == party(expected)
        )
    if mode == "amount_contains":
        if not isinstance(actual, list) or not isinstance(expected, dict):
            return False
        for item in actual:
            try:
                if (
                    Decimal(str(item["value"])) == Decimal(str(expected["value"]))
                    and _role(item.get("type"), expected["type"])
                    and (
                        not expected.get("currency")
                        or _currency(item.get("currency")) == _currency(expected["currency"])
                    )
                ):
                    return True
            except (InvalidOperation, KeyError, TypeError):
                continue
        return False
    if mode == "related_contains":
        if not isinstance(actual, list) or not isinstance(expected, dict):
            return False
        specified = {k: v for k, v in expected.items() if v is not None}
        if not specified:
            raise ValueError("Пустая проверка ссылки не доказывает наличие элемента")
        return any(
            isinstance(item, dict)
            and all(
                compare_value(
                    item.get(key, MISSING),
                    value,
                    {"number": "document_number", "date": "iso_date"}.get(key, "exact"),
                )
                for key, value in specified.items()
            )
            for item in actual
        )
    if mode == "object_subset":
        return (
            isinstance(actual, dict)
            and isinstance(expected, dict)
            and bool(expected)
            and all(
                compare_value(
                    actual.get(k, MISSING),
                    v,
                    {"number": "document_number", "date": "iso_date"}.get(k, "exact"),
                )
                for k, v in expected.items()
            )
        )
    raise ValueError("Неизвестный режим сравнения")


def _visible(value):
    """Обозначает отсутствующий путь в частном JSON, не смешивая его с null."""
    return {"missing": True} if value is MISSING else value


def kind_content_supported(actual, expected, document: dict) -> bool:
    """Общее «Акт» допустимо вместо услуг/работ только с адресной цитатой содержания."""
    terms = {
        "акт оказанных услуг": ("оказан", "услуг"),
        "акт выполненных работ": ("выполнен", "работ"),
    }.get(label(expected))
    if label(actual) != "акт" or terms is None:
        return True
    pages = {(p["file_id"], p["page_number"]) for p in document.get("source_pages", [])}
    return any(
        e.get("status") == "found"
        and e.get("source") == "image"
        and (e.get("file_id"), e.get("page_number")) in pages
        and all(term in label(e.get("raw")) for term in terms)
        for path in (
            "classification.document_kind",
            "requisites.title",
            "details.primary_document_type",
        )
        for e in document.get("field_evidence", {}).get(path, [])
    )


def check_reference(documents: dict[str, dict], reference: dict) -> list[dict]:
    """Считает один ручной критерий один раз, сохраняя независимые результаты обеих схем."""
    rows = []
    for check in reference["checks"]:
        views = {}
        for version, document in documents.items():
            path = check["path"]
            if version == "1.0" and path.startswith(("kind_code", "details.", "field_evidence")):
                continue
            value = get(document, path)
            try:
                matched = compare_value(value, check["expected"], check["comparison"])
                if (
                    path == "classification.document_kind"
                    and check["comparison"] == "kind_semantic"
                ):
                    matched = matched and kind_content_supported(
                        value, check["expected"], documents.get("2.0", document)
                    )
                views[version] = {"match": matched, "actual": _visible(value)}
            except ValueError:
                views[version] = {"match": False, "actual": _visible(value), "check_error": True}
        status = check["status"]
        if status == "verified":
            status = "match" if views and all(v["match"] for v in views.values()) else "mismatch"
        rows.append(
            {
                "segment_index": reference["segment_index"],
                "pages": reference["pages"],
                "path": check["path"],
                "comparison": check["comparison"],
                "status": status,
                "expected": check["expected"],
                "views": views,
            }
        )
    return rows


def filename_parts(value: str) -> dict:
    """Разбирает имя независимо от production formatter; числа/даты из API не подставляет."""
    if not isinstance(value, str) or not value.endswith(".pdf"):
        raise ValueError("Некорректное имя PDF")
    stem = value[:-4]
    duplicate = re.search(r" \(([2-9]|[1-9][0-9]+)\)$", stem)
    ordinal = int(duplicate[1]) if duplicate else 1
    if duplicate:
        stem = stem[: duplicate.start()]
    number, parsed_date = None, None
    dated = re.search(r" от ([0-9]{2}\.[0-9]{2}\.[0-9]{4})$", stem)
    if dated:
        parsed_date = iso_date(dated[1]).isoformat()
        stem = stem[: dated.start()]
    for marker in re.finditer(" № ", stem):
        prefix = stem[: marker.start()]
        if not re.search(r"\bформ[аы]$", prefix, re.IGNORECASE):
            number = stem[marker.end() :]
            stem = prefix
            break
    return {"kind": stem, "number": number, "date": parsed_date, "ordinal": ordinal}


def filename_checks(name: str, reference: dict, document: dict | None = None) -> list[dict]:
    """Проверяет подтверждённые части имени; пример имени не является полным эталоном."""
    rows = []
    try:
        parts = filename_parts(name)
    except (ValueError, TypeError):
        return [
            {"segment_index": reference["segment_index"], "path": "filename", "status": "mismatch"}
        ]
    mapping = {
        "classification.document_kind": ("kind", "kind_semantic"),
        "requisites.document_number": ("number", "document_number"),
        "requisites.document_date": ("date", "iso_date"),
    }
    safe_number = str.maketrans(
        {
            "/": "／",
            "\\": "＼",
            ":": "：",
            "*": "＊",
            "?": "？",
            '"': "＂",
            "<": "＜",
            ">": "＞",
            "|": "｜",
        }
    )
    for check in reference["checks"]:
        if check["path"] not in mapping or check["status"] != "verified":
            continue
        key, mode = mapping[check["path"]]
        expected = check["expected"]
        if key == "number" and isinstance(expected, str):
            expected = spaces(expected).translate(safe_number)
        matched = compare_value(parts[key], expected, mode)
        if key == "kind":
            matched = matched and kind_content_supported(parts[key], expected, document or {})
        rows.append(
            {
                "segment_index": reference["segment_index"],
                "path": "filename." + key,
                "status": "match" if matched else "mismatch",
                "expected": expected,
                "actual": parts[key],
            }
        )
    return rows


def _money_shape(value, key=""):
    """Сверяет две схемы независимо от production-проекции, учитывая Decimal-строки v2."""
    if isinstance(value, dict):
        return {k: _money_shape(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_money_shape(item) for item in value]
    if key in {"value", "quantity", "price", "amount"} and value is not None:
        try:
            return Decimal(str(value))
        except InvalidOperation:
            pass
    return value


def _trusted(document, path):
    """Не ждёт сомнительный реквизит в имени/реестре, не изменяя сам распознанный JSON."""
    aliases = (path, path.removeprefix("requisites."), path.rsplit(".", 1)[-1])
    uncertain = document.get("recognition", {}).get("low_confidence_fields", [])
    if any(
        alias == field or alias.startswith(field + ".") for alias in aliases for field in uncertain
    ):
        return None
    value = get(document, path)
    return None if value is MISSING else value


def pdf_page_fingerprint(page) -> str:
    """Сверяет потоки страницы и ресурсов без OCR, рендеринга и зависимости от xref-номеров."""
    document = page.parent
    digest = hashlib.sha256()

    def include(kind, metadata, content):
        """Фиксирует границы объектов, включая вложенные изображения, без раскрытия содержимого."""
        digest.update(json.dumps([kind, metadata], sort_keys=True).encode())
        digest.update(hashlib.sha256(content or b"").digest())

    include("geometry", [list(page.mediabox), list(page.cropbox), page.rotation], b"")
    for index, xref in enumerate(page.get_contents()):
        include("content", index, document.xref_stream(xref))
    for image in sorted(page.get_images(full=True), key=lambda item: item[7]):
        include("image", list(image[2:9]), document.xref_stream(image[0]))
        if image[1]:
            include("mask", image[7], document.xref_stream(image[1]))
    for font in sorted(page.get_fonts(full=True), key=lambda item: item[4]):
        include("font", list(font[1:6]), document.xref_stream(font[0]))
    for form in sorted(page.get_xobjects(), key=lambda item: item[1]):
        include("form", [form[1], list(form[3])], document.xref_stream(form[0]))
    return digest.hexdigest()


def audit_exports(
    root: Path, exports: dict, references: list[dict]
) -> tuple[list[dict], list[int]]:
    """Сверяет PDF/ZIP/XLSX, evidence и проекции, не читая текст или изображения PDF."""
    checks, unrecognized = [], []

    def add(path, matched, index=None):
        """В эксплуатационном выводе остаётся только адрес нарушения, без документа/токена."""
        checks.append(
            {"segment_index": index, "path": path, "status": "match" if matched else "mismatch"}
        )

    documents = exports["extractions"].get("documents", [])
    present = {d.get("segment_index") for d in documents}
    unrecognized.extend(r["segment_index"] for r in references if r["segment_index"] not in present)
    legacy = {
        d["segment_index"]: d
        for f in exports["result"].get("files", [])
        for d in f.get("documents", [])
    }
    registry = exports["registry"].get("items", [])
    status = (
        json.loads((root / "status.json").read_text("utf-8"))
        if (root / "status.json").is_file()
        else {}
    )
    manifest = (
        json.loads((root / "manifest.json").read_text("utf-8"))
        if (root / "manifest.json").is_file()
        else {}
    )
    artifacts = {
        item["group"]["document_index"]: item
        for item in manifest.get("documents", {}).values()
        if item.get("group")
    }
    expected_indices = [item["segment_index"] for item in references]
    add("registry.order", [r.get("number") for r in registry] == expected_indices)
    add("documents.unique_ids", len({d.get("document_id") for d in documents}) == len(documents))
    names, occurrence = set(), Counter()
    number_translation = str.maketrans(
        {
            "/": "／",
            "\\": "＼",
            ":": "：",
            "*": "＊",
            "?": "？",
            '"': "＂",
            "<": "＜",
            ">": "＞",
            "|": "｜",
        }
    )
    expected_zip = []
    for document in documents:
        index = document["segment_index"]
        old = legacy.get(index, {})
        for field in ("classification", "requisites", "one_c", "recognition", "warnings"):
            add(
                "projections." + field,
                _money_shape(old.get(field)) == _money_shape(document.get(field)),
                index,
            )
        processing = status.get("document_processing", {}).get(document["document_id"], {})
        if processing.get("status") != "recognized":
            unrecognized.append(index)
        pages = document.get("source_pages", [])
        allowed = {(p["file_id"], p["page_number"]) for p in pages}
        artifact = artifacts.get(index, {})
        add("manifest.physical_pages", artifact.get("group", {}).get("pages") == pages, index)
        name = document.get("attachment_file", {}).get("file_name")
        add(
            "filename.projections",
            old.get("attachment_file", {}).get("file_name") == name == artifact.get("file_name"),
            index,
        )
        add("filename.unique", isinstance(name, str) and name.casefold() not in names, index)
        if isinstance(name, str):
            names.add(name.casefold())
        try:
            parts = filename_parts(name)
            number = _trusted(document, "requisites.document_number")
            number = spaces(number).translate(number_translation) if number else None
            own_date = _trusted(document, "requisites.document_date")
            add("filename.own_number_sync", parts["number"] == number, index)
            add("filename.own_date_sync", parts["date"] == own_date, index)
            raw_stem = name[:-4]
            if parts["ordinal"] > 1:
                raw_stem = re.sub(r" \([0-9]+\)$", "", raw_stem)
            occurrence[raw_stem.casefold()] += 1
            add(
                "filename.collision_suffix",
                parts["ordinal"] == occurrence[raw_stem.casefold()],
                index,
            )
            add(
                "filename.safe",
                not re.search(r'[<>:"/\\|?*]', name) and "_" not in parts["kind"],
                index,
            )
            official = {
                "УПД",
                "УКД",
                "ТОРГ",
                "КС",
                "РФ",
                "ТТН",
                "НДС",
                "НДФЛ",
                "ООО",
                "АО",
                "ПАО",
                "ИП",
                "ОТ",
                "ГОСТ",
                "ГПК",
                "АПК",
                "ФССП",
                "ФНС",
            }
            unquoted = re.sub(r'«[^»]*»|"[^\"]*"|“[^”]*”', "", parts["kind"])
            add(
                "filename.case",
                parts["kind"][:1].isupper()
                and all(
                    not token.isupper() or len(token) == 1 or token in official
                    for token in re.findall(r"[^\W\d_]+", unquoted)
                ),
                index,
            )
        except (ValueError, TypeError, AttributeError):
            add("filename.format", False, index)
        expected_zip.append(f"doc_{index}/{name}")
        for field, evidence in document.get("field_evidence", {}).items():
            add(
                "evidence.address." + field,
                all((e["file_id"], e["page_number"]) in allowed for e in evidence),
                index,
            )
            if field in {"requisites.document_number", "requisites.document_date"}:
                add(
                    "evidence.image." + field,
                    all(e["source"] == "image" for e in evidence if e["status"] == "found"),
                    index,
                )
        for field in (
            "requisites.document_number",
            "requisites.document_date",
            "classification.document_kind",
        ):
            value = get(document, field)
            if (
                value is not None
                and value is not MISSING
                and (
                    field != "classification.document_kind"
                    or processing.get("status") == "recognized"
                )
            ):
                add(
                    "evidence.required." + field,
                    any(
                        e["status"] == "found" and e.get("raw")
                        for e in document.get("field_evidence", {}).get(field, [])
                    ),
                    index,
                )
        if index <= len(registry):
            row = registry[index - 1]
            add("registry.identity", row.get("document_id") == document["document_id"], index)
            number = _trusted(old, "requisites.document_number")
            own_date = _trusted(old, "requisites.document_date")
            parts = [number] if number else []
            if own_date:
                parts.append("от " + iso_date(own_date).strftime("%d.%m.%Y"))
            add(
                "registry.own_number_date",
                row.get("document_number") == (" ".join(parts) or None),
                index,
            )
            add(
                "registry.kind",
                row.get("document_name") == _trusted(old, "classification.document_kind"),
                index,
            )
    try:
        with ZipFile(root / "documents.zip") as archive, ExitStack() as resources:
            source_pages = {(p["file_id"], p["page_number"]): p for p in manifest.get("pages", [])}
            readers, fingerprints = {}, {}
            entries = [p for p in archive.namelist() if not p.endswith("/")]
            add("zip.order_and_names", entries == expected_zip)
            for reference, name in zip(references, entries, strict=True):
                content = archive.read(name)
                index = reference["segment_index"]
                artifact = artifacts.get(index, {})
                add("pdf.byte_size", len(content) == artifact.get("byte_size"), index)
                add(
                    "pdf.sha256",
                    hashlib.sha256(content).hexdigest() == artifact.get("sha256"),
                    index,
                )
                with pymupdf.open(stream=content, filetype="pdf") as pdf:
                    add("pdf.pages", len(pdf) == len(reference["pages"]), index)
                    for position, source_page in enumerate(
                        artifact.get("group", {}).get("pages", [])
                    ):
                        key = (source_page["file_id"], source_page["page_number"])
                        try:
                            source = source_pages[key]
                            path = source["pdf"]
                            if path not in readers:
                                readers[path] = resources.enter_context(pymupdf.open(path))
                            if key not in fingerprints:
                                fingerprints[key] = pdf_page_fingerprint(readers[path][key[1] - 1])
                            same = pdf_page_fingerprint(pdf[position]) == fingerprints[key]
                        except (OSError, KeyError, IndexError, ValueError, pymupdf.FileDataError):
                            same = False
                        add("pdf.source_page_identity." + str(position + 1), same, index)
    except (OSError, ValueError, BadZipFile, pymupdf.FileDataError):
        add("zip.read", False)
    try:
        mapping = json.loads(Path("app/domain/registry_mapping.json").read_text("utf-8"))
        with closing(
            load_workbook(root / "registry.xlsx", read_only=True, data_only=False)
        ) as workbook:
            cells = list(workbook.active.rows)
            columns = mapping["column_order"]
            add(
                "xlsx.headers",
                [c.value for c in cells[0]] == [mapping["columns"][k][0] for k in columns],
            )
            add("xlsx.rows", len(cells) - 1 == len(references) == len(registry))
            for row, json_row in zip(cells[1:], registry, strict=True):
                values = []
                for key in columns:
                    value = json_row.get(key)
                    if isinstance(value, str) and value.startswith(
                        ("=", "+", "-", "@", "\t", "\r")
                    ):
                        value = "'" + value
                    values.append(value)
                add("xlsx.values", [c.value for c in row] == values, json_row["number"])
                add("xlsx.no_formulas", all(c.data_type != "f" for c in row), json_row["number"])
    except (OSError, ValueError, BadZipFile, IndexError):
        add("xlsx.read", False)
    return checks, unrecognized


def compare_packet(matrix: dict, root: Path) -> dict:
    """Сопоставляет по индексу и точным страницам; отчёт содержит только частичные утверждения."""
    report = {"checks": [], "filenames": [], "contracts": [], "not_checked": {}, "unrecognized": []}
    exports = {}
    for name, model in (
        ("result", BatchResult),
        ("extractions", DetailedResult),
        ("registry", RegistryResult),
    ):
        try:
            exports[name] = json.loads((root / (name + ".json")).read_text("utf-8"))
            model.model_validate(exports[name])
        except (OSError, ValueError, ValidationError):
            report["contracts"].append({"path": name, "status": "mismatch"})
            exports[name] = {}
    one = [d for f in exports["result"].get("files", []) for d in f.get("documents", [])]
    two = exports["extractions"].get("documents", [])
    indices = list(range(1, matrix["document_count"] + 1))
    for version, documents in (("1.0", one), ("2.0", two)):
        report["contracts"].append(
            {
                "path": version + ".segment_order",
                "expected": indices,
                "actual": [d.get("segment_index") for d in documents],
                "status": "match"
                if [d.get("segment_index") for d in documents] == indices
                else "mismatch",
            }
        )
    by_one = {d["segment_index"]: d for d in one}
    by_two = {d["segment_index"]: d for d in two}
    files = exports["result"].get("files", [])
    file_id = files[0]["file_id"] if len(files) == 1 else None
    filled, unchecked = Counter(), Counter()
    for reference in matrix["documents"]:
        index = reference["segment_index"]
        views = {"1.0": by_one.get(index, {}), "2.0": by_two.get(index, {})}
        aligned = views["1.0"].get("pages") == reference["pages"] and views["2.0"].get(
            "source_pages"
        ) == [{"file_id": file_id, "page_number": n} for n in reference["pages"]]
        report["contracts"].append(
            {
                "segment_index": index,
                "path": "physical_pages",
                "status": "match" if aligned else "mismatch",
            }
        )
        report["checks"].extend(
            check_reference(views if aligned else {"1.0": {}, "2.0": {}}, reference)
        )
        name = views["2.0"].get("attachment_file", {}).get("file_name")
        report["filenames"].extend(filename_checks(name, reference, views["2.0"]))
        verified = {c["path"] for c in reference["checks"] if c["status"] == "verified"}
        for path in matrix.get("common_field_inventory", []):
            if path in verified:
                continue
            unchecked[path] += 1
            value = get(views["2.0"], path)
            filled[path] += (
                value is not MISSING
                and value is not None
                and value != ""
                and value != []
                and value != {}
            )
    report["not_checked"] = {
        path: {"count": count, "filled": filled[path]} for path, count in unchecked.items()
    }
    artifact_checks, report["unrecognized"] = audit_exports(root, exports, matrix["documents"])
    report["contracts"].extend(artifact_checks)
    if matrix.get("organization_hint", MISSING) is None:
        for document in two:
            projection = document.get("one_c", {})
            requisites = document.get("requisites", {})
            expected = {
                "organization": None,
                "counterparty": None,
                "view_of_document": None,
                "template_leaf": None,
                "folder": None,
                "addressee": None,
                "received_via": None,
                "form": None,
                "project": None,
                "answer_required": requisites.get("response_required"),
                "comment": " ".join((requisites.get("summary") or "").split()) or None,
            }
            if document["segment_index"] in report["unrecognized"]:
                # Непроверенное описание классификации не проектируется в подтверждённую карточку.
                expected = dict.fromkeys(expected)
            report["contracts"].append(
                {
                    "segment_index": document["segment_index"],
                    "path": "one_c.no_organization",
                    "status": "match" if projection == expected else "mismatch",
                }
            )
    report["summary"] = {
        "checked": sum(c["status"] in {"match", "mismatch"} for c in report["checks"]),
        "failed": sum(c["status"] == "mismatch" for c in report["checks"]),
        "review": sum(c["status"] == "review" for c in report["checks"]),
        "not_checked": sum(unchecked.values()),
        "contract_errors": sum(c["status"] == "mismatch" for c in report["contracts"]),
        "filename_failed": sum(c["status"] == "mismatch" for c in report["filenames"]),
        "unrecognized_documents": len(report["unrecognized"]),
    }
    categories = {
        "number": lambda p: p == "requisites.document_number",
        "date": lambda p: p == "requisites.document_date",
        "kind": lambda p: p.startswith(("classification.", "kind_code")),
        "parties": lambda p: p.startswith(("requisites.sender.", "requisites.recipient.")),
        "amounts": lambda p: p == "requisites.amounts",
        "references": lambda p: p.startswith(
            ("requisites.related_entities.", "details.parent_contract")
        ),
    }
    report["categories"] = {
        name: dict(Counter(c["status"] for c in report["checks"] if match(c["path"])))
        for name, match in categories.items()
    }
    return report


def measurement_summary(root: Path) -> dict:
    """Агрегирует безопасные числовые метрики; суммы HTTP не выдаёт за wall-time пакета."""
    state = json.loads((root / "run.json").read_text("utf-8"))
    events = json.loads((root / "metrics.json").read_text("utf-8"))
    phases = {}
    retries = Counter()
    for event in events:
        data = event.get("data", {})
        if event.get("event") == "model_retry":
            retries[(data.get("task"), data.get("code"))] += 1
        if event.get("event") != "vlm_timing":
            continue
        phase = phases.setdefault(data["stage"], {"calls": 0, "errors": 0})
        phase["calls"] += 1
        phase["errors"] += data.get("status") != "success"
        for field in ("wait_ms", "http_ms", "prompt_tokens", "completion_tokens"):
            value = data.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                phase[field + "_sum"] = phase.get(field + "_sum", 0) + value
                phase[field + "_samples"] = phase.get(field + "_samples", 0) + 1
    result = {
        "pipeline_wall_seconds": state.get("pipeline_seconds"),
        "harness_wall_seconds": state.get("seconds"),
        "ocr_calls_wall_seconds": state.get("ocr_calls_seconds"),
        "extraction_pool_wall_seconds": state.get("extraction_pool_seconds"),
        "vlm": phases,
        "retries": [
            {"task": task, "code": code, "count": count}
            for (task, code), count in sorted(retries.items(), key=str)
        ],
        "wall_measurement_note": "Суммы HTTP/ожидания перекрывающихся запросов не равны wall-time. "
        "Отсутствующая метрика не считается нулём.",
    }
    observations = root / "stage-observations.jsonl"
    if observations.is_file():
        rows = [json.loads(line) for line in observations.read_text("utf-8").splitlines()]
        extracting = [r for r in rows if r.get("stage", r.get("work_stage")) == "extraction_vlm"]
        terminal = [
            r
            for r in rows
            if r["status"] in {"completed", "completed_with_warnings", "failed", "cancelled"}
        ]
        if extracting and terminal:
            result["extraction_observed_interval_seconds"] = (
                datetime.fromisoformat(terminal[0].get("observed_at", terminal[0].get("time")))
                - datetime.fromisoformat(
                    extracting[0].get("observed_at", extracting[0].get("time"))
                )
            ).total_seconds()
            result["observation_note"] = (
                "Интервал от первого наблюдения extraction_vlm до первого terminal. "
                "Это интервал наблюдателя; фактическое начало могло "
                "предшествовать первому наблюдению."
            )
    return result
