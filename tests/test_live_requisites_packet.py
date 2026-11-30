# tests/test_live_requisites_packet.py
"""Один baseline/after частного пакета через штатные API/worker, без передачи эталона VLM."""

import asyncio
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from time import perf_counter

import httpx
import pymupdf
import pytest

from app.application.analysis import Analyze
from app.application.document_processing import ProcessDocument
from app.core.settings import Settings
from app.domain.boundaries import FixedGroup
from app.domain.jobs import Job
from app.infrastructure.docling import DoclingOCR
from app.infrastructure.vision import SharedVision
from app.worker import process
from tests.live_support import _download_checks
from tests.requisites_comparison import compare_packet, measurement_summary
from tests.test_boundary_api import KEY, confirm, segmentation

pytestmark = [pytest.mark.live, pytest.mark.private]
PACKET_ROOT = Path(".cache/r")


def checksum(path: Path) -> str:
    """Считает SHA-256 потоком; PDF не декодируется в изображения или текст."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def production_digest() -> str:
    """Запрещает незаметное продолжение baseline уже изменённым production-кодом."""
    digest = hashlib.sha256()
    paths = [*Path("app").rglob("*.py"), *Path("app/domain/taxonomy").glob("*.json")]
    paths.extend(path for path in Path("prompts").rglob("*") if path.is_file())
    for path in sorted(paths):
        digest.update(path.as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def inputs() -> tuple[Path, list[list[int]], dict]:
    """Проверяет хеши/порядок всех 111 блоков; ожидаемые реквизиты здесь не возвращаются."""
    matrix = next(Path("examples").glob("*.requisites.expected.json"))
    reference = json.loads(matrix.read_text("utf-8"))
    stem = matrix.name.removesuffix(".requisites.expected.json")
    source, cut = matrix.with_name(stem + ".pdf"), matrix.with_name(stem + "_cut.json")
    groups = json.loads(cut.read_text("utf-8"))["range"]
    groups = [value if isinstance(value, list) else [value] for value in groups]
    assert checksum(source) == reference["source_pdf_sha256"], "SHA-256 исходного PDF не совпал"
    assert checksum(cut) == reference["cut_sha256"], "SHA-256 разметки не совпал"
    with pymupdf.open(source) as pdf:
        assert len(pdf) == reference["page_count"] == 173
    assert len(groups) == reference["document_count"] == len(reference["documents"]) == 111
    assert reference["organization_hint"] is None
    assert sorted(n for group in groups for n in group) == list(range(1, 174))
    assert all(
        item["segment_index"] == index and item["pages"] == group
        for index, (item, group) in enumerate(zip(reference["documents"], groups, strict=True), 1)
    )
    return (
        source,
        groups,
        {
            "source_sha256": checksum(source),
            "cut_sha256": checksum(cut),
            "matrix_sha256": checksum(matrix),
            "production_digest": production_digest(),
        },
    )


@pytest.fixture
def settings(settings, request):
    """Изолирует все файлы в коротком игнорируемом каталоге; секреты API fixture локальны."""
    phase = request.config.getoption("--requisites-phase")
    segments = request.config.getoption("--requisites-segment")
    if phase is None and not segments:
        pytest.skip("Для 173 страниц нужен явный --requisites-phase=baseline/after")
    runtime = Settings()
    root = PACKET_ROOT / ({"baseline": "b", "after": "a"}[phase] if phase else "debug")
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    prefixes = ("docling_", "vlm_", "document_", "worker_", "pair_")
    updates = {
        name: getattr(runtime, name)
        for name in Settings.model_fields
        if name.startswith(prefixes)
        or name in {"shared_vlm_base_url", "shared_vlm_model", "model_attempts"}
    }
    updates.update(data_dir=root / "d")
    return settings.model_copy(update=updates)


async def save_json(path: Path, value) -> None:
    """Сохраняет приватный результат без печати содержимого в pytest/эксплуатационные логи."""
    await asyncio.to_thread(
        path.write_text, json.dumps(value, ensure_ascii=False, indent=2), "utf-8"
    )


def append_feedback(path: Path, value: dict) -> None:
    """Закрывает приватный диагностический файл после каждой законченной записи."""
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(value, ensure_ascii=False) + "\n")


async def test_real_requisites_packet(client, container, request):
    """Применяет неизменный cut через REST, один раз извлекает и сохраняет все экспорты."""
    phase = request.config.getoption("--requisites-phase")
    if request.config.getoption("--requisites-segment"):
        pytest.skip("Выбрана отладка блоков; полный прогон не запускается")
    source, groups, identity = await asyncio.to_thread(inputs)
    root = container.settings.data_dir.parent
    record = root / "run.json"
    state = json.loads(record.read_text("utf-8")) if record.is_file() else identity
    assert all(state.get(key) == value for key, value in identity.items()), (
        "Исходники или production-код изменились; не перезаписывайте сохранённый baseline"
    )
    assert container.settings.docling_api_key.get_secret_value(), "Нужен локальный DOCLING_API_KEY"
    limits = {
        name: getattr(container.settings, name)
        for name in (
            "document_extraction_concurrency",
            "vlm_request_concurrency",
            "worker_concurrency",
            "pair_concurrency",
            "docling_window_concurrency",
            "docling_window_pages",
            "model_attempts",
            "vlm_timeout_seconds",
            "vlm_max_tokens",
            "vlm_window_pages",
            "vlm_overlap_pages",
            "vlm_reconciliation_windows",
        )
    }
    assert state.setdefault("limits", limits) == limits, "Лимиты сохранённого прогона изменились"
    started = perf_counter()
    async with httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        limits=httpx.Limits(max_connections=max(8, container.settings.vlm_request_concurrency + 2)),
    ) as external:
        vision = SharedVision(container.settings, external)
        ocr = DoclingOCR(container.settings, external)
        ocr_times, extraction_times = [], []
        recognize, request_vision = ocr.recognize, vision.request

        async def measured_ocr(pages, emit):
            """Измеряет wall OCR, включая повтор нормализации ориентации."""
            began = perf_counter()
            try:
                return await recognize(pages, emit)
            finally:
                ocr_times.append(perf_counter() - began)

        async def measured_vision(prompt, context, pages, schema, emit):
            """Сохраняет только feedback повторов отдельно от эксплуатационных логов."""
            errors = context.get("validation_errors", [])
            if errors:
                segment = context.get("group", {}).get("document_index")
                if segment is None:
                    segment = context.get("part", {}).get("block_id", "").rsplit(":", 1)[-1]
                feedback = {"segment_index": segment, "task": context.get("task"), "errors": errors}
                await asyncio.to_thread(
                    append_feedback, root / "validation-feedback.jsonl", feedback
                )
            return await request_vision(prompt, context, pages, schema, emit)

        ocr.recognize, vision.request = measured_ocr, measured_vision
        container.analysis = Analyze(
            container.database, container.storage, vision, ocr, container.settings
        )
        extract = container.analysis._extract_documents

        async def measured_extraction(*args):
            """Измеряет wall пула, не складывая пересекающиеся запросы VLM."""
            began = perf_counter()
            try:
                return await extract(*args)
            finally:
                extraction_times.append(perf_counter() - began)

        container.analysis._extract_documents = measured_extraction
        if "job_id" not in state:
            response = await client.post(
                "/api/v1/uploads",
                headers=KEY,
                files={
                    "files": (
                        source.name,
                        await asyncio.to_thread(source.read_bytes),
                        "application/pdf",
                    )
                },
                data={"auto_split": "false", "skip_segmentation": "true"},
            )
            assert response.status_code == 202, response.status_code
            state["job_id"] = response.json()["job_id"]
            await save_json(record, state)
        identifier = state["job_id"]
        await container.database.recover()
        job = await container.database.get(identifier)
        while job.status == "running":
            await asyncio.sleep(1)
            await container.database.recover()
            job = await container.database.get(identifier)
        if not job.preview_complete:
            await process(container, identifier)
            job = await container.database.get(identifier)
        if job.approved_plan is None:
            plan = await segmentation(client, identifier)
            file_id = job.sources[0].file_id
            response = await client.put(
                f"/api/v1/jobs/{identifier}/segmentation",
                headers=KEY,
                json={
                    "expected_revision": plan["plan_revision"],
                    "documents": [
                        {
                            "client_id": f"doc-{i}",
                            "pages": [{"file_id": file_id, "page_number": n} for n in pages],
                        }
                        for i, pages in enumerate(groups, 1)
                    ],
                },
            )
            assert response.status_code == 200, response.status_code
            await confirm(client, identifier, response.json()["plan_revision"])
        job = await container.database.get(identifier)
        if job.status not in {"completed", "completed_with_warnings", "failed", "cancelled"}:
            await process(container, identifier)
        job = await container.database.get(identifier)
        await save_json(root / "manifest.json", job.manifest)
        state.update(status=job.status, documents=len(job.document_results))
        state.setdefault("seconds", perf_counter() - started)
        state.setdefault("ocr_calls_seconds", ocr_times)
        state.setdefault("extraction_pool_seconds", extraction_times)
        if job.completed_at:
            state["pipeline_seconds"] = (job.completed_at - job.created_at).total_seconds()
        events, cursor = [], 0
        while page := await container.database.events(identifier, cursor):
            events.extend(
                e
                for e in page
                if e["event"]
                in {"vlm_timing", "stage", "ocr_progress", "extraction_progress", "model_retry"}
            )
            cursor = page[-1]["id"]
        await save_json(root / "metrics.json", events)
        prefix = f"/api/v1/jobs/{identifier}"
        for endpoint, filename in (
            ("", "status.json"),
            ("/result", "result.json"),
            ("/extractions", "extractions.json"),
            ("/registry", "registry.json"),
            ("/registry.xlsx", "registry.xlsx"),
            ("/archive", "documents.zip"),
        ):
            response = await client.get(prefix + endpoint, headers=KEY)
            if response.status_code == 200:
                await asyncio.to_thread((root / filename).write_bytes, response.content)
            state[filename + "_http"] = response.status_code
        await save_json(record, state)
        print(
            "requisites_packet",
            json.dumps(
                {
                    "phase": phase,
                    "status": job.status,
                    "completed": len(job.document_results),
                    "seconds": round(state["seconds"], 2),
                    "output": root.as_posix(),
                }
            ),
            flush=True,
        )
        assert job.status in {"completed", "completed_with_warnings"}, (
            f"См. {root}/run.json; status={job.status}; сохранены checkpoints и диагностика"
        )
        assert len(job.document_results) == len(groups)
        assert all(
            state[name + "_http"] == 200
            for name in (
                "result.json",
                "extractions.json",
                "registry.json",
                "registry.xlsx",
                "documents.zip",
            )
        )


def cached_debug_input(root: Path, segments: list[int]) -> tuple[Job, list[FixedGroup], list[dict]]:
    """Читает baseline без изменения БД; копирует только рендеры/OCR выбранных блоков."""
    baseline = PACKET_ROOT / "b"
    state = json.loads((baseline / "run.json").read_text("utf-8"))
    with sqlite3.connect(f"file:{baseline / 'state.sqlite'}?mode=ro", uri=True) as connection:
        raw = connection.execute("select data from jobs where id=?", (state["job_id"],)).fetchone()[
            0
        ]
    job = Job.model_validate_json(raw)
    assert job.approved_plan is not None
    assert segments and len(set(segments)) == len(segments)
    assert all(str(index) in job.document_results for index in segments), (
        "Отладка разрешена только после исходного завершения выбранных блоков"
    )
    groups = [
        FixedGroup(document_index=index, pages=job.approved_plan.documents[index - 1].pages)
        for index in segments
    ]
    refs = {(p.file_id, p.page_number) for group in groups for p in group.pages}
    pages = []
    for page in job.manifest["pages"]:
        if (page["file_id"], page["page_number"]) not in refs:
            continue
        source = Path(page["preview"])
        target = root / page["file_id"] / source.name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for artifact in source.parent.glob(source.stem + "*"):
            if artifact.is_file():
                shutil.copyfile(artifact, target.with_name(artifact.name))
        pages.append({**page, "preview": str(target)})
    return job, groups, pages


async def test_known_requisites_segments(container, request):
    """Отладка конкретных блоков штатными стадиями; эталон и соседние документы не передаются."""
    segments = request.config.getoption("--requisites-segment")
    if not segments:
        pytest.skip("Для отладки нужны явные --requisites-segment=N")
    assert request.config.getoption("--requisites-phase") is None
    root = container.settings.data_dir.parent
    job, groups, pages = await asyncio.to_thread(cached_debug_input, root, segments)
    digest = production_digest()
    image_only = request.config.getoption("--requisites-image-only")
    events = []

    async def emit(kind, data):
        """Не пишет text_delta/промпты в эксплуатационные логи или общую БД baseline."""
        if kind in {"vlm_timing", "model_retry", "document_processing"}:
            events.append({"event": kind, "data": data})

    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as external:
        vision = SharedVision(container.settings, external)
        ocr = DoclingOCR(container.settings, external)
        original = vision.request

        async def diagnostic_request(prompt, context, images, schema, emit):
            """Сохраняет адресные ошибки проверки, без публикации ответа модели."""
            if context.get("validation_errors"):
                await asyncio.to_thread(
                    append_feedback,
                    root / "validation-feedback.jsonl",
                    {
                        "segment_index": current,
                        "task": context.get("task"),
                        "errors": context["validation_errors"],
                    },
                )
            if image_only and context.get("task") == "extract_document":
                context = {
                    **context,
                    "pages": [
                        {
                            key: value
                            for key, value in page.items()
                            if key not in {"ocr", "ocr_full", "ocr_truncated"}
                        }
                        for page in context.get("pages", [])
                    ],
                }
            answer = await original(prompt, context, images, schema, emit)
            if context.get("task") == "read_financial_parties":
                from app.domain.financial_parties import role_witness

                await asyncio.to_thread(
                    append_feedback,
                    root / "party-witness-shape.jsonl",
                    {
                        "segment_index": current,
                        "readings": [
                            {
                                "role": entry.get("role"),
                                "readability": entry.get("readability"),
                                "has_name": bool(entry.get("name")),
                                "has_page": bool(entry.get("source_page")),
                                "has_quote": bool(entry.get("source_quote")),
                                "has_role_witness": role_witness(
                                    entry.get("role"), entry.get("source_quote") or ""
                                ),
                            }
                            for entry in answer.get("readings", [])
                        ],
                    },
                )
            return answer

        vision.request = diagnostic_request
        analysis = Analyze(container.database, container.storage, vision, ocr, container.settings)
        processor = ProcessDocument(container.settings, analysis._validated)
        for group in groups:
            current = group.document_index
            suffix = "-image-only" if image_only else ""
            output = root / f"segment-{current}-{digest[:12]}{suffix}.json"
            if output.exists():
                continue
            refs = {(p.file_id, p.page_number) for p in group.pages}
            selected = [p for p in pages if (p["file_id"], p["page_number"]) in refs]
            selected = [ocr._cached(p) for p in selected]
            assert all(p is not None for p in selected), "Нет валидного OCR checkpoint baseline"
            began = perf_counter()
            facts, processing = await processor.run(job, group, selected, analysis._extract, emit)
            await save_json(
                output,
                {
                    "segment_index": current,
                    "production_digest": digest,
                    "facts": facts.model_dump(mode="json"),
                    "processing": processing.model_dump(),
                    "seconds": perf_counter() - began,
                    "metrics": events,
                },
            )
            events.clear()
            print("requisites_debug", current, processing.status, processing.code, flush=True)


def test_saved_requisites_comparison(request):
    """Повторно сравнивает сохранённые экспорты без обращений к OCR/VLM/API."""
    phase = request.config.getoption("--requisites-phase")
    if phase is None:
        pytest.skip("Нужен явный --requisites-phase=baseline/after и готовые экспорты")
    root = PACKET_ROOT / {"baseline": "b", "after": "a"}[phase]
    _, _, identity = inputs()
    state = json.loads((root / "run.json").read_text("utf-8"))
    assert all(
        state[key] == identity[key] for key in ("source_sha256", "cut_sha256", "matrix_sha256")
    )
    matrix = json.loads(
        next(Path("examples").glob("*.requisites.expected.json")).read_text("utf-8")
    )
    comparison = compare_packet(matrix, root)
    (root / "comparison.json").write_text(
        json.dumps(comparison, ensure_ascii=False, indent=2), "utf-8"
    )
    (root / "measurements.json").write_text(
        json.dumps(measurement_summary(root), ensure_ascii=False, indent=2), "utf-8"
    )
    print("requisites_comparison", phase, json.dumps(comparison["summary"]), flush=True)
    if phase == "after":
        assert comparison["summary"]["failed"] == 0, (
            "См. приватный comparison.json: verified mismatch"
        )
        assert comparison["summary"]["contract_errors"] == 0, (
            "См. приватный comparison.json: контракт"
        )
        assert comparison["summary"]["filename_failed"] == 0, "См. приватный comparison.json: имена"
        assert comparison["summary"]["unrecognized_documents"] == 0, "Есть нераспознанные блоки"


async def test_saved_requisites_downloads(client, container, request):
    """Проверяет все готовые capability PDF без нового анализа и без учётных заголовков."""
    if request.config.getoption("--requisites-phase") is None:
        pytest.skip("Нужен явный --requisites-phase=baseline/after")
    root = container.settings.data_dir.parent
    state = json.loads((root / "run.json").read_text("utf-8"))
    job = await container.database.get(state["job_id"])
    assert job.status in {"completed", "completed_with_warnings"}
    response = await client.get(f"/api/v1/jobs/{job.id}", headers=KEY)
    assert response.status_code == 200
    status = response.json()
    metadata = {a["document_id"]: a for a in status["artifacts"]}
    # Capability живёт меньше сохранённого baseline; обновляем только URLs через обычный GET.
    response = await client.get(f"/api/v1/jobs/{job.id}/result", headers=KEY)
    assert response.status_code == 200
    result = response.json()
    checks = []
    for index, source in enumerate(status["sources"], 1):
        if len(status["sources"]) == 1 and "source_sha256" in state:
            assert source["sha256"] == state["source_sha256"]
        await _download_checks(
            client, checks, f"sources.{index}", source["file_url"], source, source["page_count"]
        )
    for source in result["files"]:
        for document in source["documents"]:
            artifact = metadata[document["document_id"]]
            await _download_checks(
                client,
                checks,
                f"documents.{document['segment_index']}",
                document["attachment_file"]["file_url"],
                artifact,
                len(document["pages"]),
            )
    await save_json(root / "downloads.json", checks)
    assert checks and all(c["status"] == "match" for c in checks), "См. приватный downloads.json"
