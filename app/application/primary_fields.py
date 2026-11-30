# app/application/primary_fields.py
"""Ограниченное уточнение собственных полей, без повторного извлечения остальных фактов."""

from datetime import date

from app.application.ports import Emit
from app.application.related_dates import ValidatedRequest
from app.domain.boundaries import FixedGroup
from app.domain.errors import IntakeError
from app.domain.extractions import DetailedExtraction, Evidence
from app.domain.primary_fields import OWN_FIELDS, PrimaryFieldsReading, validate_primary_fields
from app.domain.segmentation import PageRef, windows


def requires_reading(facts: DetailedExtraction, field: str) -> bool:
    """Отличает подтверждённый факт/отсутствие от неоднозначности и отсутствующего evidence."""
    path = "requisites." + field
    if {field, path}.intersection(facts.recognition.low_confidence_fields):
        return True
    if getattr(facts.requisites, field) is not None:
        return False
    records = facts.field_evidence.get(path, [])
    if any(record.status in {"ambiguous", "unreadable"} for record in records):
        return True
    return not any(
        record.source == "image"
        and record.raw
        and record.status in {"not_present", "explicit_no_number", "not_applicable"}
        for record in records
    )


async def review_primary_fields(
    facts: DetailedExtraction,
    group: FixedGroup,
    pages: list[dict],
    prompt: str,
    request: ValidatedRequest,
    emit: Emit,
    window_pages: int,
) -> DetailedExtraction:
    """Читает новые увеличенные области последовательно, сохраняя подтверждённые другие поля."""
    pending = [field for field in OWN_FIELDS if requires_reading(facts, field)]
    if not pending:
        return facts
    result = facts.model_copy(deep=True)
    allowed = set(group.main_pages or group.pages)
    images = [
        {
            key: page[key]
            for key in (
                "file_id",
                "page_number",
                "preview",
                "header_preview",
                "footer_preview",
                "ocr_rotation",
            )
            if key in page
        }
        for page in pages
        if PageRef(file_id=page["file_id"], page_number=page["page_number"]) in allowed
    ]
    # Пять видов страницы: полный и четыре увеличенных области; до десяти изображений на запрос.
    chunks = windows(images, min(2, window_pages))
    for index, chunk in enumerate(chunks, 1):
        fields = tuple(pending)
        schema = PrimaryFieldsReading.model_json_schema()
        schema["properties"]["readings"].update(minItems=len(fields), maxItems=len(fields))
        schema["$defs"]["PrimaryFieldReading"]["properties"]["field"] = {"enum": list(fields)}
        ambiguous = set()
        chunk_refs = {PageRef(file_id=p["file_id"], page_number=p["page_number"]) for p in chunk}

        def validate(
            value: PrimaryFieldsReading, expected=fields, selected=chunk_refs, locked=ambiguous
        ):
            """Сохраняет сомнение в пределах повторов одной и той же новой области."""
            locked.update(e.field for e in value.readings if e.readability == "ambiguous")
            validate_primary_fields(value, expected, selected, locked)

        try:
            reading = await request(
                prompt,
                {
                    "task": "read_primary_fields",
                    "fields": list(fields),
                    "primary_field_details": True,
                    "group": group.model_dump(mode="json"),
                    "selected_classification": result.classification.model_dump(mode="json"),
                    "block_warnings": result.warnings,
                    "part": {
                        "part_index": index,
                        "parts_total": len(chunks),
                        "has_previous": index > 1,
                        "has_next": index < len(chunks),
                    },
                    "instruction": "Текущий этап — только запрошенные собственные реквизиты. "
                    "Новое свидетельство: увеличенные половины заголовка и нижней области. "
                    "Читай изображения независимо от OCR и прежних кандидатов; "
                    "проверь все страницы части. "
                    "Заголовок может быть не на первой физической странице. "
                    "Сначала скопируй source_quote и literal с физическим source_page. "
                    "Затем заполни value. "
                    "Номер сохраняет серию, ведущие нули, регистр, алфавит и знаки; служебный № "
                    "не входит в номер, literal — само содержание номера. Дата value — ISO, "
                    "literal сохраняет написание источника. own_header/own_requisite — только "
                    "собственная реквизитная зона текущего документа. related_document, "
                    "body_reference и signature не подтверждают собственные поля. "
                    "Явный реквизит «Дата» текущей формы рядом с подписью — own_requisite; "
                    "отдельную дату подписания другого акта не подставляй. "
                    "Дата упоминания того же договора "
                    "в теле или приложении не заменяет пустую дату в его реквизитах. "
                    "Различай дату текущего исполнительного листа "
                    "и дату связанного судебного акта. "
                    "Не смешивай самостоятельные документы в ошибочно составленной группе: "
                    "при конфликте value=null, ambiguous и warning; состав группы неизменен. "
                    "Неизвестное/отсутствующее поле — null с warning, не угадывай. "
                    "Не возвращай уже подтверждённые другие поля или полный JSON реквизитов.",
                },
                chunk,
                PrimaryFieldsReading,
                validate,
                emit,
                schema=schema,
            )
        except IntakeError as error:
            if error.code in {"lease_lost", "job_timeout"}:
                raise
            result.warnings.append(
                "Не удалось уточнить собственные поля: "
                + ", ".join(pending)
                + f" ({error.code}); подтверждённые другие факты сохранены"
            )
            result.recognition.low_confidence_fields.extend("requisites." + f for f in pending)
            break
        for entry in reading.readings:
            result.warnings.extend(entry.warnings)
            path = "requisites." + entry.field
            if entry.value is None:
                setattr(result.requisites, entry.field, None)
                result.field_evidence[path] = [
                    record
                    for record in result.field_evidence.get(path, [])
                    if record.status != "found"
                ]
                if entry.readability == "ambiguous":
                    setattr(result.primary_readability, entry.field, "ambiguous")
                    result.recognition.low_confidence_fields.append(path)
                elif getattr(result.primary_readability, entry.field) == "legible":
                    setattr(result.primary_readability, entry.field, "missing")
                if entry.source_page:
                    result.field_evidence[path].append(
                        Evidence(
                            **entry.source_page.model_dump(),
                            raw=entry.literal or (entry.source_quote or "")[:500] or None,
                            status="ambiguous"
                            if entry.readability == "ambiguous"
                            else "not_present",
                            source="image",
                            confidence=None,
                        )
                    )
                continue
            setattr(
                result.requisites,
                entry.field,
                date.fromisoformat(entry.value) if entry.field == "document_date" else entry.value,
            )
            if entry.field == "document_date":
                result.requisites.document_date_raw = entry.literal
            setattr(result.primary_readability, entry.field, "legible")
            result.field_evidence[path] = [
                Evidence(
                    **entry.source_page.model_dump(),
                    raw=entry.literal,
                    status="found",
                    source="image",
                    confidence=None,
                )
            ]
            result.recognition.low_confidence_fields = [
                f for f in result.recognition.low_confidence_fields if f not in {entry.field, path}
            ]
            pending.remove(entry.field)
        if not pending:
            break
    result.warnings = list(dict.fromkeys(result.warnings))
    result.recognition.low_confidence_fields = list(
        dict.fromkeys(result.recognition.low_confidence_fields)
    )
    return result
