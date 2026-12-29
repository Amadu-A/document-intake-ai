# tests/test_vlm_diagnostics.py
"""Синтетические проверки причин отказов VLM и связи попыток без утечки данных."""

import asyncio
import json

import httpx
import pytest

from app.application.extraction_validation import validate_details
from app.application.vlm_diagnostics import VlmAttempt, diagnostic_document
from app.domain.errors import IntakeError
from app.domain.extractions import DetailedExtraction
from app.infrastructure.vision import SharedVision
from tests.test_extractions_v2 import extracted, selected
from tests.test_vision_stream import SyntheticResult, sse


def records(caplog, name):
    """Отбирает только структурную диагностику; тело потока в логи не попадает."""
    payloads = [json.loads(r.message) for r in caplog.records if r.name == "intake"]
    return [row for row in payloads if row.get("event") == name]


async def ignore(kind, data):
    """Не сохраняет тестовые данные за пределами одного вызова."""


async def test_auxiliary_windows_are_local_to_each_document():
    """Адресная перепроверка имеет адрес блока даже при отсутствии part в запросе."""
    context = {"task": "read_financial_parties"}

    async def labels(index):
        """Перемежает первые запросы и повтор в двух независимых задачах."""
        with diagnostic_document(index):
            for attempt, window in [(1, 1), (2, 1), (1, 2)]:
                await asyncio.sleep(0)
                tags = VlmAttempt("test", context, attempt).labels
                assert (tags["segment_index"], tags["part_index"]) == (index, window)

    await asyncio.gather(labels(3), labels(5))
    assert VlmAttempt("test", context, 1).labels["segment_index"] is None


@pytest.mark.parametrize(
    ("case", "code", "reason"),
    [
        ("length", "model_output_limit", "finish_length"),
        ("content_filter", "model_output_limit", "finish_content_filter"),
        ("PRIVATE_FINISH", "model_output_limit", "finish_other"),
        ("line", "model_output_limit", "line_limit"),
        ("total", "model_output_limit", "response_limit"),
        ("spaces", "model_output_limit", "whitespace_limit"),
        ("no_stop", "model_invalid_json", "sse_no_stop"),
        ("broken_event", "model_invalid_json", "invalid_sse"),
        ("wrong_shape", "model_invalid_json", "invalid_sse"),
        ("broken_json", "model_invalid_json", "invalid_json"),
        ("network", "vlm_unavailable", "network"),
        ("timeout", "vlm_unavailable", "timeout"),
        ("http", "vlm_unavailable", "http_status"),
    ],
)
async def test_stream_diagnostics_distinguish_reasons(settings, caplog, case, code, reason):
    """Сохраняет прежний внешний код, не раскрывает произвольные строки upstream."""
    caplog.set_level("INFO", logger="intake")

    async def transport(request):
        """Имитирует ровно одну неисправность потока."""
        if case == "network":
            raise httpx.ReadError("PRIVATE_NETWORK")
        if case == "timeout":
            raise httpx.ReadTimeout("PRIVATE_TIMEOUT")
        if case == "http":
            return httpx.Response(503, text="PRIVATE_BODY")
        if case == "line":
            data = b"data: " + b"a" * 2_000_000 + b"\n\n"
        elif case == "total":
            data = sse("a" * 1_000_001) * 2
        elif case == "spaces":
            data = sse(" " * 512) + sse(" ")
        elif case == "no_stop":
            data = sse("{}") + b"data: [DONE]\n\n"
        elif case == "broken_event":
            data = b"data: PRIVATE_BROKEN\n\n"
        elif case == "wrong_shape":
            data = b"data: []\n\n"
        elif case == "broken_json":
            data = sse("PRIVATE_JSON", "stop")
        else:
            data = sse("{}", case)
        return httpx.Response(200, content=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(IntakeError) as err:
            await SharedVision(settings, client).request(
                "PRIVATE_PROMPT", {"task": "PRIVATE_TASK"}, [], {}, ignore
            )
    assert err.value.code == code
    [timing] = records(caplog, "vlm_request_timing")
    assert timing["reason"] == reason
    assert timing["status"] == code
    assert timing["prompt_tokens"] is None and timing["completion_tokens"] is None
    assert timing["http_ms"] >= 0
    assert "PRIVATE_" not in caplog.text


@pytest.mark.parametrize("recovery", [True, False])
async def test_actual_http_retries_and_final_rejection(container, caplog, recovery):
    """Отклонение и отказ различаются, последняя ошибка по-прежнему даёт model_retry."""
    caplog.set_level("INFO", logger="intake")
    requests, retries = [], []
    context = {
        "part": {"part_index": 2, "block_id": "PRIVATE_BATCH:17"},
        "task": "extract_document",
        "pages": [{"ocr": "PRIVATE_OCR"}],
    }

    async def emit(kind, data):
        """Проверяет неизменность существующего публичного события."""
        if kind == "model_retry":
            retries.append(data)

    async def transport(request):
        """После ограничения длины возвращает успешно проверенный JSON либо ещё один отказ."""
        requests.append(json.loads(request.content))
        usage = b'data: {"choices":[],"usage":{"prompt_tokens":35,"completion_tokens":0}}\n\n'
        if len(requests) == 1:
            return httpx.Response(200, content=usage + sse("{}", "length"))
        return httpx.Response(
            200, content=sse('{"value":"PRIVATE_RESULT"}' if recovery else "{}", "stop")
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        container.analysis.vision = SharedVision(container.settings, client)
        call = container.analysis._validated(
            "PRIVATE_PROMPT", context, [], SyntheticResult, lambda x: None, emit
        )
        if recovery:
            assert (await call).value == "PRIVATE_RESULT"
        else:
            with pytest.raises(IntakeError) as err:
                await call
            assert err.value.code == "schema_validation_failed"

    started = records(caplog, "vlm_attempt_started")
    results = records(caplog, "vlm_attempt_result")
    assert len(started) == len(requests) == len(results) == 2
    assert [r["attempt"] for r in started] == [1, 2]
    assert [r["retry_of"] for r in results] == [None, 1]
    assert [r["outcome"] for r in results] == ["rejected", "accepted" if recovery else "failed"]
    assert [r["rejected"] for r in results] == [True, not recovery]
    assert [r["exhausted"] for r in results] == [False, not recovery]
    assert results[0]["reason"] == "finish_length"
    assert results[0]["prompt_tokens"] == 35 and results[0]["completion_tokens"] == 0
    assert results[1]["prompt_tokens"] is None and results[1]["completion_tokens"] is None
    assert all(r["http_ms"] >= 0 and r["wait_ms"] >= 0 for r in results)
    assert len({r["operation_id"] for r in started + results}) == 1
    assert all(r["part_index"] == 2 and r["segment_index"] == 17 for r in results)
    assert len(retries) == (1 if recovery else 2)
    assert all(set(r) == {"code", "schema", "task", "attempt"} for r in retries)
    assert all(results[0]["operation_id"] not in json.dumps(p) for p in requests)
    if not recovery:
        assert results[1]["rule"] == "missing" and results[1]["field_path"] == "value"
    assert "PRIVATE_" not in caplog.text


@pytest.mark.parametrize(
    ("path", "rule"),
    [
        ("requisites.document_number", "found_without_value"),
        ("details.vat_amount", "found_without_value"),
        ("requisites.document_number", "found_without_quote"),
    ],
)
async def test_evidence_conflict_is_logged_with_its_field_and_unchanged_feedback(
    container, caplog, path, rule
):
    """Именно валидатор различает пустое значение и отсутствие цитаты без её публикации."""
    caplog.set_level("INFO", logger="intake")
    selection = selected()
    raw = extracted(selection)
    if rule == "found_without_value":
        raw["requisites"]["document_number"] = None
    raw["field_evidence"].pop("requisites.document_number")
    raw["field_evidence"][path] = [
        {
            "file_id": "source",
            "page_number": 1,
            "source": "image",
            "status": "found",
            "raw": "PRIVATE_QUOTE" if rule == "found_without_value" else None,
        }
    ]
    container.settings.model_attempts = 1

    async def transport(request):
        """Только HTTP заменяется локальным SSE."""
        return httpx.Response(200, content=sse(json.dumps(raw), "stop"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        container.analysis.vision = SharedVision(container.settings, client)
        with pytest.raises(IntakeError) as err:
            await container.analysis._validated(
                "PRIVATE_PROMPT",
                {"task": "extract_document", "group": {"document_index": 3}},
                [],
                DetailedExtraction,
                lambda value: validate_details(
                    value, selection, [{"file_id": "source", "page_number": 1}]
                ),
                ignore,
            )
    assert err.value.code == "schema_validation_failed"
    [result] = records(caplog, "vlm_attempt_result")
    assert result["rule"] == rule and result["field_path"] == path
    assert result["outcome"] == "failed"
    assert "PRIVATE_" not in caplog.text


async def test_unknown_dynamic_path_and_cancelled_waiter_never_pollute_logs(container, caplog):
    """Динамический ключ ответа недоверен. Отмена до HTTP не создаёт фиктивную попытку."""
    caplog.set_level("INFO", logger="intake")
    container.settings.model_attempts = 1
    container.settings.vlm_request_concurrency = 1
    started, release = asyncio.Event(), asyncio.Event()

    async def transport(request):
        """Удерживает единственный слот до отмены другого обращения."""
        started.set()
        await release.wait()
        return httpx.Response(200, content=sse('{"value":"x","PRIVATE_KEY":42}', "stop"))

    async def invoke():
        """Обе корутины используют один адаптер, но разные диагностические идентификаторы."""
        await container.analysis._validated(
            "PRIVATE_PROMPT", {"task": "PRIVATE_TASK"}, [], SyntheticResult, lambda x: None, ignore
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        container.analysis.vision = SharedVision(container.settings, client)
        first = asyncio.create_task(invoke())
        await asyncio.wait_for(started.wait(), 5)
        waiting = asyncio.create_task(invoke())
        await asyncio.sleep(0)
        waiting.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        with pytest.raises(IntakeError):
            await first
    assert len(records(caplog, "vlm_attempt_started")) == 1
    [result] = records(caplog, "vlm_attempt_result")
    assert result["rule"] == "extra_forbidden"
    assert result["field_path"] is None
    assert "PRIVATE_" not in caplog.text
