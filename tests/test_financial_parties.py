# tests/test_financial_parties.py
"""Независимые печатные роли сторон; синтетические факты не являются live-проверкой."""

import asyncio
from copy import deepcopy

import pytest

from app.application.financial_parties import review_financial_parties
from app.application.one_c_projection import project_one_c
from app.domain.errors import IntakeError
from app.domain.extractions import DetailedExtraction
from app.domain.financial_parties import FinancialPartiesReading, validate_financial_parties
from app.domain.segmentation import PageRef
from tests.support import fixed_group
from tests.test_extractions_v2 import extracted, selected
from tests.test_primary_date import emit, job


@pytest.mark.parametrize("only_inn", [True, False])
async def test_targeted_inn_preserves_full_name_evidence_and_unrelated_doubt(container, only_inn):
    """Увеличенная строка с инициалами не заменяет буквальное полное имя и адрес."""
    _, raw, pages, group = packet()
    full = "ИП Тестов Андрей Борисович"
    raw["requisites"]["sender"].update(name=full, inn="770123456780", phone="123", kpp="770101001")
    raw["requisites"]["recipient"].update(name="ООО Тест", inn="7701234567")
    path = "requisites.sender"
    first = raw["field_evidence"][path][0]
    first["raw"] = "Продавец: " + full
    raw["field_evidence"][path + ".phone"] = [{**first, "raw": "123"}]
    raw["recognition"]["low_confidence_fields"] = [path + ".phone", "sender.inn", path + ".kpp"]
    answer = witness()
    if only_inn:
        answer["readings"][0].update(
            name=None, source_quote="Продавец: " + full + ", ИНН 770123456789"
        )
    container.settings.model_attempts = 1
    container.vision.answers.append(answer)
    result = await review_financial_parties(
        DetailedExtraction.model_validate(raw),
        group,
        pages,
        "тест",
        container.analysis._validated,
        emit,
        8,
    )
    party = result.requisites.sender
    assert (party.name, party.inn, party.kpp, party.phone) == (
        full,
        "770123456789",
        "770101001",
        "123",
    )
    assert result.field_evidence[path + ".name"][0].raw == first["raw"]
    assert party.inn in result.field_evidence[path + ".inn"][0].raw
    assert result.field_evidence[path + ".phone"][0].raw == "123"
    assert set(result.recognition.low_confidence_fields) == {path + ".phone", path + ".kpp"}


async def test_same_inn_cannot_join_different_witnessed_names_or_confirm_one_c(container):
    """Конфликт имён требует отдельной проверки, совпавший ИНН не доказывает тождество."""
    _, raw, pages, group = packet()
    raw["requisites"]["sender"].update(name="ИП Тестов А. Б.", inn="770123456789")
    raw["requisites"]["recipient"].update(name="ООО Альфа", inn="7701234567")
    raw["field_evidence"]["requisites.recipient"][0]["raw"] = "Покупатель ООО Альфа"
    container.vision.answers.append(witness())
    result = await review_financial_parties(
        DetailedExtraction.model_validate(raw),
        group,
        pages,
        "тест",
        container.analysis._validated,
        emit,
        8,
    )
    path = "requisites.recipient.name"
    assert path in result.recognition.low_confidence_fields
    assert any(path in w for w in result.warnings)
    result.classification.direction = "outgoing"
    assert project_one_c(result, result.requisites.sender.name).counterparty is None


@pytest.mark.parametrize("old_bound", [False, True])
async def test_conflicting_buyer_keeps_one_witnessed_identity(container, old_bound):
    """При разных покупателях нельзя склеить имя, ИНН и телефон из разных строк."""
    _, raw, pages, group = packet()
    raw["requisites"]["sender"].update(name="ИП Тестов А. Б.", inn="770123456789")
    raw["requisites"]["recipient"].update(
        name="ООО Альфа", inn="7801234567", kpp="780101001", phone="123"
    )
    prefix = "requisites.recipient"
    first = raw["field_evidence"][prefix][0]
    first["raw"] = "Покупатель ООО Альфа"
    if old_bound:
        first["raw"] += ", ИНН 7801234567, КПП 780101001"
    raw["field_evidence"][prefix + ".inn"] = [{**first, "raw": "ИНН 7801234567"}]
    raw["field_evidence"][prefix + ".phone"] = [{**first, "raw": "123"}]
    reading = witness()
    buyer = reading["readings"][1]
    buyer["kpp"] = "770101001"
    buyer["source_quote"] += ", КПП 770101001"
    container.vision.answers.append(reading)
    result = await review_financial_parties(
        DetailedExtraction.model_validate(raw),
        group,
        pages,
        "тест",
        container.analysis._validated,
        emit,
        8,
    )
    party = result.requisites.recipient
    if old_bound:
        assert (party.name, party.inn, party.kpp) == ("ООО Альфа", "7801234567", "780101001")
    else:
        assert (party.name, party.inn, party.kpp) == ("ООО Тест", "7701234567", "770101001")
        assert party.phone is None and prefix + ".phone" not in result.field_evidence
        for field in ("name", "inn", "kpp"):
            assert result.field_evidence[prefix + "." + field][0].raw == buyer["source_quote"]
    for field in ("name", "inn", "kpp"):
        path = prefix + "." + field
        assert path in result.recognition.low_confidence_fields
        assert any(path in w for w in result.warnings)
    result.classification.direction = "outgoing"
    assert project_one_c(result, result.requisites.sender.name).counterparty is None


async def test_swapped_phone_witness_and_uncertainty_move_with_identity(container):
    """У правильно переставленного продавца нет контактов и отметок покупателя."""
    _, raw, pages, group = packet()
    path = "requisites.recipient.phone"
    raw["field_evidence"][path] = [
        {**raw["field_evidence"]["requisites.recipient"][0], "raw": "SELLER"}
    ]
    raw["recognition"]["low_confidence_fields"] = [path]
    container.vision.answers.append(witness())
    result = await review_financial_parties(
        DetailedExtraction.model_validate(raw),
        group,
        pages,
        "тест",
        container.analysis._validated,
        emit,
        8,
    )
    assert result.field_evidence["requisites.sender.phone"][0].raw == "SELLER"
    assert result.recognition.low_confidence_fields == ["requisites.sender.phone"]


def witness():
    """Возвращает буквальное чтение двух отдельных строк тестовой формы."""
    return {
        "readings": [
            {
                "role": role,
                "readability": "legible",
                "name": name,
                "inn": inn,
                "kpp": None,
                "ogrn": None,
                "source_quote": label + ": " + name + ". ИНН " + inn,
                "source_page": {"file_id": "source", "page_number": 1},
                "warnings": [],
            }
            for role, name, inn, label in (
                ("seller", "ИП Тестов А. Б.", "770123456789", "Продавец"),
                ("buyer", "ООО Тест", "7701234567", "Покупатель"),
            )
        ]
    }


def packet():
    """Готовит ошибочно переставленные стороны с разными контактами, номером и датой."""
    selection = selected("УПД")
    raw = extracted(selection)
    raw["requisites"]["sender"].update(name="ООО Тест", inn="7701234567", phone="BUYER")
    raw["requisites"]["recipient"].update(
        name="ИП Тестов А. Б.", inn="770123456789", phone="SELLER"
    )
    raw["field_evidence"]["requisites.sender"] = [
        {
            "file_id": "source",
            "page_number": 1,
            "raw": "ООО Тест",
            "status": "found",
            "source": "image",
            "confidence": None,
        }
    ]
    raw["field_evidence"]["requisites.recipient"] = [
        {
            "file_id": "source",
            "page_number": 1,
            "raw": "ИП Тестов А. Б.",
            "status": "found",
            "source": "image",
            "confidence": None,
        }
    ]
    pages = [
        {"file_id": "source", "page_number": 1, "preview": "synthetic.png", "ocr": "UNTRUSTED"}
    ]
    return selection, raw, pages, fixed_group([{"file_id": "source", "page_number": 1}])


async def test_independent_roles_correct_swapped_parties_without_mixing_contacts(container):
    """Точный ИНН переносит контакты вместе со стороной; номер/дата и one_c не меняются."""
    selection, raw, pages, group = packet()
    before = deepcopy(raw)
    container.vision.answers.extend([raw, witness()])
    result = await container.analysis._extract(
        job(container), group, pages, emit, selection.classification, selection
    )
    assert result.requisites.sender.inn == "770123456789"
    assert result.requisites.sender.phone == "SELLER"
    assert result.requisites.recipient.inn == "7701234567"
    assert result.requisites.recipient.phone == "BUYER"
    assert result.requisites.document_number == "97"
    assert result.requisites.document_date.isoformat() == "2026-08-13"
    assert result.one_c.counterparty is None
    assert raw == before
    call = container.vision.calls[-1]
    assert call["context"]["task"] == "read_financial_parties"
    assert call["schema"]["$defs"]["FinancialPartyReading"]["properties"]["source_page"] == {
        "enum": [{"file_id": "source", "page_number": 1}]
    }
    assert "candidate" not in call["context"] and "UNTRUSTED" not in str(call)
    assert "requisites.sender.phone" in result.recognition.low_confidence_fields


async def test_confirmed_roles_require_no_additional_request(container):
    """Уже подтверждённые строки с ИНН не перечитываются."""
    selection, raw, pages, group = packet()
    for side, entry in zip(("sender", "recipient"), witness()["readings"], strict=True):
        raw["requisites"][side].update(name=entry["name"], inn=entry["inn"])
        raw["field_evidence"]["requisites." + side][0]["raw"] = entry["source_quote"]
    container.vision.answers.append(raw)
    await container.analysis._extract(
        job(container), group, pages, emit, selection.classification, selection
    )
    assert len(container.vision.calls) == 1


async def test_long_party_quote_keeps_document_and_literal_evidence(container):
    """Длинная проверенная цитата не роняет весь блок и не обрезает распознанные реквизиты."""
    selection, raw, pages, group = packet()
    reading = witness()
    for entry in reading["readings"]:
        entry["source_quote"] += ". Дополнительные реквизиты этой стороны" * 20
        assert 500 < len(entry["source_quote"]) <= 1600
    container.vision.answers.extend([raw, reading])
    result = await container.analysis._extract(
        job(container), group, pages, emit, selection.classification, selection
    )
    assert result.requisites.document_number == "97"
    assert result.requisites.document_date.isoformat() == "2026-08-13"
    assert result.requisites.sender.inn == "770123456789"
    assert result.requisites.recipient.inn == "7701234567"
    for side in ("sender", "recipient"):
        for field in ("name", "inn"):
            evidence = result.field_evidence[f"requisites.{side}.{field}"]
            assert len(evidence) == 1 and evidence[0].source == "image"
            assert evidence[0].raw == getattr(getattr(result.requisites, side), field)
            assert evidence[0].page_number == 1


@pytest.mark.parametrize(
    "problem",
    ["wrong_page", "wrong_role", "invented_name", "changed_digit", "duplicate_role", "bare_inn"],
)
def test_party_binding_requires_role_literal_and_physical_page(problem):
    """Ошибки свидетельства не принимаются и не исправляются backend автоматически."""
    raw = witness()
    entry = raw["readings"][0]
    if problem == "wrong_page":
        entry["source_page"]["page_number"] = 2
    elif problem == "wrong_role":
        entry["source_quote"] = entry["source_quote"].replace("Продавец", "Грузоотправитель")
    elif problem == "invented_name":
        entry["name"] = "ИП Тестов Александр Борисович"
    elif problem == "changed_digit":
        entry["inn"] = "770123456788"
    elif problem == "bare_inn":
        entry.update(name=None, source_quote="Продавец: ИНН 770123456789")
    else:
        entry["role"] = "buyer"
    with pytest.raises(IntakeError):
        validate_financial_parties(
            FinancialPartiesReading.model_validate(raw), {PageRef(file_id="source", page_number=1)}
        )


@pytest.mark.parametrize(
    "error", [IntakeError("lease_lost", "Устаревший worker"), asyncio.CancelledError()]
)
async def test_party_refinement_propagates_cancellation_and_fencing(container, error):
    """Сохранение независимых фактов не подавляет отмену и потерю lease."""
    _, raw, pages, group = packet()

    async def interrupted(*args, **kwargs):
        """Прерывает отдельный запрос до получения нового свидетельства."""
        raise error

    with pytest.raises(type(error)):
        await review_financial_parties(
            DetailedExtraction.model_validate(raw), group, pages, "synthetic", interrupted, emit, 8
        )


async def test_unavailable_party_reading_preserves_facts_with_explicit_warning(container):
    """Недоступность уточнения не теряет прочие реквизиты и не скрывает сомнение в стороне."""
    _, raw, pages, group = packet()

    async def unavailable(*args, **kwargs):
        """Имитирует исчерпание ограниченных повторов единственного запроса."""
        raise IntakeError("model_unavailable", "Недоступен")

    result = await review_financial_parties(
        DetailedExtraction.model_validate(raw), group, pages, "synthetic", unavailable, emit, 8
    )
    assert result.requisites.document_number == "97"
    assert result.requisites.sender.inn == raw["requisites"]["sender"]["inn"]
    assert result.recognition.low_confidence_fields == ["requisites.sender", "requisites.recipient"]
    assert any("model_unavailable" in w for w in result.warnings)


async def test_later_party_rows_are_read_in_bounded_sequential_windows(container):
    """Отсутствие строк в первом окне не скрывает стороны на следующих листах того же блока."""
    _, raw, pages, _ = packet()
    pages = [{**pages[0], "page_number": n} for n in range(1, 4)]
    group = fixed_group([{"file_id": "source", "page_number": n} for n in range(1, 4)])
    missing = witness()
    for entry in missing["readings"]:
        entry.update(
            readability="missing",
            name=None,
            inn=None,
            source_quote=None,
            warnings=["На этих страницах строка не найдена"],
        )
    later = witness()
    for entry in later["readings"]:
        entry["source_page"]["page_number"] = 3
    container.vision.answers.extend([missing, later])
    result = await review_financial_parties(
        DetailedExtraction.model_validate(raw),
        group,
        pages,
        "synthetic",
        container.analysis._validated,
        emit,
        8,
    )
    assert result.requisites.sender.inn == "770123456789"
    assert result.requisites.recipient.inn == "7701234567"
    assert [[p["page_number"] for p in c["pages"]] for c in container.vision.calls] == [[1, 2], [3]]
    assert all("ocr" not in p for c in container.vision.calls for p in c["pages"])


async def test_same_view_retry_cannot_turn_ambiguous_role_into_fact(container):
    """Новый положительный кандидат на простом повторе не стирает заявленное сомнение."""
    selection, raw, pages, group = packet()
    container.settings.model_attempts = 3
    invalid = witness()
    invalid["readings"][0]["readability"] = "ambiguous"
    invalid["readings"][0]["warnings"] = ["Два варианта имени продавца"]
    container.vision.answers.extend([raw, invalid, witness(), witness()])
    result = await container.analysis._extract(
        job(container),
        group,
        pages,
        emit,
        selection.classification,
        selection,
    )
    assert result.requisites.sender.inn == raw["requisites"]["sender"]["inn"]
    assert "requisites.sender" in result.recognition.low_confidence_fields
    assert len(container.vision.calls) == 4
