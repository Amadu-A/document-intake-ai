# tests/test_inference_schema.py
"""Схема генерации ограничивает VLM контекстом, не меняя JSON 1.0 или серверные проверки."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.application.inference_schema import extraction_schema
from app.domain.errors import IntakeError
from app.domain.jobs import Job, utcnow
from app.domain.schema import BatchResult, Classification, DocumentRoot, Extracted
from app.domain.segmentation import windows
from app.domain.taxonomy import LETTER_PATHS
from tests.support import facts, fixed_group


def test_alternative_letter_paths_are_closed_and_nonletters_have_no_letter_alternatives():
    """Реестр договоров не может попасть в поле альтернативных шаблонов писем."""
    schema = extraction_schema(None)
    allowed = schema["$defs"]["Alternative"]["properties"]["template_path"]["enum"]
    assert {tuple(path) for path in allowed} == {(), *LETTER_PATHS}
    nonletter = schema["$defs"]["Classification"]["anyOf"][1]
    assert nonletter["properties"]["alternatives"]["maxItems"] == 0


def test_primary_evidence_schema_requires_visual_source_and_both_field_statuses():
    """Физическое чтение собственного номера/даты ограничено в самой схеме VLM."""
    schema = extraction_schema(None, detailed=True)
    assert schema["$defs"]["PrimaryEvidence"]["properties"]["source"] == {"const": "image"}
    evidence = schema["properties"]["field_evidence"]
    assert set(evidence["required"]) == {"requisites.document_number", "requisites.document_date"}


@pytest.mark.parametrize(
    "kind", ["Акт", "Акт оказанных услуг", "УПД", "Счёт-фактура", "Счёт на оплату"]
)
def test_d03_exact_type_is_shared_with_already_selected_classification(kind):
    """Воспроизводит отказ реального блока: профиль не создаёт второй вариант выбранного вида."""
    selected = Classification(
        document_root=DocumentRoot.EXECUTION,
        direction=None,
        is_letter=False,
        template_path=[],
        document_kind=kind,
    )
    schema = extraction_schema(None, selected, detailed=True, profile="D03")
    details = schema["$defs"][schema["properties"]["details"]["$ref"].rsplit("/", 1)[-1]]
    assert details["properties"]["primary_document_type"] == {"const": kind}
    assert schema["$defs"]["Classification"]["properties"]["document_kind"] == {"const": kind}


def test_public_json_10_schema_keeps_versioned_contract():
    """Внутренние свидетельства не добавляют поля и не меняют типы утверждённого экспорта."""
    assert BatchResult.model_json_schema() == json.loads(
        Path("docs/result-v1.schema.json").read_text("utf-8")
    )


def test_no_organization_schema_restricts_context_and_keeps_public_schema():
    """Без организации VLM не может вывести направление, 1С-организацию или способ получения."""
    original = Extracted.model_json_schema()
    schema = extraction_schema(None)
    letter, other = schema["$defs"]["Classification"]["anyOf"]
    for branch in (letter, other):
        assert branch["properties"]["direction"] == {"type": "null"}
        assert branch["properties"]["template_path"]["maxItems"] == 0
    one_c = schema["$defs"]["OneC"]["properties"]
    for field in ("organization", "form", "received_via", "template_leaf", "view_of_document"):
        assert one_c[field] == {"type": "null"}
    assert schema["$defs"]["Requisites"]["properties"]["delivery_channel"]["enum"] == [
        None,
        "unknown",
    ]
    assert schema["properties"]["warnings"]["minItems"] == 1
    assert Extracted.model_json_schema() == original


def test_letter_schema_uses_only_catalog_and_nonletter_keeps_preliminary_kind():
    """Каталожные enums относятся к письмам; предварительный вид неписьма остаётся свободным."""
    schema = extraction_schema("Тестовая организация")
    letter, other = schema["$defs"]["Classification"]["anyOf"]
    properties = letter["properties"]
    assert properties["is_letter"]["const"] is True
    assert properties["document_root"]["const"] == DocumentRoot.LETTER.value
    assert "enum" not in properties["document_kind"]
    assert "enum" not in properties["document_subkind"]
    assert "anyOf" in properties["direction"]
    assert "maxItems" not in properties["template_path"]
    assert other["properties"]["is_letter"]["const"] is False
    assert DocumentRoot.LETTER.value not in other["properties"]["document_root"]["enum"]
    assert "enum" not in other["properties"]["document_kind"]
    assert "anyOf" in other["properties"]["direction"]
    assert all(
        value == {"type": "null"} for value in schema["$defs"]["OneC"]["properties"].values()
    )


def test_inference_schema_requires_all_fields_without_changing_nullable_types():
    """Реквизиты требуют явного ответа null/[]; пропуск не скрывается значением по умолчанию."""
    schema = extraction_schema(None)
    pending, objects = [schema], 0
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if "properties" in value:
                assert set(value["required"]) == set(value["properties"])
                objects += 1
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    assert objects >= 10
    requisites = schema["$defs"]["Requisites"]["properties"]
    assert {"type": "null"} in requisites["document_number"]["anyOf"]
    assert requisites["items"]["type"] == "array"
    assert "contracts" in schema["$defs"]["RelatedEntities"]["required"]
    assert "items" in schema["$defs"]["Requisites"]["required"]
    empty, span = schema["$defs"]["Attachment"]["properties"]["page_range"]["anyOf"]
    assert empty["maxItems"] == 0
    assert span["minItems"] == span["maxItems"] == 2
    assert span["items"]["minimum"] == 1


@pytest.mark.parametrize("page_count", [1, 17], ids=["single-window", "windows-and-final"])
async def test_all_extraction_requests_use_context_schema(container, page_count):
    """Одинаковые ограничения передаются первичному, оконным и согласующему VLM-запросам."""
    pages = [{"file_id": "source-a", "page_number": n} for n in range(1, page_count + 1)]
    group = fixed_group(pages)
    chunk_count = len(windows(pages, 8, 2))
    request_count = 1 if chunk_count == 1 else chunk_count + 1
    container.vision.answers.extend(facts() for _ in range(request_count))
    job = Job(
        id=str(uuid4()),
        owner="synthetic",
        status="running",
        created_at=utcnow(),
        expires_at=None,
        sources=[],
        prompts=container.prompts.base,
    )

    async def emit(kind, data):
        """Не публикует synthetic ответы за пределами теста."""

    result = await container.analysis._extract(job, group, pages, emit)
    assert result.classification.direction is None
    assert len(container.vision.calls) == request_count
    assert all(
        call["schema"] == extraction_schema(None, detailed=True) for call in container.vision.calls
    )


async def test_schema_override_does_not_bypass_python_validation(container):
    """Если upstream игнорирует суженную схему, ложное направление отклоняется без исправления."""
    pages = [{"file_id": "source-a", "page_number": 1}]
    group = fixed_group(pages)
    invalid = facts()
    path = next(path for path in sorted(LETTER_PATHS) if path[1] == "Входящее письмо")
    invalid["classification"].update(
        direction="incoming",
        template_path=list(path),
        document_kind=path[2],
        document_subkind=path[3] if len(path) == 4 else None,
    )
    container.settings.model_attempts = 1
    container.vision.answers.append(invalid)
    job = Job(
        id=str(uuid4()),
        owner="synthetic",
        status="running",
        created_at=utcnow(),
        expires_at=None,
        sources=[],
        prompts=container.prompts.base,
    )
    events = []

    async def emit(kind, data):
        """Сохраняет только synthetic retry для проверки отказа вместо исправления фактов."""
        events.append((kind, data))

    with pytest.raises(IntakeError, match="ограниченных повторов"):
        await container.analysis._extract(job, group, pages, emit)
    assert invalid["classification"]["direction"] == "incoming"
    assert any(kind == "model_retry" for kind, _ in events)
