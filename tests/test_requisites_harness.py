# tests/test_requisites_harness.py
"""Синтетическая проверка live-harness: один анализ, все экспорты и повтор без OCR/VLM."""

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.domain.errors import IntakeError
from tests import test_live_requisites_packet as harness
from tests.requisites_comparison import compare_packet
from tests.support import facts, pdf_bytes


def assert_debug_isolation(tmp_path, first, monkeypatch):
    """Изолированная отладка читает снимок SQLite и меняет только собственные копии рендеров."""
    packet_root = tmp_path / "regression"
    baseline = packet_root / "b"
    baseline.mkdir(parents=True)
    with sqlite3.connect(tmp_path / "state.sqlite") as source_db:
        with sqlite3.connect(baseline / "state.sqlite") as target_db:
            source_db.backup(target_db)
    (baseline / "run.json").write_text(json.dumps(first), "utf-8")
    monkeypatch.setattr(harness, "PACKET_ROOT", packet_root)
    database_before = (baseline / "state.sqlite").read_bytes()
    job, groups, pages = harness.cached_debug_input(packet_root / "debug", [2])
    assert [group.document_index for group in groups] == [2]
    assert [page["page_number"] for page in pages] == [2, 3]
    original = Path(job.manifest["pages"][1]["preview"])
    copied = Path(pages[0]["preview"])
    assert copied != original
    original_bytes = original.read_bytes()
    assert copied.read_bytes() == original_bytes
    copied.write_bytes(b"changed only in isolated debug")
    assert original.read_bytes() == original_bytes
    assert (baseline / "state.sqlite").read_bytes() == database_before


@pytest.mark.parametrize("unrecognized", [False, True])
async def test_packet_harness_exports_once_and_reuses_completed_run(
    client, container, request, monkeypatch, tmp_path, unrecognized
):
    """Настоящие API/SQLite/PDF/ZIP/XLSX; внешние OCR/VLM заменены только явными doubles."""
    source = tmp_path / "synthetic.pdf"
    source.write_bytes(pdf_bytes(3))
    monkeypatch.setattr(harness, "inputs", lambda: (source, [[1], [2, 3]], {"sha": "synthetic"}))
    vision, ocr = container.vision, container.analysis.ocr
    if unrecognized:
        raw = facts()
        raw["requisites"]["summary"] = "Синтетическое неподтверждённое описание классификации"
        vision.answers.append(raw)
        original = vision.request

        async def unavailable_extract(prompt, context, pages, schema, emit):
            """Классификация успешна, реквизиты недоступны; описание не становится one_c.comment."""
            if context.get("task") == "extract_document":
                raise IntakeError("model_unavailable", "Синтетический отказ извлечения")
            return await original(prompt, context, pages, schema, emit)

        monkeypatch.setattr(vision, "request", unavailable_extract)
    monkeypatch.setattr(harness, "SharedVision", lambda *args: vision)
    monkeypatch.setattr(harness, "DoclingOCR", lambda *args: ocr)
    container.settings.docling_api_key = type(container.settings.docling_api_key)("synthetic")
    await harness.test_real_requisites_packet(client, container, request)
    calls = len(vision.calls)
    assert calls > 0
    first = json.loads((tmp_path / "run.json").read_text("utf-8"))
    phase_request = SimpleNamespace(config=SimpleNamespace(getoption=lambda _: "baseline"))
    await harness.test_saved_requisites_downloads(client, container, phase_request)
    for name in (
        "result.json",
        "extractions.json",
        "registry.json",
        "registry.xlsx",
        "documents.zip",
        "manifest.json",
        "metrics.json",
        "status.json",
        "downloads.json",
    ):
        assert (tmp_path / name).is_file()
    await harness.test_real_requisites_packet(client, container, request)
    assert len(vision.calls) == calls
    assert json.loads((tmp_path / "run.json").read_text("utf-8")) == first
    matrix = {
        "document_count": 2,
        "organization_hint": None,
        "common_field_inventory": ["requisites.document_number", "requisites.summary"],
        "documents": [
            {
                "segment_index": index,
                "pages": pages,
                "checks": [
                    {
                        "path": "requisites.document_number",
                        "expected": None,
                        "comparison": "document_number",
                        "status": "verified",
                    }
                ],
            }
            for index, pages in ((1, [1]), (2, [2, 3]))
        ],
    }
    report = compare_packet(matrix, tmp_path)
    assert report["summary"]["contract_errors"] == 0, [
        row["path"] for row in report["contracts"] if row["status"] != "match"
    ]
    assert report["summary"]["checked"] == 2
    assert report["summary"]["unrecognized_documents"] == (2 if unrecognized else 0)
    assert report["summary"]["not_checked"] == 2
    assert sum(c["path"] == "one_c.no_organization" for c in report["contracts"]) == 2
    await asyncio.to_thread(assert_debug_isolation, tmp_path, first, monkeypatch)
    detailed = json.loads((tmp_path / "extractions.json").read_text("utf-8"))
    detailed["documents"].reverse()
    detailed["documents"][0]["source_pages"].reverse()
    (tmp_path / "extractions.json").write_text(json.dumps(detailed), "utf-8")
    report = compare_packet(matrix, tmp_path)
    assert any(
        c["path"] == "2.0.segment_order" and c["status"] == "mismatch" for c in report["contracts"]
    )
    assert any(
        c["path"] == "physical_pages" and c["status"] == "mismatch" for c in report["contracts"]
    )
    (tmp_path / "extractions.json").write_text("[]", "utf-8")
    report = compare_packet(matrix, tmp_path)
    assert any(c["path"] == "extractions" for c in report["contracts"])
    assert report["summary"]["unrecognized_documents"] == 2
    monkeypatch.setattr(container.settings, "document_extraction_concurrency", 2)
    with pytest.raises(AssertionError, match="Лимиты сохранённого прогона изменились"):
        await harness.test_real_requisites_packet(client, container, request)
    assert len(vision.calls) == calls
