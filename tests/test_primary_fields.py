# tests/test_primary_fields.py
"""Собственные реквизиты уточняются независимо, только новым адресным визуальным чтением."""

import asyncio
from copy import deepcopy

import pytest

from tests.support import ScriptedVision, facts, fixed_group
from tests.test_extractions_v2 import extracted, selected
from tests.test_primary_date import emit, job


@pytest.mark.parametrize("field", ["document_number", "document_date"])
async def test_empty_window_cannot_remove_a_witnessed_reading(container, field):
    """Отсутствие другого чтения не удаляет буквальное свидетельство или отметку сомнения."""
    pages, group, raw = packet(absent=None)
    path = "requisites." + field
    raw["recognition"]["low_confidence_fields"] = [path]
    new = reading(field)
    new["readings"][0].update(
        readability="missing",
        role="related_document",
        value=None,
        literal=None,
        source_quote=None,
        warnings=["На листе только ссылка"],
    )
    container.vision.answers.extend([raw, new])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert str(getattr(result.requisites, field)) == raw["requisites"][field]
    assert result.field_evidence[path][0].status == "found"
    assert path in result.recognition.low_confidence_fields


async def test_conflicting_dates_leave_no_verified_raw_or_stale_witness(container):
    """Несовместимые даты основной части не разрешаются порядком двух ответов."""
    pages, group, raw = packet(absent=None)
    raw["requisites"]["document_date_raw"] = "03.02.2031"
    path = "requisites.document_date"
    raw["field_evidence"][path + "_raw"] = deepcopy(raw["field_evidence"][path])
    raw["recognition"]["low_confidence_fields"] = [path]
    new = reading("document_date")
    new["readings"][0].update(
        value="2031-02-04", literal="04.02.2031", source_quote="Акт от 04.02.2031"
    )
    container.vision.answers.extend([raw, new])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_date is result.requisites.document_date_raw is None
    assert all(
        r.status != "found" for k in (path, path + "_raw") for r in result.field_evidence.get(k, [])
    )
    assert path in result.recognition.low_confidence_fields
    assert any(path in w for w in result.warnings)


async def test_repeated_candidate_inside_uncertain_quote_is_not_promoted(container):
    """Читаемое написание с сомнением остаётся кандидатом и не попадает в имя PDF."""
    from app.domain.document_names import document_basename

    pages, group, raw = packet(absent=None)
    path = "requisites.document_number"
    raw["recognition"]["low_confidence_fields"] = ["document_number"]
    new = reading()
    new["readings"][0].update(
        readability="ambiguous", value=None, literal=None, warnings=["Две возможные серии"]
    )
    container.vision.answers.extend([raw, new])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number == "0007/А"
    assert path in result.recognition.low_confidence_fields
    assert result.field_evidence[path][0].status == "found"
    assert "0007" not in document_basename(result)


def packet(*, absent="document_number", ambiguous=True, count=1):
    """Даёт синтетическое свидетельство пропуска, не содержит приватных реквизитов пакета."""
    pages = [
        {"file_id": "source", "page_number": n, "preview": "synthetic.png", "ocr": "UNTRUSTED_OCR"}
        for n in range(1, count + 1)
    ]
    group = fixed_group([{"file_id": "source", "page_number": n} for n in range(1, count + 1)])
    raw = facts()
    raw["requisites"].update(document_number="0007/А", document_date="2031-02-03")
    raw["primary_readability"] = {
        "document_number": "legible",
        "document_date": "legible",
        "handwritten_fields": [],
    }
    if absent:
        raw["requisites"][absent] = None
        raw["primary_readability"][absent] = "ambiguous" if ambiguous else "missing"
        raw["recognition"]["low_confidence_fields"] = [f"requisites.{absent}"] if ambiguous else []
    raw = ScriptedVision.detailed(raw, {"pages": pages})
    if absent:
        raw["field_evidence"].pop(f"requisites.{absent}", None)
    return pages, group, raw


def reading(field="document_number", page=1):
    """Новая область изображения подтверждает точный literal, роль и физическую страницу."""
    literal = "0007/А" if field == "document_number" else "03.02.2031"
    return {
        "readings": [
            {
                "field": field,
                "value": "0007/А" if field == "document_number" else "2031-02-03",
                "readability": "legible",
                "role": "own_header",
                "literal": literal,
                "source_quote": "Акт № 0007/А от 03.02.2031",
                "source_page": {"file_id": "source", "page_number": page},
                "warnings": [],
            }
        ]
    }


@pytest.mark.parametrize("field", ["document_number", "document_date"])
async def test_only_missing_own_field_is_read_with_new_evidence(container, field):
    """Подтверждённый второй реквизит не перечитывается и сохраняется независимо от первого."""
    pages, group, raw = packet(absent=field)
    container.vision.answers.extend([raw, reading(field)])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number == "0007/А"
    assert result.requisites.document_date.isoformat() == "2031-02-03"
    assert len(container.vision.calls) == 2
    refinement = container.vision.calls[-1]
    assert refinement["context"]["fields"] == [field]
    assert refinement["context"]["primary_field_details"] is True
    assert "UNTRUSTED_OCR" not in str(refinement["context"])
    assert all("ocr" not in page for page in refinement["pages"])
    assert f"requisites.{field}" not in result.recognition.low_confidence_fields
    assert result.field_evidence[f"requisites.{field}"][-1].source == "image"


@pytest.mark.parametrize("role", ["own_requisite", "signature", "body_reference"])
async def test_own_date_role_is_independent_of_footer_position(container, role):
    """Явный реквизит текущей формы допустим, отдельная подпись/ссылка не заменяет свою дату."""
    pages, group, raw = packet(absent="document_date")
    witness = reading("document_date")
    witness["readings"][0].update(role=role, source_quote="Дата: 03.02.2031. Подпись")
    container.settings.model_attempts = 1
    container.vision.answers.extend([raw, witness])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number == "0007/А"
    if role == "own_requisite":
        assert result.requisites.document_date.isoformat() == "2031-02-03"
    else:
        assert result.requisites.document_date is None


async def test_invalid_party_identifier_has_addressed_retry_without_clearing_own_fields(container):
    """Прочерк вместо КПП исправляет VLM на null; сообщение указывает конкретную сторону/поле."""
    pages, group, _ = packet(absent=None)
    selection = selected()
    wrong = extracted(selection, number="0007/А", date="2031-02-03")
    wrong["requisites"]["sender"]["kpp"] = "—"
    correct = deepcopy(wrong)
    correct["requisites"]["sender"]["kpp"] = None
    container.vision.answers.extend([wrong, correct])
    result = await container.analysis._extract(
        job(container),
        group,
        pages,
        emit,
        selection.classification,
        selection,
    )
    assert result.requisites.sender.kpp is None
    assert result.requisites.document_number == "0007/А"
    assert result.requisites.document_date.isoformat() == "2031-02-03"
    assert wrong["requisites"]["sender"]["kpp"] == "—"
    assert "requisites.sender.kpp" in str(container.vision.calls[1]["context"]["validation_errors"])


async def test_confirmed_own_fields_do_not_trigger_refinement(container):
    """Два подтверждённых реквизита требуют только исходный extraction-запрос."""
    pages, group, raw = packet(absent=None)
    container.vision.answers.append(raw)
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number == "0007/А"
    assert result.requisites.document_date.isoformat() == "2031-02-03"
    assert len(container.vision.calls) == 1


async def test_party_roles_are_sent_in_model_context_not_only_schema(container):
    """Семантика продавца/покупателя доступна самой модели, а не только JSON-грамматике."""
    pages, group, _ = packet(absent=None)
    selection = selected()
    container.vision.answers.append(extracted(selection))
    await container.analysis._extract(
        job(container),
        group,
        pages,
        emit,
        selection.classification,
        selection,
    )
    rules = container.vision.calls[0]["context"]["field_rules"]
    assert "Продавец" in rules["requisites.sender"]
    assert "Покупатель" in rules["requisites.recipient"]


async def test_new_ambiguity_clears_only_previously_uncertain_candidate(container):
    """Новое сомнение не оставляет старый неподтверждённый номер как положительный факт."""
    pages, group, raw = packet(absent=None)
    raw["recognition"]["low_confidence_fields"] = ["requisites.document_number"]
    uncertain = reading()
    uncertain["readings"][0].update(
        value=None,
        readability="ambiguous",
        literal=None,
        source_quote=None,
        warnings=["Номер неоднозначен на увеличенном изображении"],
    )
    container.vision.answers.extend([raw, uncertain])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number is None
    assert result.requisites.document_date.isoformat() == "2031-02-03"
    assert all(e.status != "found" for e in result.field_evidence["requisites.document_number"])


async def test_primary_header_may_be_on_second_physical_page(container):
    """Уточнение рассматривает все страницы неизменной группы, а не только её первый лист."""
    pages, group, raw = packet(count=2)
    container.vision.answers.extend([raw, reading(page=2)])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number == "0007/А"
    assert [p["page_number"] for p in container.vision.calls[-1]["pages"]] == [1, 2]
    assert result.field_evidence["requisites.document_number"][-1].page_number == 2


async def test_later_header_is_read_in_sequential_bounded_windows(container):
    """Новый источник на третьей странице уточняет поле после незавершённого первого окна."""
    pages, group, raw = packet(count=3)
    missing = deepcopy(reading())
    missing["readings"][0].update(
        value=None,
        readability="missing",
        role="not_stated",
        literal=None,
        source_quote=None,
        source_page=None,
        warnings=["В этой части номер не найден"],
    )
    container.vision.answers.extend([raw, missing, reading(page=3)])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number == "0007/А"
    assert [[p["page_number"] for p in c["pages"]] for c in container.vision.calls[1:]] == [
        [1, 2],
        [3],
    ]


@pytest.mark.parametrize("problem", ["related", "foreign_page", "wrong_literal", "wrong_case"])
async def test_invalid_new_witness_preserves_other_confirmed_fields(container, problem):
    """Чужая роль/страница и искажение номера не превращаются в собственный факт или отказ блока."""
    pages, group, raw = packet()
    invalid = deepcopy(reading())
    entry = invalid["readings"][0]
    if problem == "related":
        entry["role"] = "related_document"
    elif problem == "foreign_page":
        entry["source_page"]["page_number"] = 9
    elif problem == "wrong_literal":
        entry["literal"] = "7/А"
    else:
        entry["value"] = "0007/а"
    container.settings.model_attempts = 1
    container.vision.answers.extend([raw, invalid])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number is None
    assert result.requisites.document_date.isoformat() == "2031-02-03"
    assert len(container.vision.calls) == 2
    assert result.warnings


async def test_both_absent_fields_remain_null_after_one_bounded_reading(container):
    """Отсутствующие по изображению реквизиты не восстанавливаются из номера связанного договора."""
    pages, group, raw = packet(ambiguous=False)
    raw["requisites"]["document_date"] = None
    raw["field_evidence"].pop("requisites.document_date", None)
    raw["primary_readability"]["document_date"] = "missing"
    raw["requisites"]["related_entities"]["contracts"] = [
        {"number": "PARENT-001", "date": "2030-01-01", "type": "Договор"}
    ]
    missing = {
        "readings": [
            {
                "field": field,
                "value": None,
                "readability": "missing",
                "role": "not_stated",
                "literal": None,
                "source_quote": None,
                "source_page": None,
                "warnings": ["Собственный реквизит не указан"],
            }
            for field in ("document_number", "document_date")
        ]
    }
    container.vision.answers.extend([raw, missing])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number is None
    assert result.requisites.document_date is None
    assert result.requisites.related_entities.contracts[0].number == "PARENT-001"
    assert len(container.vision.calls) == 2


async def test_plain_retry_of_same_new_view_cannot_clear_ambiguity(container):
    """Неоднозначный ответ уточнения не превращается в факт на обычном повторе того же вида."""
    pages, group, raw = packet()
    invalid = deepcopy(reading())
    invalid["readings"][0]["readability"] = "ambiguous"
    invalid["readings"][0]["warnings"] = ["Два чтения"]
    container.vision.answers.extend([raw, invalid, reading()])
    result = await container.analysis._extract(job(container), group, pages, emit)
    assert result.requisites.document_number is None
    assert result.requisites.document_date.isoformat() == "2031-02-03"
    assert len(container.vision.calls) == 3


async def test_cancellation_during_primary_refinement_propagates(container, monkeypatch):
    """Отмена дочернего чтения не подавляется механизмом сохранения уже подтверждённых фактов."""
    pages, group, raw = packet()
    container.vision.answers.append(raw)
    original = container.vision.request

    async def cancelled(prompt, context, images, schema, emit):
        """Прерывает именно новый компактный запрос, оставляя исходное извлечение штатным."""
        if context.get("task") == "read_primary_fields":
            raise asyncio.CancelledError
        return await original(prompt, context, images, schema, emit)

    monkeypatch.setattr(container.vision, "request", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await container.analysis._extract(job(container), group, pages, emit)


async def test_enforcement_series_excludes_service_marker_without_backend_editing(container):
    """Серию и нули сохраняет исправленный ответ VLM; backend не редактирует номер сам."""
    pages, group, _ = packet(absent=None)
    selection = selected("Исполнительный лист", "D02", "Процессуальные документы")
    wrong = extracted(selection, number="ФС № 000007", date="2031-02-03")
    corrected = extracted(selection, number="ФС 000007", date="2031-02-03")
    container.vision.answers.extend([wrong, corrected])
    result = await container.analysis._extract(
        job(container), group, pages, emit, selection.classification, selection
    )
    assert result.requisites.document_number == "ФС 000007"
    assert result.requisites.document_date.isoformat() == "2031-02-03"
    assert wrong["requisites"]["document_number"] == "ФС № 000007"
    assert len(container.vision.calls) == 2
    assert container.vision.calls[-1]["context"]["validation_errors"]
