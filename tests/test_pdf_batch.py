# tests/test_pdf_batch.py
"""Изолированная пакетная сборка PDF, её отказ, отмена и повторная попытка."""

import asyncio
import hashlib
import json
import random
import sys
from pathlib import Path
from uuid import uuid4

import pymupdf
import pytest
from pydantic import ValidationError

from app.core.settings import Settings
from app.domain.errors import IntakeError, LeaseLost
from app.domain.jobs import Job, utcnow
from app.domain.segmentation import PageRef, PageRotation
from app.infrastructure.storage import FileStorage
from app.worker import process
from tests.support import pdf_bytes
from tests.test_document_batch import batch
from tests.test_page_rotations_api import marked_pdf


def test_batch_size_from_environment(monkeypatch):
    """Возврат к одному документу не требует пересборки кода; верхняя граница жёсткая."""
    for value in (1, 20):
        monkeypatch.setenv("PDF_BATCH_SIZE", str(value))
        assert Settings(_env_file=None).pdf_batch_size == value
    for value in (0, 21):
        monkeypatch.setenv("PDF_BATCH_SIZE", str(value))
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


def prepared(store, sources):
    """Создаёт независимые синтетические исходники вне текущей попытки."""
    job = Job(
        id=str(uuid4()),
        status="running",
        created_at=utcnow(),
        expires_at=None,
        owner="test",
        sources=[],
        prompts={},
        fence=2,
    )
    root = store.directory(job.id)
    root.mkdir()
    pages = []
    for name, data in sources.items():
        path = root / f"{name}.pdf"
        path.write_bytes(data)
        with pymupdf.open(path) as source:
            pages.extend(
                {"file_id": name, "page_number": n + 1, "pdf": str(path)}
                for n in range(len(source))
            )
    job.manifest = {"pages": pages}
    return job


async def active(job_id, fence):
    """Допускает только выданное тестом поколение."""
    return bool(job_id) and fence == 2


@pytest.mark.parametrize(("size", "count"), [(1, 3), (20, 111)])
async def test_pdf_batch_processes_are_serial_and_bounded(settings, monkeypatch, size, count):
    """Проверяет число настоящих дочерних процессов, порядок и хеш каждого PDF."""
    settings.pdf_batch_size = size
    store = FileStorage(settings)
    job = prepared(store, {"a": pdf_bytes(count)})
    documents = {f"d{n}": [PageRef(file_id="a", page_number=n)] for n in range(1, count + 1)}
    children, sizes = [], []
    spawn = asyncio.create_subprocess_exec

    async def record(*args, **kwargs):
        """Каждая следующая серия начинается после завершения предыдущего процесса."""
        assert not children or children[-1].returncode == 0
        request = await asyncio.to_thread(Path(args[-1]).read_text, "utf-8")
        sizes.append(len(json.loads(request)["documents"]))
        children.append(await spawn(*args, **kwargs))
        return children[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    result = await store.pdf(job, documents, active)
    assert sizes == ([1, 1, 1] if size == 1 else [20, 20, 20, 20, 20, 11])
    assert list(result) == list(documents)
    for i, artifact in enumerate(result.values(), 1):
        raw = await asyncio.to_thread(Path(artifact["path"]).read_bytes)
        assert len(raw) == artifact["byte_size"]
        assert hashlib.sha256(raw).hexdigest() == artifact["sha256"]
        with pymupdf.open(stream=raw) as pdf:
            assert len(pdf) == 1 and pdf[0].get_text().strip() == f"SYNTHETIC PAGE {i}"


async def test_pdf_batch_respects_source_order_exclusions_and_angles(settings):
    """Сквозные номера не подменяют физические адреса и углы разных оригиналов."""
    settings.pdf_batch_size = 20
    store = FileStorage(settings)
    job = prepared(store, {"a": marked_pdf("A", 90), "b": marked_pdf("B")})
    a1, a2, b1, b2 = [
        PageRef(file_id=p["file_id"], page_number=p["page_number"]) for p in job.manifest["pages"]
    ]
    job.page_rotations = [
        PageRotation(**ref.model_dump(), clockwise_degrees=angle)
        for ref, angle in ((a1, 0), (a2, 180), (b1, 90), (b2, 270))
    ]
    result = await store.pdf(job, {"mixed": [b1, a2], "last": [a1]}, active)
    with pymupdf.open(result["mixed"]["path"]) as doc:
        assert [(p.get_text().strip(), p.rotation) for p in doc] == [("B 1", 90), ("A 2", 270)]
    with pymupdf.open(result["last"]["path"]) as doc:
        assert [(p.get_text().strip(), p.rotation) for p in doc] == [("A 1", 0)]
    assert b2.model_dump() not in [p for d in result.values() for p in d["pages"]]


async def test_cross_job_source_denied(settings):
    """Другой каталог задания внутри того же storage root не является допустимым источником."""
    store = FileStorage(settings)
    first, second = [prepared(store, {"a": pdf_bytes()}) for _ in range(2)]
    first.manifest = second.manifest
    with pytest.raises(IntakeError) as fault:
        await store.pdf(first, {"d": [PageRef(file_id="a", page_number=1)]}, active)
    assert fault.value.code == "access_denied"


@pytest.mark.parametrize("reason", ["damaged", "size", "disk"])
async def test_failed_series_has_no_partial_manifest_or_ocr(client, container, monkeypatch, reason):
    """После первой удачной серии отказ следующей не даёт частичного результата."""
    container.settings.pdf_batch_size = 2
    container.settings.document_max_mb = 1
    job_id = await batch(client, container, count=4)
    root = container.storage.directory(job_id)
    prior = root / "earlier.pdf"
    prior.write_bytes(pdf_bytes())
    old_digest = hashlib.sha256(prior.read_bytes()).digest()
    original = container.storage._pdf_batch
    starts = []

    async def damaged(directory, items):
        """Второй элемент второй серии повреждён либо нарушает реальный лимит размера."""
        starts.append(directory)
        if len(starts) == 2:
            if reason == "disk":
                container.settings.storage_min_free_mb = 10**12
            else:
                path = directory / "fault.pdf"
                if reason == "size":
                    with pymupdf.open() as pdf:
                        page = pdf.new_page()
                        data = random.Random(17).randbytes(3 * 800 * 800)
                        image = pymupdf.Pixmap(pymupdf.csRGB, 800, 800, data, False)
                        page.insert_image(page.rect, pixmap=image)
                        pdf.save(path)
                else:
                    path.write_bytes(b"broken")
                items[1]["pages"] = [{"pdf": str(path), "page_number": 1}]
        await original(directory, items)

    async def reject(*args):
        """Любое обращение к OCR до проверки PDF нарушает контракт."""
        pytest.fail("Запущен OCR до завершения фактической проверки всех PDF")

    monkeypatch.setattr(container.storage, "_pdf_batch", damaged)
    monkeypatch.setattr(container.analysis.ocr, "recognize", reject)
    await process(container, job_id)
    final = await container.database.get(job_id)
    expected = {
        "damaged": "file_conversion_failed",
        "size": "upload_file_limit",
        "disk": "storage_insufficient",
    }
    assert final.status == "failed" and final.error["code"] == expected[reason]
    assert not final.manifest["documents"] and not final.document_results
    assert len(starts) == 2 and not starts[0].exists()
    assert hashlib.sha256(prior.read_bytes()).digest() == old_digest


async def test_revoked_fence_discards_unpublished_files_then_restores(settings):
    """До передачи метаданных попытка повторно проверяется, восстановление изолировано."""
    settings.pdf_batch_size = 20
    store = FileStorage(settings)
    job = prepared(store, {"a": pdf_bytes(2)})
    documents = {str(n): [PageRef(file_id="a", page_number=n)] for n in (1, 2)}
    checks = []

    async def revoke(job_id, fence):
        """Моделирует отзыв поколения во время выполнения дочернего процесса."""
        checks.append((job_id, fence))
        return len(checks) == 1

    job.fence = 1
    with pytest.raises(LeaseLost):
        await store.pdf(job, documents, revoke)
    assert checks == [(job.id, 1)] * 2
    assert not list((store.directory(job.id) / "attempt-1").iterdir())
    job.fence = 2
    restored = await store.pdf(job, documents, active)
    assert list(restored) == list(documents)
    assert all("attempt-2" in Path(a["path"]).parts for a in restored.values())


@pytest.mark.parametrize("expired", [False, True])
async def test_converter_stops_on_cancel_or_timeout(settings, monkeypatch, expired):
    """Отмена и тайм-аут завершают дочерний процесс и очищают его неполную серию."""
    settings.pdf_batch_size = 20
    store = FileStorage(settings)
    job = prepared(store, {"a": pdf_bytes(2)})
    entered, children, spawn = asyncio.Event(), [], asyncio.create_subprocess_exec
    if expired:
        settings.conversion_timeout_seconds = 0.1

    async def blocked(*args, **kwargs):
        """Подменяет только программу процесса, сохраняя механизмы отмены и изоляции."""
        child = await spawn(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
        children.append(child)
        entered.set()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", blocked)
    documents = {str(n): [PageRef(file_id="a", page_number=n)] for n in (1, 2)}
    task = asyncio.create_task(store.pdf(job, documents, active))
    await asyncio.wait_for(entered.wait(), 5)
    if not expired:
        task.cancel()
    with pytest.raises(IntakeError if expired else asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert len(children) == 1 and children[0].returncode is not None
    assert not list((store.directory(job.id) / "attempt-2").iterdir())
