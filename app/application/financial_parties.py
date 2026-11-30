# app/application/financial_parties.py
"""Адресная проверка продавца/покупателя при недостаточном свидетельстве привязки сторон."""

from app.application.ports import Emit
from app.application.related_dates import ValidatedRequest
from app.domain.boundaries import FixedGroup
from app.domain.errors import IntakeError
from app.domain.extractions import DetailedExtraction, Evidence
from app.domain.financial_parties import (
    FinancialPartiesReading,
    role_witness,
    validate_financial_parties,
)
from app.domain.identities import name_key
from app.domain.schema import Party
from app.domain.segmentation import PageRef, windows

SIDES = {"seller": "sender", "buyer": "recipient"}
IDENTITY = ("name", "inn", "kpp", "ogrn")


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
            and (not party.inn or party.inn in (e.raw or ""))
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
    confirmed = set()
    previous = [facts.requisites.sender, facts.requisites.recipient]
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
            validate_financial_parties(value, selected)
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
            # Контакты переносятся только при единственном точном совпадении напечатанного ИНН.
            matches = [p for p in previous if entry.inn and p.inn == entry.inn]
            party = matches[0].model_copy(deep=True) if len(matches) == 1 else Party()
            if not matches and any(
                getattr(getattr(facts.requisites, side), f) for f in ("address", "email", "phone")
            ):
                result.warnings.append(
                    f"requisites.{side}: прежние контакты не перенесены "
                    "без подтверждения ИНН стороны"
                )
            for field in IDENTITY:
                setattr(party, field, getattr(entry, field))
            setattr(result.requisites, side, party)
            prefix = "requisites." + side
            result.field_evidence = {
                k: v
                for k, v in result.field_evidence.items()
                if k != prefix and not k.startswith(prefix + ".")
            }
            result.recognition.low_confidence_fields = [
                p
                for p in result.recognition.low_confidence_fields
                if p != prefix and p not in {prefix + "." + f for f in IDENTITY}
            ]
            # Свидетельство относится к идентичности, а не к сохранённым контактам.
            for field in IDENTITY:
                if getattr(entry, field) is not None:
                    result.field_evidence[prefix + "." + field] = [
                        Evidence(
                            **entry.source_page.model_dump(),
                            # Полная внутренняя цитата может быть длиннее публичного Evidence.
                            # Буквальное значение поля уже проверено в этой цитате, его не обрезаем.
                            raw=entry.source_quote
                            if len(entry.source_quote) <= 500
                            else getattr(entry, field),
                            status="found",
                            source="image",
                            confidence=None,
                        )
                    ]
            confirmed.add(side)
        if len(confirmed) == 2:
            break
    for side in SIDES.values():
        if side in confirmed:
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
