# tests/test_vision_details.py
"""Дополнительный фрагмент улучшает видимость мелкого текста, сохраняя исходную страницу."""

import base64
import json
from io import BytesIO

import httpx
import pytest
from PIL import Image, ImageColor

from app.infrastructure.vision import SharedVision


@pytest.mark.parametrize("details", [False, True])
@pytest.mark.parametrize("stored_footer", [False, True])
@pytest.mark.parametrize("header_requested", [False, True])
async def test_footer_detail_keeps_pixels_and_page_identity(
    settings, tmp_path, details, stored_footer, header_requested
):
    """В запросе остаётся оригинал; footer не меняет пиксели и не получает отдельный PageRef."""
    preview = tmp_path / "synthetic.png"
    with Image.new("RGB", (90, 120), "white") as image:
        image.paste("blue", (0, 80, 90, 120))
        image.save(preview)
    page = {"file_id": "source", "page_number": 17, "preview": str(preview)}
    if stored_footer:
        footer_path = tmp_path / "footer.png"
        with Image.new("RGB", (180, 80), "blue") as image:
            image.save(footer_path)
        page["footer_preview"] = str(footer_path)
        header_path = tmp_path / "header.png"
        with Image.new("RGB", (180, 80), "lime") as image:
            image.save(header_path)
        page["header_preview"] = str(header_path)
    captured = []

    async def transport(request):
        """Фиксирует настоящий HTTP payload без подключения к внешнему VLM."""
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            text=(
                'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            ),
        )

    async def emit(kind, data):
        """Не публикует синтетические ответы в production logs."""

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        await SharedVision(settings, client).request(
            "Синтетический запрос",
            {
                "footer_details": details,
                "header_detail_page": (
                    {"file_id": "source", "page_number": 17} if header_requested else None
                ),
            },
            [page],
            {"type": "object"},
            emit,
        )
    content = captured[0]["messages"][1]["content"]
    images = [c["image_url"]["url"] for c in content if c["type"] == "image_url"]
    assert len(images) == (2 if details else 1)
    assert base64.b64decode(images[0].split(",")[1]) == preview.read_bytes()
    if details:
        assert json.loads(content[-2]["text"]) == {
            "file_id": "source",
            "page_number": 17,
            "region": "header" if stored_footer and header_requested else "bottom_third",
            "same_physical_page": True,
        }
        with Image.open(BytesIO(base64.b64decode(images[-1].split(",")[1]))) as footer:
            assert footer.size == ((180, 80) if stored_footer else (90, 40))
            color = [0, 255, 0] if stored_footer and header_requested else [0, 0, 255]
            assert footer.tobytes() == bytes(color) * (footer.width * footer.height)


@pytest.mark.parametrize(
    "rotation,colors",
    [
        (0, ["red", "lime", "blue", "yellow"]),
        (90, ["blue", "red", "yellow", "lime"]),
        (180, ["yellow", "blue", "lime", "red"]),
        (270, ["lime", "yellow", "red", "blue"]),
    ],
)
async def test_primary_refinement_sends_new_readable_regions_without_changing_page(
    settings, tmp_path, rotation, colors
):
    """Новые увеличенные области читаются после поворота; каждая сохраняет физический адрес."""
    preview = tmp_path / "primary.png"
    with Image.new("RGB", (120, 180), "white") as source:
        source.paste("red", (0, 0, 60, 72))
        source.paste("lime", (60, 0, 120, 72))
        source.paste("blue", (0, 120, 60, 180))
        source.paste("yellow", (60, 120, 120, 180))
        source.save(preview)
    before = preview.read_bytes()
    captured = []

    async def transport(request):
        """Принимает только synthetic PNG и возвращает пустой JSON, без внешней сети."""
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            text=(
                'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            ),
        )

    async def emit(kind, data):
        """Синтетические события не публикуются в эксплуатационный журнал."""

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        await SharedVision(settings, client).request(
            "Synthetic",
            {"primary_field_details": True},
            [
                {
                    "file_id": "source",
                    "page_number": 17,
                    "preview": str(preview),
                    "ocr_rotation": rotation,
                }
            ],
            {"type": "object"},
            emit,
        )
    content = captured[0]["messages"][1]["content"]
    images = [item["image_url"]["url"] for item in content if item["type"] == "image_url"]
    assert len(images) == 5
    assert preview.read_bytes() == before
    regions = [json.loads(item["text"]) for item in content[1:] if item["type"] == "text"]
    assert [item.get("region") for item in regions[1:]] == [
        "header_left",
        "header_right",
        "footer_left",
        "footer_right",
    ]
    assert all(item["file_id"] == "source" and item["page_number"] == 17 for item in regions)
    for encoded, color in zip(images[1:], colors, strict=True):
        with Image.open(BytesIO(base64.b64decode(encoded.split(",")[1]))) as crop:
            assert crop.getpixel((crop.width // 2, crop.height // 2)) == ImageColor.getrgb(color)


async def test_initial_header_detail_keeps_existing_footer(settings, tmp_path):
    """Одностраничное извлечение видит увеличенный заголовок и прежнюю нижнюю область."""
    preview = tmp_path / "header-footer.png"
    with Image.new("RGB", (90, 120), "white") as image:
        image.paste("red", (0, 0, 90, 48))
        image.paste("blue", (0, 80, 90, 120))
        image.save(preview)
    captured = []

    async def transport(request):
        """Фиксирует синтетические исходящие изображения одного запроса."""
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            text=(
                'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            ),
        )

    async def emit(kind, data):
        """Синтетические события не выводятся."""

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        await SharedVision(settings, client).request(
            "Synthetic",
            {"footer_details": True, "header_details": True},
            [{"file_id": "source", "page_number": 1, "preview": str(preview)}],
            {"type": "object"},
            emit,
        )
    content = captured[0]["messages"][1]["content"]
    images = [item["image_url"]["url"] for item in content if item["type"] == "image_url"]
    assert len(images) == 3
    for encoded, color in zip(images[1:], ["blue", "red"], strict=True):
        with Image.open(BytesIO(base64.b64decode(encoded.split(",")[1]))) as crop:
            assert crop.getpixel((crop.width // 2, crop.height // 2)) == ImageColor.getrgb(color)


async def test_classification_adds_header_only_for_addressed_page(settings, tmp_path):
    """Классификация сохраняет все полные страницы и добавляет один адресный заголовок."""
    preview = tmp_path / "classification.png"
    with Image.new("RGB", (90, 120), "red") as image:
        image.save(preview)
    captured = []

    async def transport(request):
        """Проверяет настоящий payload без внешнего VLM."""
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            text=(
                'data: {"choices":[{"delta":{"content":"{}"},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            ),
        )

    async def emit(kind, data):
        """Не публикует synthetic сообщения."""

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        await SharedVision(settings, client).request(
            "Synthetic",
            {"header_details": True, "header_detail_page": {"file_id": "source", "page_number": 2}},
            [{"file_id": "source", "page_number": n, "preview": str(preview)} for n in (1, 2)],
            {"type": "object"},
            emit,
        )
    content = captured[0]["messages"][1]["content"]
    assert sum(c["type"] == "image_url" for c in content) == 3
    labels = [json.loads(c["text"]) for c in content[1:] if c["type"] == "text"]
    assert [c["page_number"] for c in labels] == [1, 2, 2]
    assert labels[-1]["region"] == "header"
