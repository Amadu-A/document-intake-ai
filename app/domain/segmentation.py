# app/domain/segmentation.py
"""Физические адреса, повороты и технические окна; семантических эвристик здесь нет."""

from typing import Literal

from pydantic import Field, field_validator

from app.domain.errors import IntakeError
from app.domain.schema import StrictModel


class PageRef(StrictModel):
    """Неизменяемый адрес страницы исходного файла."""

    model_config = {"frozen": True, "extra": "forbid"}
    file_id: str
    page_number: int = Field(ge=1)


class PageRotation(PageRef):
    """Добавочный угол по часовой стрелке относительно исходного превью страницы."""

    clockwise_degrees: Literal[0, 90, 180, 270]

    @field_validator("clockwise_degrees", mode="before")
    @classmethod
    def integer_angle(cls, value: object) -> object:
        """Принимает только целые числа, включая явно утверждённый нулевой угол."""
        if type(value) is not int:
            raise ValueError("Угол страницы должен быть целым числом")
        return value


def merge_page_rotations(
    saved: list[PageRotation], changes: list[PageRotation], physical: list[PageRef]
) -> list[PageRotation]:
    """Заменяет углы выбранных физических листов, проверяя уникальность и состав пакета."""
    order = [(page.file_id, page.page_number) for page in physical]
    updates = {(page.file_id, page.page_number): page for page in changes}
    if len(updates) != len(changes) or not updates.keys() <= set(order):
        raise IntakeError(
            "invalid_page_rotation", "Страницы для поворота повторяются или не найдены"
        )
    angles = {(page.file_id, page.page_number): page for page in saved}
    angles.update(updates)
    return [angles[key] for key in order if key in angles]


def windows(pages: list, size: int, overlap: int = 0) -> list[list]:
    """Делит техническую последовательность для OCR и извлечения реквизитов."""
    if size <= 0 or not 0 <= overlap < size:
        raise ValueError("Некорректная геометрия окна")
    result = []
    start = 0
    while start < len(pages):
        result.append(pages[start : start + size])
        if start + size >= len(pages):
            break
        start += size - overlap
    return result


def page_spans(refs: list[PageRef], physical: list[PageRef]) -> list[dict]:
    """Сжимает уже назначенные страницы без изменения состава документа."""
    positions = {p: i for i, p in enumerate(physical, 1)}
    output = []
    for ref in refs:
        position = positions[ref]
        if output and output[-1]["end"] + 1 == position:
            output[-1]["end"] = position
        else:
            output.append({"start": position, "end": position})
    return output
