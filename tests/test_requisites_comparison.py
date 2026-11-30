# tests/test_requisites_comparison.py
"""Синтетические проверки строгого частичного эталона и независимой композиции имени."""

import json
from io import BytesIO

import pymupdf
import pytest
from PIL import Image

from tests.requisites_comparison import (
    MISSING,
    check_reference,
    compare_value,
    filename_checks,
    filename_parts,
    measurement_summary,
    pdf_page_fingerprint,
)


@pytest.mark.parametrize(
    "mode,actual,expected,match",
    [
        ("exact", False, 0, False),
        ("exact", None, None, True),
        ("exact", MISSING, None, False),
        ("exact", {"x": False}, {"x": 0}, False),
        ("document_number", "0007/Ab-1", "0007/Ab-1", True),
        ("document_number", "0007/А", "0007/A", False),
        ("document_number", "7", "0007", False),
        ("document_number", "0007/ab", "0007/Ab", False),
        ("document_number", "0007\u00a0 / A", "0007 / A", True),
        ("iso_date", "2031-02-03", "03.02.2031", True),
        ("iso_date", "2031-03-02", "03.02.2031", False),
        ("iso_date", MISSING, None, False),
        (
            "party_name",
            "ООО «Синтетика»",
            'Общество с ограниченной ответственностью "СИНТЕТИКА"',
            True,
        ),
        ("party_name", "ПАО Синтетика", "АО Синтетика", False),
        ("party_name", "ИП Семён Синтетический", "ИП Семен Синтетический", False),
        ("party_name", "ООО Синтетика", "ООО Синтетика Плюс", False),
        ("party_name", "НАО Синтетика", "Непубличное акционерное общество Синтетика", True),
        ("kind_semantic", "Акт", "Акт оказанных услуг", True),
        ("kind_semantic", "Акт", "Акт приёма-передачи товара", False),
        ("kind_semantic", "Счет", "Счёт на оплату", True),
        ("kind_semantic", "УПД", "Счёт-фактура", False),
        ("kind_semantic", "Счёт-фактура", "УПД", False),
        (
            "amount_contains",
            [{"type": "total", "value": "0.10", "currency": "RUB"}],
            {"type": "total", "value": 0.1, "currency": "RUB"},
            True,
        ),
        (
            "amount_contains",
            [{"type": "vat", "value": "10.00", "currency": "RUB"}],
            {"type": "total", "value": "10.00", "currency": "RUB"},
            False,
        ),
        (
            "amount_contains",
            [{"type": "total", "value": "10.01", "currency": "RUB"}],
            {"type": "total", "value": "10.00", "currency": "RUB"},
            False,
        ),
        (
            "amount_contains",
            [{"type": "total", "value": "10.00", "currency": "USD"}],
            {"type": "total", "value": "10.00", "currency": "RUB"},
            False,
        ),
        (
            "related_contains",
            [{"number": "0007/А", "date": "2031-02-03", "type": "Договор"}],
            {"number": "0007/А", "date": None},
            True,
        ),
        (
            "related_contains",
            [{"number": "0007/A", "date": "2031-02-03"}],
            {"number": "0007/А"},
            False,
        ),
        (
            "related_contains",
            [{"number": "7", "date": "2031-02-03"}],
            {"number": "7", "date": "2031-03-02"},
            False,
        ),
        (
            "related_contains",
            [{"number": "7", "date": "2031-02-03", "type": "Договор"}],
            {"number": "7", "type": "Акт"},
            False,
        ),
        (
            "object_subset",
            {"number": "7", "date": "2031-02-03", "kind": "Договор"},
            {"number": "7", "date": "2031-02-03"},
            True,
        ),
    ],
)
def test_comparison_modes_preserve_meaning_and_partial_scope(mode, actual, expected, match):
    """Близкое написание, чужая денежная роль или отсутствующий ключ не становятся PASS."""
    assert compare_value(actual, expected, mode) is match


def test_unknown_mode_and_empty_reference_are_diagnostic_errors():
    """Непроверяемый эталон не может создавать фиктивную пройденную проверку."""
    with pytest.raises(ValueError):
        compare_value("x", "x", "fuzzy")
    with pytest.raises(ValueError):
        compare_value([{"number": "7"}], {"date": None}, "related_contains")


def test_pdf_page_identity_detects_swapped_scans_without_render_or_ocr():
    """Одинаковые команды отрисовки с разными сканами различаются; перенумерация xref допустима."""
    with pymupdf.open() as source, pymupdf.open() as reversed_pdf:
        for color in ("red", "blue"):
            image = BytesIO()
            with Image.new("RGB", (12, 18), color) as scan:
                scan.save(image, format="PNG")
            page = source.new_page()
            page.insert_image(page.rect, stream=image.getvalue())
        expected = [pdf_page_fingerprint(p) for p in source]
        assert expected[0] != expected[1]
        reversed_pdf.insert_pdf(source, from_page=1, to_page=0)
        assert [pdf_page_fingerprint(p) for p in reversed_pdf] == expected[::-1]


@pytest.mark.parametrize("suffix", ["Листова Анна Андреевна, ИП", "Листова Анна Андреевна (ИП)"])
def test_explicit_legal_form_suffix_is_normalized_without_fuzzy(suffix):
    """Одинаковые ФИО и явно указанная ОПФ совпадают при переносе ОПФ после запятой/в скобки."""
    assert compare_value(suffix, "ИП Листова Анна Андреевна", "party_name")
    assert not compare_value(suffix, "ООО Листова Анна Андреевна", "party_name")
    assert not compare_value(suffix, "ИП Листова Анна Андреевнаа", "party_name")
    assert not compare_value(suffix, "Листова Анна Андреевна", "party_name")


def test_review_stays_review_and_missing_null_is_not_verified():
    """Review не превращается в verified, обе JSON-схемы проверяются без удвоения счётчика."""
    reference = {
        "segment_index": 1,
        "pages": [1],
        "checks": [
            {
                "path": "requisites.document_number",
                "expected": "0007/А",
                "comparison": "document_number",
                "status": "review",
            },
            {
                "path": "requisites.document_date",
                "expected": None,
                "comparison": "iso_date",
                "status": "verified",
            },
            {"path": "kind_code", "expected": None, "comparison": "exact", "status": "verified"},
        ],
    }
    rows = check_reference(
        {
            "1.0": {"requisites": {"document_number": "0007/А"}},
            "2.0": {
                "requisites": {"document_number": "0007/А", "document_date": None},
                "kind_code": None,
            },
        },
        reference,
    )
    assert [row["status"] for row in rows] == ["review", "mismatch", "match"]
    assert set(rows[2]["views"]) == {"2.0"}


@pytest.mark.parametrize("proof", ["absent", "image", "ocr", "foreign_page", "other_kind"])
def test_bare_act_equivalence_requires_same_document_image_content(proof):
    """Скалярный синоним без свидетельства содержания не даёт фиктивный PASS JSON или имени."""
    reference = {
        "segment_index": 1,
        "pages": [1],
        "checks": [
            {
                "path": "classification.document_kind",
                "expected": "Акт оказанных услуг",
                "comparison": "kind_semantic",
                "status": "verified",
            }
        ],
    }
    document = {
        "classification": {"document_kind": "Акт"},
        "source_pages": [{"file_id": "source", "page_number": 1}],
        "field_evidence": {"classification.document_kind": []},
    }
    if proof != "absent":
        document["field_evidence"]["classification.document_kind"] = [
            {
                "file_id": "source",
                "page_number": 2 if proof == "foreign_page" else 1,
                "status": "found",
                "source": "ocr" if proof == "ocr" else "image",
                "raw": "Акт выполненных работ" if proof == "other_kind" else "Акт оказанных услуг",
            }
        ]
    expected = "match" if proof == "image" else "mismatch"
    rows = check_reference(
        {"1.0": {"classification": document["classification"]}, "2.0": document}, reference
    )
    assert rows[0]["status"] == expected
    assert filename_checks("Акт.pdf", reference, document)[0]["status"] == expected


@pytest.mark.parametrize(
    "name,number,day,ordinal",
    [
        ("УПД № 0007／А от 03.02.2031.pdf", "0007／А", "2031-02-03", 1),
        ("Акт № 7 от 03.02.2031 (2).pdf", "7", "2031-02-03", 2),
        ("Акт № 7 от 03.02.2031 (10).pdf", "7", "2031-02-03", 10),
        ("Акт от 03.02.2031.pdf", None, "2031-02-03", 1),
        ("Акт № 0007.pdf", "0007", None, 1),
        ("Акт № СЛ № 0007.pdf", "СЛ № 0007", None, 1),
    ],
)
def test_filename_parser_is_independent_of_production(name, number, day, ordinal):
    """Эталонные строки заданы буквально; production formatter здесь не вызывается."""
    actual = filename_parts(name)
    assert (actual["number"], actual["date"], actual["ordinal"]) == (number, day, ordinal)


def test_filename_uses_own_values_and_ignores_unverified_example():
    """Ссылочный номер не заменяет собственный, пример строки и синоним вида не навязываются."""
    reference = {
        "segment_index": 1,
        "expected_pdf_name_example": "НЕ ЭТАЛОН.pdf",
        "checks": [
            {
                "path": "classification.document_kind",
                "status": "verified",
                "expected": "Счёт на оплату",
            },
            {"path": "requisites.document_number", "status": "verified", "expected": "0007/А"},
            {"path": "requisites.document_date", "status": "verified", "expected": "2031-02-03"},
        ],
    }
    assert all(
        c["status"] == "match"
        for c in filename_checks("Счёт № 0007／А от 03.02.2031 (2).pdf", reference)
    )
    assert any(
        c["status"] == "mismatch"
        for c in filename_checks("Счёт № 987 от 03.02.2031.pdf", reference)
    )


def test_measurements_do_not_invent_wall_time_or_missing_tokens(tmp_path):
    """Перекрывающиеся запросы суммируются только как request-time; неизвестные токены — null."""
    (tmp_path / "run.json").write_text(json.dumps({"pipeline_seconds": 3}), "utf-8")
    events = [
        {
            "event": "vlm_timing",
            "data": {
                "stage": "extraction",
                "wait_ms": 100,
                "http_ms": 2000,
                "prompt_tokens": None,
                "completion_tokens": 12,
                "status": "success",
            },
        },
        {
            "event": "vlm_timing",
            "data": {
                "stage": "extraction",
                "wait_ms": 200,
                "http_ms": 2000,
                "prompt_tokens": None,
                "completion_tokens": None,
                "status": "error",
            },
        },
        {"event": "model_retry", "data": {"task": "extract_document", "code": "invalid_json"}},
    ]
    (tmp_path / "metrics.json").write_text(json.dumps(events), "utf-8")
    result = measurement_summary(tmp_path)
    assert result["pipeline_wall_seconds"] == 3
    assert result["ocr_calls_wall_seconds"] is None
    phase = result["vlm"]["extraction"]
    assert phase["http_ms_sum"] == 4000
    assert phase["wait_ms_sum"] == 300
    assert phase["errors"] == 1
    assert "prompt_tokens_sum" not in phase
    assert phase["completion_tokens_samples"] == 1
    assert result["retries"] == [{"task": "extract_document", "code": "invalid_json", "count": 1}]


@pytest.mark.parametrize("stage_key,time_key", [("stage", "observed_at"), ("work_stage", "time")])
def test_measurements_support_baseline_and_after_observer_formats(tmp_path, stage_key, time_key):
    """Разные форматы безопасного наблюдателя не требуют повторного анализа документов."""
    (tmp_path / "run.json").write_text("{}", "utf-8")
    (tmp_path / "metrics.json").write_text("[]", "utf-8")
    rows = [
        {"status": "running", stage_key: "extraction_vlm", time_key: "2031-01-01T00:00:00+00:00"},
        {
            "status": "completed_with_warnings",
            stage_key: "extraction_vlm",
            time_key: "2031-01-01T00:02:00+00:00",
        },
    ]
    (tmp_path / "stage-observations.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows), "utf-8"
    )
    result = measurement_summary(tmp_path)
    assert result["extraction_observed_interval_seconds"] == 120
    assert result["extraction_pool_wall_seconds"] is None
