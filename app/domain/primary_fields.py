# app/domain/primary_fields.py
"""Внутреннее адресное чтение собственных реквизитов; публичные схемы не расширяются."""

import re
import unicodedata
from datetime import date
from typing import Literal

from pydantic import Field

from app.domain.errors import IntakeError
from app.domain.related_dates import literal_date
from app.domain.schema import StrictModel
from app.domain.segmentation import PageRef

OWN_FIELDS = ("document_number", "document_date")


class PrimaryFieldReading(StrictModel):
    """Буквальное свидетельство нового визуального чтения одного собственного реквизита."""

    field: Literal["document_number", "document_date"]
    value: str | None = Field(max_length=300)
    readability: Literal["legible", "missing", "ambiguous"]
    role: Literal[
        "own_header",
        "own_requisite",
        "related_document",
        "body_reference",
        "signature",
        "not_stated",
        "ambiguous",
    ]
    literal: str | None = Field(max_length=300)
    source_quote: str | None = Field(max_length=1200)
    source_page: PageRef | None
    warnings: list[str]


class PrimaryFieldsReading(StrictModel):
    """Компактная схема только запрошенных полей, без классификации и остальных реквизитов."""

    readings: list[PrimaryFieldReading] = Field(min_length=1, max_length=2)


def normalized_literal(value: str) -> str:
    """Сохраняет цифры, регистр, алфавит и знаки, нормализуя только NFC/пробелы."""
    return " ".join(unicodedata.normalize("NFC", value).split())


def validate_primary_fields(
    result: PrimaryFieldsReading,
    fields: tuple[str, ...],
    allowed: set[PageRef],
    ambiguous: set[str],
) -> None:
    """Проверяет роль, адрес и literal; повтор того же вида не снимает отмеченное сомнение."""
    returned = [entry.field for entry in result.readings]
    if len(returned) != len(fields) or set(returned) != set(fields):
        raise IntakeError(
            "schema_validation_failed", "Запрошенные собственные поля потеряны или повторены"
        )
    for entry in result.readings:
        if entry.source_page is not None and entry.source_page not in allowed:
            raise IntakeError(
                "schema_validation_failed", "Свидетельство ссылается не на основную часть"
            )
        if (entry.readability == "legible") != (entry.value is not None):
            raise IntakeError(
                "schema_validation_failed", "Читаемость собственного поля противоречит значению"
            )
        if entry.value is None:
            if not entry.warnings:
                raise IntakeError(
                    "schema_validation_failed", "Неизвестный собственный реквизит требует warning"
                )
            continue
        if entry.field in ambiguous:
            raise IntakeError(
                "schema_validation_failed",
                "Повтор того же изображения не снимает неоднозначность: "
                "верни null, ambiguous и warning",
            )
        if (
            entry.role not in {"own_header", "own_requisite"}
            or entry.source_page is None
            or not entry.literal
            or not entry.source_quote
        ):
            raise IntakeError(
                "schema_validation_failed",
                "Собственный реквизит требует собственной роли, "
                "буквального чтения, цитаты и страницы",
            )
        witness, quote = normalized_literal(entry.literal), normalized_literal(entry.source_quote)
        if entry.field == "document_number":
            if normalized_literal(entry.value) != witness:
                raise IntakeError(
                    "schema_validation_failed",
                    "Номер не совпадает с literal: сохрани серию, нули и буквы",
                )
            pattern = r"(?<![\w/])" + re.escape(witness) + r"(?![\w/])"
            # Служебный маркер может стоять между серией и номером в цельной цитате.
            quoted = re.search(pattern, quote) or re.search(
                pattern, normalized_literal(quote.replace("№", " "))
            )
        else:
            try:
                value = date.fromisoformat(entry.value)
            except ValueError:
                value = None
            literal = witness.translate(str.maketrans("", "", '«»"'))
            if value is None or literal_date(literal) != value:
                raise IntakeError(
                    "schema_validation_failed", "Дата не совпадает с буквальным чтением"
                )
            quoted = re.search(
                r"(?<!\d)" + re.escape(witness.casefold()) + r"(?!\d)", quote.casefold()
            )
        if not quoted:
            raise IntakeError(
                "schema_validation_failed", "Literal отсутствует в цитате нового изображения"
            )
