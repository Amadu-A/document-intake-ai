# app/application/vlm_diagnostics.py
"""Связь запроса к VLM с проверкой ответа без передачи диагностики в модель и SSE."""

import json
import logging
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from time import perf_counter
from typing import get_args

from pydantic_core import ErrorType

from app.domain.document_kinds import categories

TASKS = frozenset(
    {
        "classify_document",
        "extract_document",
        "read_primary_document_date",
        "read_primary_fields",
        "read_financial_parties",
        "read_related_court_dates",
        "reconcile_related_date_summary",
    }
)
ERROR_TYPES = frozenset(get_args(ErrorType))
_document: ContextVar[tuple[int, Counter] | None] = ContextVar("vlm_document", default=None)


@contextmanager
def diagnostic_document(index: int):
    """Нумерует вспомогательные окна внутри одного блока, не меняя запросы модели."""
    token = _document.set((index, Counter()))
    try:
        yield
    finally:
        _document.reset(token)


class VlmAttempt:
    """Объединяет только доверенные технические данные одной попытки в своей корутине."""

    def __init__(self, operation_id: str, context: dict, attempt: int) -> None:
        """Группирует повторы одного окна, не сохраняя блок, промпт, факты и идентификатор job."""
        part = context.get("part") or {}
        index = (context.get("group") or {}).get("document_index")
        block = part.get("block_id")
        if index is None and isinstance(block, str):
            suffix = block.rpartition(":")[2]
            if ":" in block and 0 < len(suffix) <= 5 and suffix.isdecimal():
                index = int(suffix)
        window = part.get("part_index")
        task = context.get("task")
        if (scope := _document.get()) and isinstance(task, str) and task in TASKS:
            index, counts = scope
            if window is None:
                if attempt == 1:
                    counts[task] += 1
                window = counts[task]
        self.labels = {
            "operation_id": operation_id,
            "task": task if isinstance(task, str) and task in TASKS else "other",
            "segment_index": index if type(index) is int and 1 <= index <= 10000 else None,
            "part_index": window if type(window) is int and 1 <= window <= 10000 else None,
            "attempt": attempt,
            "retry_of": attempt - 1 if attempt > 1 else None,
        }
        self.started_at = perf_counter()
        self.http_started = False
        self.timing: dict = {}
        self.reason: str | None = None

    @contextmanager
    def bind(self):
        """Изолирует измерение до выхода из порта, в том числе при отмене и потере lease."""
        token = current_attempt.set(self)
        try:
            yield
        finally:
            current_attempt.reset(token)

    def _log(self, event: str, **fields) -> None:
        """Пишет в технический журнал без новых транзакций сохранения состояния задания."""
        logging.getLogger("intake").info(
            json.dumps(
                {
                    "event": event,
                    "timestamp": datetime.now(UTC).isoformat(),
                    **self.labels,
                    **fields,
                }
            )
        )

    def start_http(self) -> None:
        """Начало HTTP после семафора и подготовки изображений, не обещание повтора."""
        self.http_started = True
        self._log("vlm_attempt_started")

    def complete(
        self, outcome: str, *, rule: str | None = None, field_path: str | None = None
    ) -> None:
        """Исход попытки одновременно служит результатом повтора с номером retry_of."""
        self._log(
            "vlm_attempt_result",
            outcome=outcome,
            rejected=outcome != "accepted",
            exhausted=outcome == "failed",
            reason=self.reason,
            rule=rule,
            field_path=field_path,
            elapsed_ms=round((perf_counter() - self.started_at) * 1000, 2),
            http_started=self.http_started,
            wait_ms=self.timing.get("wait_ms"),
            http_ms=self.timing.get("http_ms"),
            prompt_tokens=self.timing.get("prompt_tokens"),
            completion_tokens=self.timing.get("completion_tokens"),
        )


current_attempt: ContextVar[VlmAttempt | None] = ContextVar("vlm_attempt", default=None)


def schema_issue(error: dict, schema: dict) -> tuple[str, str | None]:
    """Допускает только имена из схемы и индексы, никогда произвольный ключ или сообщение."""
    rule = error["type"] if error["type"] in ERROR_TYPES else "validation_error"
    names = set(schema.get("properties", {}))
    for definition in schema.get("$defs", {}).values():
        names.update(definition.get("properties", {}))
    path = []
    for key in error["path"]:
        if type(key) is int and 0 <= key < 10000:
            path.append(str(key))
        elif path == ["details"] and key in categories():
            continue
        elif key in names:
            path.append(key)
        else:
            break
    return rule, ".".join(path) or None
