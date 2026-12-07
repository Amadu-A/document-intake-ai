# tests/test_page_rotations_api.py
"""Повороты проходят от сохранённой ревизии через OCR/VLM к PDF и ZIP с прежними PageRef."""

import base64
import json
import zipfile
from io import BytesIO

import httpx
import pymupdf
from PIL import Image
from pydantic import SecretStr

from app.application.analysis import Analyze, document_fingerprint
from app.domain.boundaries import ApprovedPlan, ManualPlan
from app.domain.segmentation import PageRotation
from app.infrastructure.docling import DoclingOCR
from app.infrastructure.vision import SharedVision
from app.worker import process
from tests.support import ScriptedVision, fixed_group
from tests.test_adapters import multipart_fields
from tests.test_boundary_api import FOREIGN, KEY, confirm, create, segmentation
from tests.test_document_processing import classification, emit, job


def marked_pdf(label, native_rotation=0):
    """Создаёт две страницы с красным маркером для проверки направления поворота."""
    with pymupdf.open() as pdf:
        for number in (1, 2):
            page = pdf.new_page(width=400, height=600)
            page.draw_rect((28, 40, 112, 120), color=None, fill=(1, 0, 0))
            page.insert_text((45, 150), f"{label} {number}")
            if number == 2:
                page.set_rotation(native_rotation)
        return pdf.tobytes()


def red_corner(data):
    """Находит маркер в растре, различая все четыре ориентации."""
    with Image.open(BytesIO(data)) as image:
        width, height = image.size
        corners = {
            "tl": (width // 8, height // 8),
            "tr": (width * 7 // 8, height // 8),
            "br": (width * 7 // 8, height * 7 // 8),
            "bl": (width // 8, height * 7 // 8),
        }
        return [name for name, pixel in corners.items() if image.getpixel(pixel)[:3] == (255, 0, 0)]


async def test_rotations_bind_review_ocr_vision_and_downloads(client, container):
    """Контрактные ответы shared имитируются; запросы OCR/VLM и сборка PDF выполняются штатно."""
    sources = {"first.pdf": marked_pdf("A", 90), "second.pdf": marked_pdf("B")}
    ocr_windows, vision_inputs = [], {}
    scripted = ScriptedVision()
    container.settings.docling_api_key = SecretStr("synthetic-docling-api-key")

    async def transport(request):
        """Проверяет фактический PDF Docling и PNG VLM, возвращая синтетические ответы."""
        if request.url.path.endswith("/convert/file"):
            with pymupdf.open(stream=multipart_fields(request)["files"][0]) as pdf:
                ocr_windows.append({page.get_text().strip(): page.rotation for page in pdf})
            count = len(ocr_windows[-1])
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "document": {
                        "json_content": {
                            "pages": {str(i): {} for i in range(1, count + 1)},
                            "texts": [
                                {"text": "Синтетический OCR", "prov": [{"page_no": i}]}
                                for i in range(1, count + 1)
                            ],
                        }
                    },
                },
            )
        assert request.url.path.endswith("/chat/completions")
        payload = json.loads(request.content)
        content = payload["messages"][1]["content"]
        context = json.loads(content[0]["text"])
        schema = payload["response_format"]["json_schema"]["schema"]
        images = []
        for item, image in zip(content[1::2], content[2::2], strict=True):
            ref = json.loads(item["text"])
            if "region" not in ref:
                data = base64.b64decode(image["image_url"]["url"].partition(",")[2])
                images.append((ref["file_id"], ref["page_number"], red_corner(data)))
        vision_inputs.setdefault(schema["title"], []).append(images)
        response = await scripted.request("", context, [], schema, emit)
        event = {"choices": [{"delta": {"content": json.dumps(response)}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as upstream:
        container.analysis = Analyze(
            container.database,
            container.storage,
            SharedVision(container.settings, upstream),
            DoclingOCR(container.settings, upstream),
            container.settings,
        )
        response = await client.post(
            "/api/v1/uploads",
            headers=KEY,
            files=[("files", (name, value, "application/pdf")) for name, value in sources.items()],
        )
        assert response.status_code == 202
        identifier = response.json()["job_id"]
        endpoint = f"/api/v1/jobs/{identifier}"
        await process(container, identifier)
        preview = await segmentation(client, identifier)
        (a1, a2), (b1, b2) = (item["pages"] for item in preview["draft_plan"]["documents"])
        early = await client.patch(
            endpoint + "/segmentation/rotations",
            headers=KEY,
            json={
                "expected_revision": preview["plan_revision"],
                "page_rotations": [{**a2, "clockwise_degrees": 90}],
            },
        )
        assert early.status_code == 200
        assert (
            early.json()["draft_plan"] == preview["draft_plan"]
            and not early.json()["skip_segmentation"]
        )
        assert (await client.post(endpoint + "/start", headers=KEY)).status_code == 202
        await process(container, identifier)
        review = await segmentation(client, identifier)
        assert review["can_confirm"] and review["can_rotate"]
        assert review["page_rotations"] == [{**a2, "clockwise_degrees": 90}]
        assert ocr_windows == [{"A 1": 0, "A 2": 180, "B 1": 0, "B 2": 0}]
        assert vision_inputs["PairAnswer"] == [[], []]

        edited = await client.put(
            endpoint + "/segmentation",
            headers=KEY,
            json={
                "expected_revision": review["plan_revision"],
                "documents": [{"client_id": "mixed", "pages": [b1, a2, a1]}],
                "excluded_pages": [b2],
                "page_order": [b1, a2, a1, b2],
            },
        )
        assert edited.status_code == 200
        turns = [
            {**ref, "clockwise_degrees": angle}
            for ref, angle in ((a1, 0), (a2, 180), (b1, 90), (b2, 270))
        ]
        updated = await client.patch(
            endpoint + "/segmentation/rotations",
            headers=KEY,
            json={"expected_revision": edited.json()["plan_revision"], "page_rotations": turns},
        )
        assert updated.status_code == 200 and updated.json()["page_rotations"] == turns
        await confirm(client, identifier, updated.json()["plan_revision"])
        frozen = await segmentation(client, identifier)
        assert frozen["approved_plan"]["page_rotations"] == turns and not frozen["can_rotate"]
        guessed = classification()
        guessed["page_rotations"] = [{**ref, "clockwise_degrees": 270} for ref in (b1, a2, a1)]
        scripted.answers.append(guessed)
        await process(container, identifier)

    assert ocr_windows[1:] == [{"A 1": 0, "A 2": 270, "B 1": 90}]
    expected = [
        (b1["file_id"], 1, ["tr"]),
        (a2["file_id"], 2, ["bl"]),
        (a1["file_id"], 1, ["tl"]),
    ]
    for stage in ("DocumentClassification", "DetailedExtraction"):
        assert vision_inputs[stage] == [expected]
    status = (await client.get(endpoint, headers=KEY)).json()
    assert status["status"] == "completed_with_warnings"
    assert list(status["document_processing"].values())[0]["status"] == "recognized"
    for source in status["sources"]:
        original = await client.get(source["file_url"], headers=KEY)
        assert original.content == sources[source["file_name"]]
    artifact = status["artifacts"][0]
    pdf_response = await client.get(artifact["file_url"], headers=KEY)
    with pymupdf.open(stream=pdf_response.content) as pdf:
        assert [page.get_text().strip() for page in pdf] == ["B 1", "A 2", "A 1"]
        assert [page.rotation for page in pdf] == [90, 270, 0]
        assert [red_corner(page.get_pixmap().tobytes("png")) for page in pdf] == [
            ["tr"],
            ["bl"],
            ["tl"],
        ]
    archive = (await client.post(endpoint + "/archive", headers=KEY)).json()
    zipped = await client.get(archive["file_url"], headers=KEY)
    with zipfile.ZipFile(BytesIO(zipped.content)) as bundle:
        assert bundle.namelist() == [f"doc_1/{artifact['file_name']}"]
        assert bundle.read(bundle.namelist()[0]) == pdf_response.content


async def test_rotation_updates_require_unique_known_pages_owner_and_current_revision(
    client, container
):
    """Ошибка команды не меняет ревизию, а гонки с запуском защищены записью задания."""
    data = await create(client, endpoint="uploads", pages=2)
    identifier = data["job_id"]
    endpoint = f"/api/v1/jobs/{identifier}"
    await process(container, identifier)
    current = await segmentation(client, identifier)
    revision = current["plan_revision"]
    first = current["draft_plan"]["documents"][0]["pages"][0]
    rotation = {**first, "clockwise_degrees": 90}

    async def rotate(values, expected_revision=revision, headers=KEY):
        """Отправляет одну серверную команду на известный пакет."""
        return await client.patch(
            endpoint + "/segmentation/rotations",
            headers=headers,
            json={"expected_revision": expected_revision, "page_rotations": values},
        )

    assert (await rotate([rotation], headers=FOREIGN)).status_code == 404
    assert (await rotate([rotation], expected_revision=revision - 1)).status_code == 409
    for invalid in (
        [],
        [rotation, rotation],
        [{**rotation, "file_id": "other"}],
        [{**rotation, "page_number": 3}],
        [{**rotation, "clockwise_degrees": 45}],
        [{**rotation, "clockwise_degrees": False}],
    ):
        assert (await rotate(invalid)).status_code == 422
    assert (await segmentation(client, identifier))["page_rotations"] == []
    saved = await rotate([rotation])
    assert saved.status_code == 200 and saved.json()["plan_revision"] == revision + 1
    replay = await rotate([rotation], expected_revision=revision + 1)
    assert replay.status_code == 200 and replay.json()["plan_revision"] == revision + 1
    assert (await client.post(endpoint + "/start", headers=KEY)).status_code == 202
    during = await rotate([{**rotation, "clockwise_degrees": 270}], expected_revision=revision + 1)
    assert (
        during.status_code == 409 and during.json()["error"]["code"] == "page_rotation_unavailable"
    )
    await process(container, identifier)
    locked = await rotate([rotation], expected_revision=revision + 2)
    assert locked.status_code == 409 and locked.json()["error"]["code"] == "plan_locked"
    assert (await segmentation(client, identifier))["approved_plan"]["page_rotations"] == [rotation]


def test_document_fingerprint_uses_only_approved_angles_for_its_pages(container):
    """Переиспользует старый checkpoint без правок, но различает поворот и явный 0°."""
    record = job(container)
    group = fixed_group([{"file_id": "source", "page_number": 1}])
    base = document_fingerprint(record, group)

    def fingerprint(page_number, angle):
        """Имитирует чтение неизменяемой ориентации из сохранённого подтверждения."""
        rotation = PageRotation(file_id="source", page_number=page_number, clockwise_degrees=angle)
        record.approved_plan = ApprovedPlan.from_draft(ManualPlan(), [rotation])
        return document_fingerprint(record, group)

    assert fingerprint(2, 90) == base
    assert len({base, fingerprint(1, 90), fingerprint(1, 0), fingerprint(1, 270)}) == 4
