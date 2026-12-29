# app/domain/financial_parties.py
"""Независимое буквальное чтение ролей сторон УПД/счёта-фактуры, без публичных новых полей."""

import re
from typing import Literal

from pydantic import Field

from app.domain.errors import IntakeError
from app.domain.identities import name_key
from app.domain.schema import StrictModel
from app.domain.segmentation import PageRef


class FinancialPartyReading(StrictModel):
    """Идентичность одной явно напечатанной стороны и её адресное свидетельство."""

    role: Literal["seller", "buyer"]
    source_quote: str | None = Field(max_length=1600)
    source_page: PageRef
    readability: Literal["legible", "missing", "ambiguous"]
    name: str | None = Field(max_length=500)
    inn: str | None = Field(max_length=12)
    kpp: str | None = Field(max_length=9)
    ogrn: str | None = Field(max_length=15)
    warnings: list[str]


class FinancialPartiesReading(StrictModel):
    """Компактный ответ только о напечатанных продавце и покупателе."""

    readings: list[FinancialPartyReading] = Field(min_length=2, max_length=2)


def role_witness(role: str, quote: str) -> bool:
    """Требует явной роли; соседняя противоположная строка не подтверждает привязку."""
    own, other = ("продавец", "покупатель") if role == "seller" else ("покупатель", "продавец")
    words = re.findall(r"[а-яё]+", quote.casefold())
    return own in words and other not in words


def validate_financial_parties(
    value: FinancialPartiesReading,
    allowed: set[PageRef],
    *,
    witnessed_names: dict[str, str] | None = None,
) -> None:
    """Проверяет роли, буквальную идентичность и страницы, не исправляя значения модели."""
    if {r.role for r in value.readings} != {"seller", "buyer"}:
        raise IntakeError("schema_validation_failed", "Нужны разные роли seller и buyer")
    for entry in value.readings:
        if entry.source_page is not None and entry.source_page not in allowed:
            raise IntakeError("schema_validation_failed", "Сторона вне текущей основной части")
        if entry.readability != "legible":
            if any(getattr(entry, f) is not None for f in ("name", "inn", "kpp", "ogrn")):
                raise IntakeError("schema_validation_failed", "Неоднозначная сторона требует null")
            if not entry.warnings:
                raise IntakeError("schema_validation_failed", "Неизвестная сторона требует warning")
            continue
        quote = entry.source_quote or ""
        name = entry.name
        if name is None and entry.inn and witnessed_names:
            # Новая строка должна повторять уже подтверждённое имя целиком.
            # Одних цифр и совпадения ИНН для привязки недостаточно.
            old = witnessed_names.get(entry.role)
            if old and re.search(r"(?<!\w)" + re.escape(old) + r"(?!\w)", quote, re.IGNORECASE):
                name = old
        if not name or not entry.source_page or not role_witness(entry.role, quote):
            raise IntakeError(
                "schema_validation_failed",
                f"{entry.role}: нужны имя, страница и отдельная цитата с явной ролью "
                "Продавец либо Покупатель; не добавляй противоположную строку",
            )
        if not name_key(name) or name_key(name) not in name_key(quote):
            raise IntakeError(
                "schema_validation_failed", "Имя не подтверждено цитатой; не расшифровывай инициалы"
            )
        for field, lengths in (("inn", {10, 12}), ("kpp", {9}), ("ogrn", {13, 15})):
            identifier = getattr(entry, field)
            if identifier is not None and (
                not identifier.isascii()
                or not identifier.isdigit()
                or len(identifier) not in lengths
                or not re.search(r"(?<!\d)" + re.escape(identifier) + r"(?!\d)", quote)
            ):
                raise IntakeError(
                    "schema_validation_failed",
                    f"{entry.role}.{field}: нужны буквальные цифры цитаты",
                )
