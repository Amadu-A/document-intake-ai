# app/application/analysis.py
"""Полный двухстадийный VLM-конвейер; backend валидирует, но не угадывает границы."""

import asyncio
import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import ValidationError

from app.application.document_processing import ProcessDocument, part_context
from app.application.extraction_validation import FieldRuleError, validate_details
from app.application.financial_parties import review_financial_parties
from app.application.inference_schema import extraction_schema
from app.application.one_c_projection import (
    canonical_organization,
    project_one_c,
    supported_direction,
)
from app.application.pairwise import Pairwise
from app.application.ports import OCR, AnalysisSettings, Emit, JobRepository, Storage, Vision
from app.application.primary_fields import review_primary_fields
from app.application.related_dates import review_court_dates
from app.application.vlm_diagnostics import VlmAttempt, diagnostic_document, schema_issue
from app.core.observability import report_failure, timed
from app.domain.boundaries import AttachmentPages, FixedGroup
from app.domain.document_kinds import catalog_json
from app.domain.document_names import document_filename
from app.domain.document_processing import (
    MAX_VLM_PAGES,
    DocumentCheckpoint,
    DocumentClassification,
    DocumentProcessing,
)
from app.domain.errors import IntakeError, LeaseLost
from app.domain.extraction import ExtractionDraft, PrimaryDateReading
from app.domain.extractions import DetailedExtraction, DetailedFacts
from app.domain.financial_parties import FinancialPartiesReading
from app.domain.jobs import Job
from app.domain.related_dates import RelatedDatesReading
from app.domain.schema import (
    AttachmentFile,
    BatchResult,
    Classification,
    Document,
    DocumentRoot,
    Extracted,
    OneC,
    SourceFile,
)
from app.domain.segmentation import PageRef, page_spans, windows
from app.domain.taxonomy import taxonomy_json


def page_context(pages: list[dict]) -> list[dict]:
    """Передаёт модели глобальные адреса и OCR, исключая приватные filesystem paths."""
    return [
        {
            "file_id": p["file_id"],
            "page_number": p["page_number"],
            "ocr": p.get("ocr", ""),
            "ocr_truncated": p.get("ocr_truncated", False),
        }
        for p in pages
    ]


def oriented_pages(pages: list[dict], angles: dict[tuple[str, int], int]) -> list[dict]:
    """Передаёт адаптерам поворот относительно оригинала с прежним физическим адресом."""
    result = []
    for page in pages:
        key = (page["file_id"], page["page_number"])
        result.append({**page, "ocr_rotation": angles[key]} if key in angles else page)
    return result


def validate_extraction(facts: Extracted, group: FixedGroup, organization: str | None) -> None:
    """Проверяет контекст направления и сохранность приложений без подмены модельных фактов."""
    organization = canonical_organization(organization)
    if not organization and facts.classification.direction is not None:
        raise IntakeError(
            "schema_validation_failed", "Без organization_hint направление должно быть null"
        )
    if facts.classification.direction is None and not facts.warnings:
        raise IntakeError("schema_validation_failed", "Неизвестное направление требует warning")
    if not facts.classification.is_letter and not facts.warnings:
        raise IntakeError(
            "schema_validation_failed", "Предварительный вид неписьма требует warning"
        )
    if any(getattr(facts.one_c, field) is not None for field in type(facts.one_c).model_fields):
        raise IntakeError(
            "schema_validation_failed", "Поля one_c формирует backend; VLM должна вернуть все null"
        )
    if facts.classification.direction is not None and (
        facts.classification.direction != supported_direction(facts.requisites, organization)
    ):
        raise IntakeError(
            "schema_validation_failed",
            "Направление противоречит сторонам документа или не подтверждено обслуживаемой "
            "организацией. Уточни sender/recipient по изображению; при конфликте direction=null "
            "и предупреждение, не меняй юридический род документа.",
        )
    if facts.requisites.delivery_channel not in {None, "unknown"}:
        raise IntakeError("schema_validation_failed", "Способ доставки не задан входным контекстом")
    if facts.classification.document_root == DocumentRoot.PROCEDURAL and any(
        amount.type.casefold().replace("_", " ").strip()
        in {"fine", "штраф", "administrative fine", "административный штраф"}
        for amount in facts.requisites.amounts
    ):
        raise IntakeError(
            "schema_validation_failed",
            "В процессуальном документе тип fine/штраф без контекста недостаточен. "
            "Уточни по источнику, относится ли сумма к действующему постановлению или "
            "к прекращённому/отменённому делу, и явно отрази это в amounts[].type. "
            "Не определяй исход по умолчанию и не меняй сумму.",
        )
    if isinstance(facts, ExtractionDraft):
        for field in ("document_number", "document_date"):
            path = f"requisites.{field}"
            reading = getattr(facts.primary_readability, field)
            value = getattr(facts.requisites, field)
            uncertain = set(facts.recognition.low_confidence_fields)
            if (reading == "legible") != (value is not None) or (
                reading == "ambiguous"
                and (not uncertain.intersection({field, path}) or not facts.warnings)
            ):
                raise IntakeError(
                    "schema_validation_failed",
                    f"{path} противоречит primary_readability={reading}. "
                    "Перепроверь изображение: legible — однозначно читаемое значение; "
                    "missing — null; ambiguous — null, warning и путь в low_confidence_fields. "
                    "Низкая уверенность сама по себе не означает неоднозначность. "
                    "Не подставляй вероятный вариант из OCR.",
                )
    primary = group.pages[0].file_id
    if isinstance(group, FixedGroup):
        allowed = {p.page_number for p in group.pages if p.file_id == primary}
        used = set()
        for attachment in facts.requisites.attachments:
            span = attachment.page_range
            if not span:
                continue
            if len(span) != 2 or span[0] > span[1]:
                raise IntakeError("schema_validation_failed", "Некорректный диапазон приложения")
            numbers = set(range(span[0], span[1] + 1))
            if not numbers.issubset(allowed) or used.intersection(numbers):
                raise IntakeError(
                    "schema_validation_failed",
                    "Приложение выходит за утверждённые страницы или повторяется",
                )
            used.update(numbers)
        return


@dataclass(frozen=True, slots=True)
class DocumentOutcome:
    """Независимый результат одного задания пула; сборщик читает его после завершения задач."""

    document_id: str
    artifact: dict
    group: FixedGroup
    facts: DetailedFacts | Extracted
    processing: DocumentProcessing
    fingerprint: str


def document_fingerprint(job: Job, group: FixedGroup) -> str:
    """Учитывает утверждённые углы блока и сохраняет старый хеш для исходной обработки."""
    data = [
        "document-processing-v2",
        job.prompts["extraction"],
        [p.model_dump() for p in group.pages],
    ]
    angles = job.page_angles()
    turns = [angles.get((page.file_id, page.page_number)) for page in group.pages]
    if any(angle is not None for angle in turns):
        data.append(turns)
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def reusable_document(job: Job, group: FixedGroup) -> DocumentCheckpoint | None:
    """Сверяет fingerprint, индекс и точные страницы checkpoint перед повторным использованием."""
    cached = job.document_results.get(str(group.document_index))
    return (
        cached
        if cached
        and (
            cached.fingerprint == document_fingerprint(job, group)
            and cached.group.document_index == group.document_index
            and cached.processing.segment_index == group.document_index
            and cached.group.pages == group.pages
            and cached.processing.status != "processing"
        )
        else None
    )


class Analyze:
    """Оркестрирует OCR, два VLM-прохода, PDF и атомарную публикацию результата."""

    def __init__(
        self,
        repository: JobRepository,
        storage: Storage,
        vision: Vision,
        ocr: OCR,
        settings: AnalysisSettings,
    ) -> None:
        """Получает зависимости; транспорт и конкретные драйверы здесь не создаются."""
        self.repository, self.storage, self.vision = repository, storage, vision
        self.ocr, self.settings = ocr, settings
        self.pairwise = Pairwise(repository, vision, settings)
        self.documents = ProcessDocument(settings, self._validated)
        self.document_slots = asyncio.Semaphore(settings.document_extraction_concurrency)

    async def _validated(
        self,
        prompt: str,
        context: dict,
        pages: list[dict],
        model,
        validate,
        emit: Emit,
        *,
        schema: dict | None = None,
    ):
        """Повторяет запрос с обратной связью; уточнённая схема не заменяет серверную проверку."""
        feedback = []
        last_code = "schema_validation_failed"
        uncertain_fields = set()
        candidate = context.get("candidate")
        if issubclass(model, ExtractionDraft) and context.get("candidate"):
            uncertain_fields.update(model.model_validate(context["candidate"]).uncertain_fields())
        operation_id = uuid4().hex
        for attempt in range(1, self.settings.model_attempts + 1):
            trace = VlmAttempt(operation_id, context, attempt)
            rule = field_path = None
            try:
                request_schema = model.model_json_schema() if schema is None else schema
                if uncertain_fields:
                    request_schema = deepcopy(request_schema)
                    for field in uncertain_fields:
                        requisites_key = request_schema["properties"]["requisites"]["$ref"].split(
                            "/"
                        )[-1]
                        request_schema["$defs"][requisites_key]["properties"][field] = {
                            "type": "null"
                        }
                        request_schema["$defs"]["PrimaryReadability"]["properties"][field] = {
                            "type": "string",
                            "enum": ["ambiguous"],
                        }
                request_context = {**context, "validation_errors": feedback}
                if candidate is not None:
                    request_context["candidate"] = candidate
                if attempt > 1 and issubclass(model, ExtractionDraft) and candidate is not None:
                    request_context["revision_instruction"] = (
                        "Исправь нарушения из validation_errors в предыдущем candidate. "
                        "Независимые однозначно прочитанные реквизиты сохрани; ошибка номера "
                        "не делает дату неоднозначной и наоборот. Не заменяй прочитанную дату "
                        "датой приложения. Пересматривай другой факт только при явном "
                        "противоречии изображению, отмечая причину в warnings."
                    )
                with trace.bind():
                    raw = await self.vision.request(
                        prompt,
                        request_context,
                        pages,
                        request_schema,
                        emit,
                    )
                parsed = model.model_validate(raw)
                if isinstance(
                    parsed, (RelatedDatesReading, DocumentClassification, FinancialPartiesReading)
                ):
                    candidate = parsed.model_dump(mode="json")
                if isinstance(parsed, ExtractionDraft):
                    candidate = parsed.model_dump(mode="json")
                    uncertain_fields.update(parsed.uncertain_fields())
                    if any(
                        getattr(parsed.requisites, field) is not None
                        or getattr(parsed.primary_readability, field) != "ambiguous"
                        for field in uncertain_fields
                    ):
                        raise FieldRuleError(
                            "uncertainty_locked",
                            "primary_readability",
                            "VLM отметила неоднозначность реквизитов "
                            f"{['requisites.' + field for field in sorted(uncertain_fields)]}. "
                            "Верни для них null, ambiguous, "
                            "warning и путь в low_confidence_fields. Повтор без нового "
                            "источника не должен превращать уже отмеченное сомнение в факт.",
                        )
                validate(parsed)
                trace.complete("accepted")
                return parsed
            except ValidationError as exc:
                feedback = [
                    {"path": list(e["loc"]), "type": e["type"], "message": e["msg"]}
                    for e in exc.errors(include_input=False, include_url=False)
                ]
                last_code = "schema_validation_failed"
                trace.reason = "schema"
                rule, field_path = schema_issue(feedback[0], request_schema)
            except IntakeError as exc:
                if exc.code == "lease_lost":
                    raise
                last_code = exc.code
                feedback = [{"code": exc.code, "message": exc.message}]
                if last_code == "schema_validation_failed":
                    trace.reason = "validation"
                if isinstance(exc, FieldRuleError):
                    rule, field_path = exc.rule, exc.field_path
            trace.complete(
                "failed" if attempt == self.settings.model_attempts else "rejected",
                rule=rule,
                field_path=field_path,
            )
            await emit(
                "model_retry",
                {
                    "attempt": attempt,
                    "code": last_code,
                    "schema": model.__name__,
                    "task": context.get("task"),
                },
            )
            if attempt < self.settings.model_attempts:
                await asyncio.sleep(min(2 ** (attempt - 1), 4))
        raise IntakeError(
            last_code, "Модель не вернула проверенный результат после ограниченных повторов"
        )

    async def _extract(
        self,
        job: Job,
        group: FixedGroup,
        pages: list[dict],
        emit: Emit,
        classification: Classification | None = None,
        selection: DocumentClassification | None = None,
    ) -> DetailedFacts:
        """Извлекает факты всей группы; большие комплекты согласует повторным VLM-проходом."""
        turns = (
            {(p.file_id, p.page_number): p.clockwise_degrees for p in selection.page_rotations}
            if selection
            else {}
        )
        turns.update(job.page_angles())
        adjusted = oriented_pages(pages, turns)
        if any(
            before.get("ocr_rotation", 0) != after.get("ocr_rotation", 0)
            for before, after in zip(pages, adjusted, strict=True)
        ):

            async def normalized_emit(kind: str, data: dict) -> None:
                """Повтор OCR того же блока не сбрасывает завершённый глобальный счётчик страниц."""
                await emit("ocr_normalization_progress" if kind == "ocr_progress" else kind, data)

            pages = await self.ocr.recognize(adjusted, normalized_emit)
        organization = canonical_organization(job.organization_hint)
        schema = extraction_schema(
            organization,
            classification,
            detailed=True,
            profile=selection.kind_code if selection else None,
        )
        first_main = next(iter(group.main_pages or group.pages))
        context = {
            "task": "extract_document",
            "selected_kind_code": selection.kind_code if selection else None,
            "document_kinds": json.loads(catalog_json()),
            "organization_hint": organization,
            "footer_details": True,
            "header_details": len(group.pages) == 1,
            "header_detail_page": first_main.model_dump() if len(group.pages) > 1 else None,
            "field_rules": {
                "requisites." + field: prop["description"]
                for field, prop in schema["$defs"]["DetailedRequisites"]["properties"].items()
                if prop.get("description")
            },
            "catalog": json.loads(taxonomy_json()),
            "group": group.model_dump(mode="json"),
            "rules": "attachment_file создаёт backend и в ответ его не включать. "
            "Только для писем вид/подвид при известном направлении равны узлам template_path. "
            "Без контекста организации direction=null, template_path=[], warning. "
            "Направление независимо от is_letter: у повестки, решения, постановления "
            "возможно incoming/outgoing при подтверждённой организации, но род остаётся "
            "юридическим, template_path=[]; one_c ВСЕ поля null, их формирует backend. "
            "При конфликте организации с sender/recipient — direction=null и warning. "
            "Неписьма имеют предварительный вид и warning. Неизвестный способ получения "
            "и форма хранения — null. Не вычисляй внутренние номера/статусы 1С. "
            "Неизвестное направление не меняет род письма: оно остаётся перепиской. "
            "Определи сам документ, а не род упомянутого в нём договора или приложения. "
            "Конверт/адресный оборот в main_pages — технический носитель, не юридический род; "
            "определи род по содержательному вложению. "
            "Номер и дата документа относятся к основной части group.main_pages; "
            "Сохраняй собственный номер с серией и ведущими нулями, без служебного маркера №. "
            "Дата в реквизитной зоне самостоятельна: ссылки в теле на тот же договор, "
            "даты связанных актов, отдельных подписаний и приложений "
            "не заполняют пустую собственную дату. Явный реквизит «Дата» текущей формы "
            "рядом с подписью допустим как собственная дата: отличай его от отдельного события. "
            "номера/даты связанных документов сохраняются в related_entities/attachments. "
            "При расхождении OCR с изображением проверяй оригинальное изображение. "
            "В related_entities.contracts не подставляй ИКЗ/идентификатор закупки, "
            "номер распоряжения реализации или спецификации вместо номера договора. "
            "У них отдельные роли. Год каждой связанной даты перепроверь по изображению. "
            "Буквальные field_evidence читай с изображения, не копируй ошибочные цифры OCR. "
            "Для sender/recipient выбирай полное напечатанное имя стороны из реквизитов "
            "того же документа; инициалы подписанта не заменяют доступное полное имя стороны. "
            "При отсутствии полного имени не расшифровывай инициалы по догадке. "
            "Нечитаемое значение оставь null с предупреждением. "
            "Проверь requisites.response_required отдельно от пустого one_c: для "
            "решения о прекращении производства без запроса письменного ответа — false; "
            "для повестки/постановления об удержании без установленного запроса — null; "
            "true только при явно требуемом письменном ответе.",
        }
        if classification is not None:
            context["selected_classification"] = classification.model_dump(mode="json")
            context["letter_template"] = {
                "kind": classification.document_kind,
                "subkind": classification.document_subkind,
                "template_path": classification.template_path,
            }
            context["rules"] += (
                " Классификация уже определена для всего блока. Извлекай реквизиты "
                "по выбранному профилю, включая неписьма; не меняй тип по его приложениям."
            )
        if isinstance(group, FixedGroup):
            context["rules"] += (
                " Страницы группы утверждены и неизменяемы. Определи основную часть и "
                "фактически присутствующие приложения только внутри group.pages. "
                "Пустые main_pages/attachments означают, что внутренний состав ещё не распознан; "
                "это не запрет находить приложения. Не переноси страницы между регистрациями. "
                "page_range — физические номера первого источника группы; для сложного "
                "межфайлового приложения без однозначного диапазона оставь [] и warning."
            )
        if len(group.pages) > 64:
            physical = job.page_refs() or group.pages
            context["group"] = {
                "document_index": group.document_index,
                "spans": page_spans(group.pages, physical),
                "main_spans": page_spans(group.main_pages, physical),
                "attachments": [
                    {"kind": a.kind, "spans": page_spans(a.pages, physical), "relation": a.relation}
                    for a in group.attachments
                ],
                "status": group.status,
            }
            context["position_map"] = [
                {"file_id": s.file_id, "page_count": s.page_count} for s in job.sources
            ] or [{"file_id": physical[0].file_id, "page_count": len(physical)}]
            context["rules"] += (
                " spans/main_spans — включительные сквозные позиции от 1; "
                "преобразуй page_range приложений обратно в физические номера первого источника."
            )
        size = min(MAX_VLM_PAGES, self.settings.vlm_window_pages)
        chunks = windows(pages, size, min(self.settings.vlm_overlap_pages, size - 1))

        def validate_type(value: ExtractionDraft) -> None:
            """Проверяет выбранный тип и при неполном окне, и при итоговом согласовании."""
            if classification is not None and value.classification != classification:
                raise IntakeError(
                    "schema_validation_failed",
                    "Тип блока не должен меняться при извлечении реквизитов",
                )
            if isinstance(value, DetailedExtraction):
                validate_details(value, selection, pages, group.main_pages)

        async def finish(value: DetailedExtraction) -> DetailedFacts:
            """Уточняет неподтверждённые поля новым свидетельством и проверяет весь результат."""
            if selection:
                value.warnings = list(dict.fromkeys([*value.warnings, *selection.warnings]))
            value = await review_primary_fields(
                value,
                group,
                pages,
                job.prompts["extraction"],
                self._validated,
                emit,
                self.settings.vlm_window_pages,
            )
            value = await review_financial_parties(
                value,
                group,
                pages,
                job.prompts["extraction"],
                self._validated,
                emit,
                self.settings.vlm_window_pages,
            )
            validate_extraction(value, group, job.organization_hint)
            validate_type(value)
            return value.facts()

        if len(chunks) == 1:
            context["part"] = part_context(job, group, 1, 1)
            date_reading = None
            if group.attachments and group.main_pages:
                main = set(group.main_pages)
                main_images = [
                    p
                    for p in pages
                    if PageRef(file_id=p["file_id"], page_number=p["page_number"]) in main
                ]

                def validate_date(reading: PrimaryDateReading) -> None:
                    """Проверяет читаемость и адрес основной страницы без угадывания даты."""
                    if (reading.readability == "legible") != (reading.document_date is not None):
                        raise IntakeError(
                            "schema_validation_failed", "Читаемость даты противоречит значению"
                        )
                    if reading.source_page is not None and reading.source_page not in main:
                        raise IntakeError(
                            "schema_validation_failed", "Дата ссылается не на основную часть"
                        )
                    if reading.readability == "legible" and reading.source_page is None:
                        raise IntakeError(
                            "schema_validation_failed", "Читаемая дата требует адрес страницы"
                        )
                    if reading.readability == "ambiguous" and not reading.warnings:
                        raise IntakeError(
                            "schema_validation_failed", "Неоднозначная дата требует warning"
                        )

                date_reading = await self._validated(
                    job.prompts["extraction"],
                    {
                        "task": "read_primary_document_date",
                        "footer_details": True,
                        "header_detail_page": first_main.model_dump(),
                        "main_pages": [p.model_dump() for p in group.main_pages],
                        "instruction": "Прочитай ТОЛЬКО собственную дату составления основного "
                        "документа по изображениям, независимо от OCR. Не используй даты "
                        "договоров, расчётов или приложений. День/месяц могут быть рукописными, "
                        "а год печатным: это одна дата. Сомнение в номере не относится к дате. "
                        "legible — однозначное чтение и source_page; missing/ambiguous — null; "
                        "при неоднозначности warning. Верни только поля переданной схемы; "
                        "полный Extracted сейчас не нужен.",
                    },
                    main_images,
                    PrimaryDateReading,
                    validate_date,
                    emit,
                )
                value = date_reading.document_date
                schema["$defs"]["DetailedRequisites"]["properties"]["document_date"] = (
                    {"type": "string", "format": "date", "const": value.isoformat()}
                    if value is not None
                    else {"type": "null"}
                )
                schema["$defs"]["PrimaryReadability"]["properties"]["document_date"] = {
                    "type": "string",
                    "enum": [date_reading.readability],
                }
                context["primary_date_evidence"] = date_reading.model_dump(mode="json")
                context["rules"] += (
                    " Собственная дата уже независимо прочитана VLM на основных страницах "
                    "без OCR: сохрани primary_date_evidence, не подменяй её датами приложений."
                )

            def validate_facts(value: ExtractionDraft) -> None:
                """Сверяет полный ответ с независимым визуальным чтением даты."""
                validate_extraction(value, group, job.organization_hint)
                validate_type(value)
                if date_reading is not None and (
                    value.requisites.document_date != date_reading.document_date
                    or value.primary_readability.document_date != date_reading.readability
                ):
                    raise IntakeError(
                        "schema_validation_failed",
                        "Собственная дата противоречит независимому primary_date_evidence VLM; "
                        "сохрани его значение и читаемость, не подменяй датой приложения/OCR.",
                    )

            facts = await self._validated(
                job.prompts["extraction"],
                {**context, "pages": page_context(pages)},
                pages,
                DetailedExtraction,
                validate_facts,
                emit,
                schema=schema,
            )
            # Метки OCR лишь указывают, что нужно ещё раз посмотреть изображение;
            # значения не копируются из OCR и не вычисляются backend.
            ocr_text = " ".join(p.get("ocr", "") for p in pages).upper()
            missing = [
                f"requisites.sender.{field}"
                for field, label in (("inn", "ИНН"), ("kpp", "КПП"), ("ogrn", "ОГРН"))
                if facts.classification.is_letter
                and getattr(facts.requisites.sender, field) is None
                and label in ocr_text
            ]
            if (
                facts.classification.is_letter
                and not facts.requisites.related_entities.invoices
                and re.search(r"\bСЧ[ЕЁ]Т(?:А|У)?\s*№", ocr_text)
            ):
                missing.append("requisites.related_entities.invoices")
            if missing:
                facts = await self._validated(
                    job.prompts["extraction"],
                    {
                        **context,
                        "pages": page_context(pages),
                        "candidate": facts.model_dump(mode="json"),
                        "verification_fields": missing,
                        "instruction": "Одна дополнительная проверка полноты поисковых реквизитов. "
                        "Метки OCR не доказывают значение или принадлежность отправителю. "
                        "Перечитай бланк, фрагменты и ссылки по изображению; каждый реквизит "
                        "независимо. Отличай банковский счёт от счёта на оплату: банк не попадает "
                        "в related_entities.invoices. Верни полный JSON: "
                        "достоверные факты сохрани, "
                        "связанные судебные даты проверь по каждому номеру отдельно: "
                        "дату судебного приказа не теряй, а дату текущего постановления/"
                        "заседания не переноси в дату дела или исполнительного производства "
                        "без явного указания в источнике. "
                        "неоднозначные оставь null с warning/low_confidence_fields. "
                        "Не подставляй реквизиты получателя или другого документа.",
                    },
                    pages,
                    DetailedExtraction,
                    validate_facts,
                    emit,
                    schema=schema,
                )
            if not group.attachments and facts.requisites.attachments:
                attachments = []
                for attachment in facts.requisites.attachments:
                    span = attachment.page_range
                    if span:
                        attachments.append(
                            AttachmentPages(
                                kind=attachment.title or "Приложение",
                                pages=[
                                    p
                                    for p in group.pages
                                    if p.file_id == group.pages[0].file_id
                                    and span[0] <= p.page_number <= span[1]
                                ],
                                relation="Приложение, распознанное VLM внутри утверждённой группы",
                            )
                        )
                nested = {p for a in attachments for p in a.pages}
                main = [p for p in group.pages if p not in nested]
                if attachments and main:
                    group.main_pages, group.attachments = main, attachments
                    return await self._extract(job, group, pages, emit, classification, selection)
            if date_reading is not None:
                facts.warnings = list(dict.fromkeys([*facts.warnings, *date_reading.warnings]))
            if facts.requisites.related_entities.court_cases:
                facts = await review_court_dates(
                    facts, pages, first_main, job.prompts["extraction"], self._validated, emit
                )
            await emit("document_part_completed", {"part_index": 1, "parts_total": 1})
            return await finish(facts)
        evidence = []
        for index, chunk in enumerate(chunks, 1):
            partial = await self._validated(
                job.prompts["extraction"],
                {
                    **context,
                    "pages": page_context(chunk),
                    "part": part_context(job, group, index, len(chunks)),
                    "instruction": "Собери факты окна группы с физическими page_range, "
                    "Не выдавай недоступные факты. Это продолжение того же блока. "
                    "Учитывай has_previous/has_next. Итог будет согласован отдельно.",
                },
                chunk,
                DetailedExtraction,
                validate_type,
                emit,
                schema=schema,
            )
            await emit("document_part_completed", {"part_index": index, "parts_total": len(chunks)})
            evidence.append(
                {
                    "pages": [
                        {"file_id": p["file_id"], "page_number": p["page_number"]} for p in chunk
                    ],
                    "facts": partial.model_dump(mode="json"),
                }
            )
        fan_in = self.settings.vlm_reconciliation_windows
        while len(evidence) > fan_in:
            reduced = []
            for offset in range(0, len(evidence), fan_in):
                block = evidence[offset : offset + fan_in]
                partial = await self._validated(
                    job.prompts["extraction"],
                    {
                        **context,
                        "window_evidence": block,
                        "instruction": "Промежуточный уровень согласования фактов. "
                        "Удали дубли перекрытий, сохрани все факты и противоречия в warnings. "
                        "Не меняй утверждённые регистрационные границы.",
                    },
                    [],
                    DetailedExtraction,
                    validate_type,
                    emit,
                    schema=schema,
                )
                reduced.append({"facts": partial.model_dump(mode="json")})
            evidence = reduced

        def validate_result(value: ExtractionDraft) -> None:
            """Не позволяет согласованию изменить тип или выйти за страницы блока."""
            validate_extraction(value, group, job.organization_hint)
            validate_type(value)

        result = await self._validated(
            job.prompts["extraction"],
            {
                **context,
                "window_evidence": evidence,
                "instruction": "Согласуй факты по всему комплекту. Удали дубли перекрытий, "
                "сохрани конфликты в warnings и все приложения проверенного плана.",
            },
            [],
            DetailedExtraction,
            validate_result,
            emit,
            schema=schema,
        )
        return await finish(result)

    async def _extract_document(
        self,
        job: Job,
        group: FixedGroup,
        selected: list[dict],
        document_id: str,
        artifact: dict,
        plan_warnings: list[str],
        excluded: bool,
        emit: Emit,
    ) -> DocumentOutcome:
        """Возвращает собственные факты/группу/артефакт, не меняя общий manifest или файлы."""
        group = group.model_copy(deep=True)
        selected, artifact = deepcopy(selected), deepcopy(artifact)
        index = group.document_index

        async def document_emit(kind: str, data: dict, identifier=document_id) -> None:
            """Привязывает диагностику к одному PDF без выдачи реквизитов в статусе."""
            if kind == "document_processing":
                await emit(kind, {"document_id": identifier, "processing": data})
            else:
                await emit(kind, data)

        fingerprint = document_fingerprint(job, group)
        cached = reusable_document(job, group)
        if cached:
            facts, processing = (
                cached.facts.model_copy(deep=True),
                cached.processing.model_copy(deep=True),
            )
            group = cached.group.model_copy(deep=True)
        else:
            with diagnostic_document(index):
                facts, processing = await self.documents.run(
                    job, group, selected, self._extract, document_emit
                )
        if not group.main_pages:
            group.main_pages = list(group.pages)
        artifact["group"] = group.model_dump(mode="json")
        facts.one_c = (
            project_one_c(facts, job.organization_hint)
            if processing.status == "recognized"
            else OneC(organization=canonical_organization(job.organization_hint))
        )
        facts.recognition.ocr_engine = "docling"
        facts.warnings.extend(plan_warnings)
        if excluded:
            facts.warnings.append("В пакете есть явно исключённые страницы; оригиналы сохранены")
        if facts.recognition.low_confidence_fields:
            facts.warnings.append("Некоторые реквизиты распознаны с низкой уверенностью")
        confidence = facts.classification.confidence
        if confidence is not None and confidence < 0.7:
            facts.warnings.append("Низкая уверенность VLM в классификации")
        if any(p.get("ocr_truncated") for p in selected):
            facts.warnings.append("OCR-контекст части страниц ограничен; VLM получила изображения")
        if group.confidence is not None and group.confidence < 0.7:
            facts.warnings.append("Низкая уверенность VLM в группировке страниц")
        primary = group.pages[0].file_id
        if any(p.file_id != primary for p in group.pages):
            facts.warnings.append("PDF-комплект объединяет несколько исходных файлов; см. manifest")
        for attachment in group.attachments:
            numbers = [p.page_number for p in attachment.pages]
            if numbers and (
                any(p.file_id != primary for p in attachment.pages)
                or numbers != list(range(min(numbers), max(numbers) + 1))
            ):
                facts.warnings.append(
                    "Сложный состав приложения: физические страницы указаны в manifest"
                )
        artifact["file_name"] = document_filename(index, facts)
        facts.warnings = list(dict.fromkeys(facts.warnings))
        return DocumentOutcome(document_id, artifact, group, facts, processing, fingerprint)

    async def _extract_documents(
        self,
        job: Job,
        groups: list[FixedGroup],
        artifacts: list[tuple[str, dict]],
        lookup: dict,
        plan_warnings: list[str],
        excluded: bool,
        emit: Emit,
    ) -> list[DocumentOutcome]:
        """Фиксированный пул возвращает независимые списки; только короткая публикация общая."""
        pending = iter(enumerate(groups, 1))
        completed = {g.document_index for g in groups if reusable_document(job, g)}
        active: set[int] = set()
        publication = asyncio.Lock()

        async def progress() -> None:
            """Пишет уникальный монотонный счётчик и фактическую активность под одним lock."""
            await emit(
                "extraction_progress",
                {
                    "completed": len(completed),
                    "total": len(groups),
                    "active": len(active),
                },
            )
            await emit(
                "stage",
                {
                    "stage": "extraction_vlm",
                    "progress": 50 + 40 * len(completed) // len(groups),
                },
            )

        async def work() -> list[DocumentOutcome]:
            """Берёт индекс без await в next; сохраняет checkpoint до следующего блока."""
            results = []
            for index, group in pending:
                async with self.document_slots:
                    async with publication:
                        if index not in completed:
                            active.add(index)
                        await progress()
                    document_id, artifact = artifacts[index - 1]
                    selected = [lookup[(p.file_id, p.page_number)] for p in group.pages]
                    outcome = await self._extract_document(
                        job,
                        group,
                        selected,
                        document_id,
                        artifact,
                        plan_warnings,
                        excluded,
                        emit,
                    )
                    async with publication:
                        await emit(
                            "document_completed",
                            {
                                "document_id": outcome.document_id,
                                "artifact": outcome.artifact,
                                "checkpoint": DocumentCheckpoint(
                                    fingerprint=outcome.fingerprint,
                                    facts=outcome.facts,
                                    group=outcome.group,
                                    processing=outcome.processing,
                                    extraction_schema_version="2.0",
                                ).model_dump(mode="json"),
                            },
                        )
                        completed.add(index)
                        active.discard(index)
                        await progress()
                    results.append(outcome)
            return results

        tasks = [
            asyncio.create_task(work())
            for _ in range(min(len(groups), self.settings.document_extraction_concurrency))
        ]
        running = asyncio.gather(*tasks)
        try:
            parts = await asyncio.shield(running)
            return sorted((r for part in parts for r in part), key=lambda r: r.group.document_index)
        finally:
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            # Повторная отмена watchdog/shutdown не прерывает cleanup HTTP/checkpoint корутин.
            closing = asyncio.gather(running, *tasks, return_exceptions=True)
            cancelled = False
            while True:
                try:
                    await asyncio.shield(closing)
                    break
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError

    async def _prepared(self, job: Job, emit: Emit) -> Job:
        """Продолжает с durable preview checkpoint и не конвертирует готовый пакет повторно."""
        if job.preview_complete:
            return job
        if job.manifest.get("preview_complete"):
            return await self.repository.complete_preview(job.id, job.fence, job.manifest)
        await emit("stage", {"stage": "preparing_preview", "progress": 5})
        _, manifest = await self.storage.normalize(job, emit)
        return await self.repository.complete_preview(job.id, job.fence, manifest)

    @timed("prepare_preview")
    async def prepare(self, job: Job) -> None:
        """Готовит только рендеры; OCR/VLM не вызываются, ожидание пользователя не держит lease."""

        async def emit(kind: str, data: dict) -> None:
            """Защищает каждый progressive checkpoint fencing-поколением подготовки."""
            await self.repository.checkpoint(job.id, job.fence, kind, data)

        try:
            await self._prepared(job, emit)
        except LeaseLost:
            raise
        except IntakeError as exc:
            await self.repository.finish(
                job.id, job.fence, None, {}, {"code": exc.code, "message": exc.message}, False
            )
        except Exception as exc:
            report_failure(exc)
            await self.repository.finish(
                job.id,
                job.fence,
                None,
                {},
                {"code": "preview_failed", "message": "Не удалось подготовить страницы"},
                False,
            )

    @timed("analyze_documents")
    async def execute(self, job: Job) -> None:
        """Выполняет выбранный режим и публикует только validated JSON по заблокированному плану."""
        manifest = job.manifest

        async def emit(kind: str, data: dict) -> None:
            """Каждая запись проверяет fence; устаревший worker не публикует свои данные."""
            await self.repository.checkpoint(job.id, job.fence, kind, data)

        async def recognize(selected: list[dict]) -> list[dict]:
            """Публикует фактический OCR-прогресс, включая адаптеры без промежуточных событий."""
            counter = job.work_progress.get("ocr")
            await emit(
                "ocr_progress",
                {
                    "completed": counter.completed
                    if counter and counter.total == len(selected)
                    else 0,
                    "total": len(selected),
                },
            )
            recognized_pages = await self.ocr.recognize(selected, emit)
            await emit("ocr_progress", {"completed": len(recognized_pages), "total": len(selected)})
            return recognized_pages

        try:
            job = await self._prepared(job, emit)
            if job.status != "running":
                return
            manifest = job.manifest
            pages = manifest["pages"]
            recognized = None
            if not job.skip_segmentation and job.approved_plan is None:
                if job.proposed_plan is None:
                    await emit("stage", {"stage": "docling", "progress": 15})
                    recognized = await recognize(oriented_pages(pages, job.page_angles()))
                    await emit("stage", {"stage": "segmentation_vlm", "progress": 35})
                    plan = await self.pairwise.run(job, recognized, emit)
                    job = await self.repository.propose(job.id, job.fence, plan)
                else:
                    job = await self.repository.propose(job.id, job.fence, job.proposed_plan)
                if job.status == "awaiting_confirmation":
                    return
            job = await self.repository.lock_plan(job.id, job.fence)
            manifest = {**job.manifest, "documents": {}}
            groups = [
                FixedGroup(document_index=i, pages=list(d.pages))
                for i, d in enumerate(job.approved_plan.documents, 1)
            ]
            manifest["plan"] = job.approved_plan.model_dump(mode="json")
            manifest["excluded_pages"] = [
                p.model_dump(mode="json") for p in job.approved_plan.excluded_pages
            ]
            # Проверка фактического размера PDF делается до OCR/extraction ручного режима.
            saved_ids = {
                item["group"]["document_index"]: (identifier, item["group"].get("pages"))
                for identifier, item in job.manifest.get("documents", {}).items()
                if item.get("group", {}).get("document_index") is not None
            }
            documents = {}
            for group in groups:
                saved = saved_ids.get(group.document_index)
                document_id = (
                    saved[0]
                    if saved and saved[1] == [p.model_dump() for p in group.pages]
                    else str(
                        uuid5(
                            NAMESPACE_URL,
                            f"{job.id}:{job.approved_revision}:{group.document_index}",
                        )
                    )
                )
                documents[document_id] = group.pages
            prepared = await self.storage.pdf(job, documents, self.repository.is_active)
            artifacts = [(identifier, prepared[identifier]) for identifier in documents]
            manifest["documents"] = {
                identifier: {**artifact, "group": group.model_dump(mode="json")}
                for (identifier, artifact), group in zip(artifacts, groups, strict=True)
            }
            needed = {p for group in groups for p in group.pages}
            if recognized is None:
                selected_pages = [
                    p
                    for p in pages
                    if PageRef(file_id=p["file_id"], page_number=p["page_number"]) in needed
                ]
                await emit("stage", {"stage": "docling", "progress": 40})
                recognized = await recognize(oriented_pages(selected_pages, job.page_angles()))
            files = {
                s.file_id: SourceFile(
                    file_id=s.file_id,
                    file_name=s.file_name,
                    file_url="",
                    mime_type=s.mime_type,
                    documents=[],
                )
                for s in job.sources
            }
            plan_warnings = (
                ["Проблемные переходы OCR явно подтверждены пользователем"]
                if any(p.status != "completed" for p in job.comparisons)
                else []
            )
            has_warnings = bool(plan_warnings or manifest["excluded_pages"]) or any(
                p.get("ocr_truncated") for p in recognized
            )
            lookup = {(p["file_id"], p["page_number"]): p for p in recognized}
            retained = [str(g.document_index) for g in groups if reusable_document(job, g)]
            await self.repository.begin_documents(
                job.id, job.fence, manifest["documents"], retained
            )
            outcomes = await self._extract_documents(
                job,
                groups,
                artifacts,
                lookup,
                plan_warnings,
                bool(manifest["excluded_pages"]),
                emit,
            )
            groups = []
            names: set[str] = set()
            for outcome in outcomes:
                group, facts, artifact = outcome.group, outcome.facts, outcome.artifact
                index, document_id = group.document_index, outcome.document_id
                artifact["file_name"] = document_filename(index, facts, names)
                manifest["documents"][document_id] = artifact
                groups.append(group)
                primary = group.pages[0].file_id
                files[primary].documents.append(
                    Document(
                        **(
                            facts.legacy() if isinstance(facts, DetailedFacts) else facts
                        ).model_dump(),
                        document_id=document_id,
                        segment_index=index,
                        pages=[p.page_number for p in group.pages if p.file_id == primary],
                        split_confidence=group.confidence,
                        attachment_file=AttachmentFile(
                            file_name=artifact["file_name"], file_url=""
                        ),
                    )
                )
                has_warnings |= bool(facts.warnings)
            result = BatchResult(batch_id=job.id, files=list(files.values())).model_dump(
                mode="json"
            )
            manifest["plan"] = {
                "documents": [group.model_dump(mode="json") for group in groups],
                "unassigned_pages": [],
                "warnings": plan_warnings,
            }
            # URLs привязываются к окончательному TTL при выдаче через API, а не придумываются VLM.
            await self.repository.finish(job.id, job.fence, result, manifest, None, has_warnings)
        except LeaseLost:
            raise
        except IntakeError as exc:
            await self.repository.finish(
                job.id, job.fence, None, manifest, {"code": exc.code, "message": exc.message}, False
            )
        except Exception as exc:
            report_failure(exc)
            await self.repository.finish(
                job.id,
                job.fence,
                None,
                manifest,
                {"code": "processing_failed", "message": "Внутренняя ошибка обработки"},
                False,
            )
