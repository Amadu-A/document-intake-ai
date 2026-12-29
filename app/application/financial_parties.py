# app/application/financial_parties.py
"""Адресная проверка продавца/покупателя при недостаточном свидетельстве привязки сторон."""

import re

from app.application.ports import Emit
from app.application.related_dates import ValidatedRequest
from app.domain.boundaries import FixedGroup
from app.domain.errors import IntakeError
from app.domain.extractions import DetailedExtraction, Evidence
from app.domain.financial_parties import (
    FinancialPartiesReading,
    FinancialPartyReading,
    role_witness,
    validate_financial_parties,
)
from app.domain.identities import name_key
from app.domain.schema import Party
from app.domain.segmentation import PageRef, windows

SIDES = {"seller": "sender", "buyer": "recipient"}
IDENTITY = ("name", "inn", "kpp", "ogrn")


def _same_name(full: str | None, shorter: str | None) -> bool:
    """Допускает точное имя или инициалы того же ИП, без подбора по похожим буквам."""
    if not full or not shorter:
        return False
    first, second = (re.findall(r"\w+", text.casefold()) for text in (full, shorter))
    for words in (first, second):
        if words[:4] == ["общество", "с", "ограниченной", "ответственностью"]:
            words[:4] = ["ооо"]
        elif words[:2] == ["индивидуальный", "предприниматель"]:
            words[:2] = ["ип"]
    if first and "".join(first) == "".join(second):
        return True
    return (
        len(first) == len(second) == 4
        and first[:2] == second[:2]
        and first[0] == "ип"
        and [w[0] for w in first[2:]] == second[2:]
    )


def _witnesses(
    facts: DetailedExtraction, side: str, field: str, role: str, allowed: set[PageRef]
) -> list[Evidence]:
    """Отбирает только буквальные свидетельства конкретного поля и роли на основных листах."""
    value = getattr(getattr(facts.requisites, side), field)
    if not value:
        return []
    prefix = "requisites." + side
    return [
        e
        for path in (prefix + "." + field, prefix)
        for e in facts.field_evidence.get(path, [])
        if e.status == "found"
        and e.source == "image"
        and PageRef(file_id=e.file_id, page_number=e.page_number) in allowed
        and role_witness(role, e.raw or "")
        and (
            name_key(value) in name_key(e.raw)
            if field == "name"
            else re.search(r"(?<!\d)" + re.escape(value) + r"(?!\d)", e.raw or "")
        )
    ]


def _uncertain(result: DetailedExtraction, path: str) -> None:
    """Помечает только спорное поле, не меняя уверенность соседних реквизитов."""
    result.recognition.low_confidence_fields.append(path)
    result.warnings.append(f"{path}: противоречивые свидетельства стороны, требуется проверка")


def _merge_roles(
    facts: DetailedExtraction, readings: dict[str, FinancialPartyReading], allowed: set[PageRef]
) -> DetailedExtraction:
    """Сверяет обе привязки до переноса контактов, переносит значение и его источник вместе."""
    result = facts.model_copy(deep=True)
    previous = {side: getattr(facts.requisites, side) for side in SIDES.values()}
    # Перестановка требует двух независимых строк, а не одного совпавшего ИНН.
    opposite = {"sender": "recipient", "recipient": "sender"}
    swap = len(readings) == 2 and all(
        e.name and e.inn and e.inn == previous[opposite[side]].inn and e.inn != previous[side].inn
        for side, e in readings.items()
    )
    for side, entry in readings.items():
        prefix = "requisites." + side
        origin = opposite[side] if swap else side
        old = previous[origin]
        witnesses = _witnesses(facts, origin, "name", entry.role, allowed)
        same = (
            _same_name(old.name, entry.name)
            or _same_name(entry.name, old.name)
            or (not swap and entry.name is None and bool(witnesses))
        )
        if (
            not swap
            and entry.inn
            and entry.inn == previous[opposite[side]].inn
            and old.inn != entry.inn
        ):
            _uncertain(result, prefix + ".inn")
            _uncertain(result, prefix + ".name")
            continue
        conflicts = []
        if not same and witnesses:
            conflicts = [
                prefix + "." + field
                for field in IDENTITY
                if getattr(old, field)
                and getattr(entry, field)
                and getattr(old, field) != getattr(entry, field)
            ]
            # Исключаем прежнюю привязку только при двух раздельно прочитанных
            # ролях. Новая строка связывает имя с ИНН, прежняя подтверждает
            # только имя. Обе версии по-прежнему требуют проверки оператором.
            other = readings.get(opposite[side])
            replace_identity = (
                not swap
                and other is not None
                and other.name
                and other.inn
                and other.inn != entry.inn
                and entry.name
                and entry.inn
                and old.inn
                and old.inn != entry.inn
                and any(
                    w.page_number == entry.source_page.page_number
                    and w.file_id == entry.source_page.file_id
                    for w in witnesses
                )
                and not _witnesses(facts, origin, "inn", entry.role, allowed)
            )
            if not replace_identity:
                for path in conflicts:
                    _uncertain(result, path)
                continue
        keep = same and (old.inn == entry.inn or not entry.inn or bool(witnesses))
        party = old.model_copy(deep=True) if keep else Party()
        if not keep and any(getattr(old, k) for k in ("phone", "email", "address")):
            result.warnings.append(
                f"{prefix}: прежние контакты не перенесены без подтверждения стороны"
            )
        # Родительская цитата могла относиться к другой роли. Сохраняем адресные
        # свидетельства неизменных полей, не выдавая цитату об имени за доказательство телефона.
        result.field_evidence.pop(prefix, None)
        if swap or not keep:
            for path in list(result.field_evidence):
                if path.startswith(prefix + "."):
                    del result.field_evidence[path]
        if swap and keep:
            for path, records in facts.field_evidence.items():
                if path.startswith("requisites." + origin + "."):
                    result.field_evidence[prefix + "." + path.split(".")[-1]] = records.copy()
        if swap:
            result.recognition.low_confidence_fields = [
                f
                for f in result.recognition.low_confidence_fields
                if not f.removeprefix("requisites.").startswith(side + ".")
            ]
            if keep:
                result.recognition.low_confidence_fields.extend(
                    f.replace(origin + ".", side + ".", 1)
                    for f in facts.recognition.low_confidence_fields
                    if f.removeprefix("requisites.").startswith(origin + ".")
                )
        for field in IDENTITY:
            path = prefix + "." + field
            new = getattr(entry, field)
            before = getattr(party, field)
            proof = _witnesses(facts, origin, field, entry.role, allowed) if keep else []
            if proof and (
                not new
                or (field == "name" and _same_name(before, new))
                or (field != "name" and new != before)
            ):
                result.field_evidence[path] = proof
                if new and field != "name" and new != before:
                    _uncertain(result, path)
                continue
            if new is None:
                continue
            setattr(party, field, new)
            result.field_evidence[path] = [
                Evidence(
                    **entry.source_page.model_dump(),
                    raw=entry.source_quote if len(entry.source_quote) <= 500 else new,
                    status="found",
                    source="image",
                    confidence=None,
                )
            ]
            result.recognition.low_confidence_fields = [
                f
                for f in result.recognition.low_confidence_fields
                if f.removeprefix("requisites.") != side + "." + field
            ]
        setattr(result.requisites, side, party)
        for path in conflicts:
            _uncertain(result, path)
    return result


def needs_party_reading(value: DetailedExtraction) -> bool:
    """Уже подтверждённая привязка сторон не требует дополнительного запроса."""
    kind = (value.classification.document_kind or "").casefold().replace("ё", "е")
    if value.kind_code != "D03" or kind not in {
        "упд",
        "универсальный передаточный документ",
        "счет-фактура",
        "корректировочный счет-фактура",
    }:
        return False
    for role, side in SIDES.items():
        party = getattr(value.requisites, side)
        path = "requisites." + side
        if not party.name and not party.inn:
            continue
        if not any(
            e.status == "found"
            and e.source == "image"
            and role_witness(role, e.raw or "")
            and name_key(party.name)
            and name_key(party.name) in name_key(e.raw)
            and (
                not party.inn
                or re.search(r"(?<!\d)" + re.escape(party.inn) + r"(?!\d)", e.raw or "")
            )
            for e in value.field_evidence.get(path, [])
        ):
            return True
    return False


async def review_financial_parties(
    facts: DetailedExtraction,
    group: FixedGroup,
    pages: list[dict],
    prompt: str,
    request: ValidatedRequest,
    emit: Emit,
    window_pages: int,
) -> DetailedExtraction:
    """Читает роли независимо от старых кандидатов/OCR, сохраняя остальные факты документа."""
    if not needs_party_reading(facts):
        return facts
    result = facts.model_copy(deep=True)
    allowed = set(group.main_pages or group.pages)
    images = [
        {
            k: p[k]
            for k in (
                "file_id",
                "page_number",
                "preview",
                "header_preview",
                "footer_preview",
                "ocr_rotation",
            )
            if k in p
        }
        for p in pages
        if PageRef(file_id=p["file_id"], page_number=p["page_number"]) in allowed
    ]
    confirmed = {}
    witnessed_names = {
        role: getattr(facts.requisites, side).name
        for role, side in SIDES.items()
        if _witnesses(facts, side, "name", role, allowed)
    }
    for chunk in windows(images, min(2, window_pages)):
        refs = {PageRef(file_id=p["file_id"], page_number=p["page_number"]) for p in chunk}
        ambiguous = set()
        schema = FinancialPartiesReading.model_json_schema()
        schema["$defs"]["FinancialPartyReading"]["properties"]["source_page"] = {
            "enum": [
                p.model_dump(mode="json")
                for p in sorted(refs, key=lambda p: (p.file_id, p.page_number))
            ]
        }

        def validate(value, selected=refs, locked=ambiguous):
            """Обычный повтор того же изображения не снимает уже отмеченное сомнение в роли."""
            locked.update(r.role for r in value.readings if r.readability == "ambiguous")
            validate_financial_parties(value, selected, witnessed_names=witnessed_names)
            if any(r.role in locked and r.readability == "legible" for r in value.readings):
                raise IntakeError(
                    "schema_validation_failed",
                    "Повтор того же вида не снимает неоднозначность роли",
                )

        try:
            reading = await request(
                prompt,
                {
                    "task": "read_financial_parties",
                    "primary_field_details": True,
                    "pages": [
                        p.model_dump(mode="json")
                        for p in sorted(refs, key=lambda p: (p.file_id, p.page_number))
                    ],
                    "instruction": "Независимо прочитай только строки Продавец и Покупатель "
                    "текущего УПД/счёта-фактуры. Сначала скопируй отдельную source_quote "
                    "с меткой роли, именем и её ИНН/КПП/ОГРН, затем поля. "
                    "Не включай противоположную сторону в ту же цитату. "
                    "Строки Грузоотправитель, Грузополучатель и подписи не меняют роли. "
                    "seller — Продавец; buyer — Покупатель. Сохраняй все цифры. "
                    "Полное имя можно взять из явно относящихся к этой стороне реквизитов/печати "
                    "этого документа и включить в цитату; не расшифровывай инициалы догадкой. "
                    "Если роль или цифры неоднозначны, null и warning. "
                    "source_page обязательно содержит file_id и физический page_number "
                    "просмотренного изображения из pages, даже для отсутствующей стороны. "
                    "Другие реквизиты не возвращай.",
                },
                chunk,
                FinancialPartiesReading,
                validate,
                emit,
                schema=schema,
            )
        except IntakeError as error:
            if error.code in {"lease_lost", "job_timeout"}:
                raise
            result.warnings.append(
                f"Не удалось уточнить роли сторон ({error.code}); требуется проверка"
            )
            break
        for entry in reading.readings:
            side = SIDES[entry.role]
            if side in confirmed:
                continue
            result.warnings.extend(entry.warnings)
            if entry.readability != "legible":
                continue
            confirmed[side] = entry
        if len(confirmed) == 2:
            break
    result = _merge_roles(result, confirmed, allowed)
    for role, side in SIDES.items():
        if side in confirmed or _witnesses(facts, side, "name", role, allowed):
            continue
        result.recognition.low_confidence_fields.append("requisites." + side)
        result.warnings.append(
            f"requisites.{side}: привязка стороны к печатной роли не подтверждена"
        )
    result.recognition.low_confidence_fields = list(
        dict.fromkeys(result.recognition.low_confidence_fields)
    )
    result.warnings = list(dict.fromkeys(result.warnings))
    return result
