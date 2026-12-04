# tests/test_upload_limits.py
"""Потоковый HTTP проверяет реальные byte-пределы без большого bytes в памяти клиента."""

import asyncio
import errno
import json

import httpx
import pytest

from app.domain.errors import IntakeError
from app.main import create_app
from tests.support import pdf_bytes

KEY = {"X-API-Key": "e" * 48}
BOUNDARY = "synthetic-upload-boundary"
HEADERS = {
    **KEY,
    "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
    "Idempotency-Key": "upload-deadline-regression",
}


@pytest.fixture
def short_upload_budget(settings):
    """Сокращает сетевой бюджет для тестов до создания ASGI middleware."""
    settings.upload_timeout_seconds = 0.4
    settings.upload_idle_timeout_seconds = 0.25


@pytest.mark.parametrize("endpoint", ["/api/v1/uploads", "/api/v1/jobs"])
@pytest.mark.usefixtures("short_upload_budget")
async def test_received_body_is_not_timed_out_during_save(client, container, monkeypatch, endpoint):
    """Сохранение принятого файла может пережить сетевой бюджет и вернуть 202."""
    ingest = container.storage.ingest

    async def delayed_ingest(*args):
        """Задерживает диск после получения полного multipart."""
        await asyncio.sleep(0.45)
        return await ingest(*args)

    monkeypatch.setattr(container.storage, "ingest", delayed_ingest)
    response = await client.post(endpoint, headers=HEADERS, content=multipart_sizes([4096]))
    assert response.status_code == 202, response.text
    job = await container.database.get(response.json()["job_id"])
    assert job.sources[0].byte_size == 4096


@pytest.mark.usefixtures("short_upload_budget")
async def test_slow_spooling_does_not_consume_network_budget(client, container, monkeypatch):
    """Сохраняет поток, если пауза возникла внутри сервера между двумя частями."""
    reserve_upload = container.storage.reserve_upload
    first_chunk = True

    async def delayed_reserve(count):
        """Задерживает проверку резерва в multipart parser перед следующим чтением."""
        nonlocal first_chunk
        if first_chunk:
            first_chunk = False
            await asyncio.sleep(0.45)
        await reserve_upload(count)

    monkeypatch.setattr(container.storage, "reserve_upload", delayed_reserve)
    response = await client.post(
        "/api/v1/uploads", headers=HEADERS, content=multipart_sizes([4096])
    )
    assert response.status_code == 202, response.text


async def test_timeout_of_storage_is_not_reported_as_upload_read_timeout(container, monkeypatch):
    """Внутренний timeout не превращается в 408 и не вызывает повторную отправку заголовков."""

    async def unavailable(*_args):
        """Подменяет только запись в хранилище после получения тела."""
        raise TimeoutError("synthetic private value")

    monkeypatch.setattr(container.storage, "ingest", unavailable)
    app = create_app(container)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as client,
    ):
        response = await client.post(
            "/api/v1/uploads", headers=HEADERS, content=multipart_sizes([4096])
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "service_unavailable"
    assert "synthetic private value" not in response.text


@pytest.mark.parametrize(("pause", "reason"), [(0.6, "idle"), (0.06, "total")])
@pytest.mark.usefixtures("short_upload_budget")
async def test_upload_read_timeout_releases_partial_files(
    client, container, monkeypatch, caplog, pause, reason
):
    """Остановка потока и слишком долгая передача закрывают spool и допускают повтор."""
    create_spool = container.storage.temporary_upload
    spools = []
    sizes, prefix = [12 * 1024 * 1024], pdf_bytes()

    def track_spool():
        """Фиксирует дескриптор, чтобы проверить закрытие без GC."""
        spool = create_spool()
        spools.append(spool)
        return spool

    async def slow_body():
        """Передаёт начало файла, затем молчит или долго присылает короткие части."""
        parts = multipart_sizes(sizes, prefix=prefix)
        for _ in range(3):
            yield await anext(parts)
        async for chunk in parts:
            await asyncio.sleep(pause)
            yield chunk

    monkeypatch.setattr(container.storage, "temporary_upload", track_spool)
    response = await client.post("/api/v1/uploads", headers=HEADERS, content=slow_body())
    assert response.status_code == 408
    assert response.json()["error"]["code"] == "upload_timeout"
    assert spools and all(spool.closed for spool in spools)
    assert not list(container.storage.root.iterdir())
    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "intake" and '"event": "upload_timeout"' in record.message
    ]
    assert len(events) == 1 and events[0]["reason"] == reason
    assert events[0]["received_bytes"] > 0
    ids = []
    for _ in range(2):
        retry = await client.post(
            "/api/v1/uploads", headers=HEADERS, content=multipart_sizes(sizes, prefix=prefix)
        )
        assert retry.status_code == 202, retry.text
        ids.append(retry.json()["job_id"])
    assert ids[0] == ids[1]
    assert len(list(container.storage.root.iterdir())) == 1


async def multipart_sizes(sizes, *, prefix=None):
    """Передаёт валидный PDF с хвостовым whitespace блоками не более 1 МиБ."""
    prefix = prefix if prefix is not None else pdf_bytes()
    block = b" " * (1024 * 1024)
    for index, size in enumerate(sizes):
        yield (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
            f'filename="test-{index}.pdf"\r\nContent-Type: application/pdf\r\n\r\n'
        ).encode()
        yield prefix
        remaining = size - len(prefix)
        while remaining:
            count = min(remaining, len(block))
            yield block[:count]
            remaining -= count
        yield b"\r\n"
    yield f"--{BOUNDARY}--\r\n".encode()


@pytest.mark.parametrize("extra", [0, 1])
async def test_exact_four_hundred_mib_and_next_byte_through_http(client, container, extra):
    """Реальный parser/ingest принимает 400 МиБ, лишний байт получает 413 ещё до admission."""
    size = 400 * 1024 * 1024 + extra
    response = await client.post(
        "/api/v1/uploads",
        headers={**KEY, "Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
        content=multipart_sizes([size]),
    )
    if extra:
        assert (
            response.status_code == 413 and response.json()["error"]["code"] == "upload_file_limit"
        )
        assert not list(container.storage.root.iterdir())
    else:
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        assert response.json()["sources"][0]["byte_size"] == size
        job = await container.database.get(job_id)
        await container.database.cancel(job.id, job.owner)
        await container.storage.remove(job.id)
        assert not list(container.storage.root.iterdir())


async def test_batch_bytes_fail_independently_and_close_all_spools(client, container):
    """Три допустимых файла вместе превышают 1024 МиБ; частичные spools удаляются."""
    mib = 1024 * 1024
    response = await client.post(
        "/api/v1/uploads",
        headers={**KEY, "Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
        content=multipart_sizes([400 * mib, 400 * mib, 224 * mib + 1]),
    )
    assert response.status_code == 413 and response.json()["error"]["code"] == "upload_batch_limit"
    assert not list(container.storage.root.iterdir())


async def test_low_disk_fails_before_temporary_write(client, container, monkeypatch):
    """Недостаток места возвращает диагностический 507 и не оставляет исходник/spool."""

    def low_disk(additional=0):
        """Моделирует исчерпанный резерв, не заполняя настоящий диск."""
        raise IntakeError("storage_insufficient", "Недостаточно места", 507)

    monkeypatch.setattr(container.storage, "_disk_space", low_disk)
    response = await client.post(
        "/api/v1/uploads",
        headers=KEY,
        files={"files": ("test.pdf", pdf_bytes(), "application/pdf")},
    )
    assert response.status_code == 507
    assert not list(container.storage.root.iterdir())


async def test_real_disk_full_oserror_becomes_safe_error(client, container, monkeypatch):
    """ENOSPC после предварительной проверки не раскрывает filesystem paths клиенту."""

    def full_disk():
        """Моделирует гонку с заполнением диска при создании временного файла."""
        raise OSError(errno.ENOSPC, "synthetic-private-path")

    monkeypatch.setattr(container.storage, "temporary_upload", full_disk)
    response = await client.post(
        "/api/v1/uploads",
        headers=KEY,
        files={"files": ("test.pdf", pdf_bytes(), "application/pdf")},
    )
    assert response.status_code == 507
    assert "synthetic-private-path" not in response.text


@pytest.mark.parametrize("content_type", ["application/json", "multipart/form-data; boundary=fake"])
async def test_plan_body_has_small_limit_independent_of_file_upload(
    client, container, content_type
):
    """Лимит загрузки 1 ГиБ не разрешает гигантский JSON/ложный multipart в mode API."""
    response = await client.patch(
        "/api/v1/jobs/unknown/mode",
        headers={
            **KEY,
            "Content-Type": content_type,
            "Content-Length": str(container.settings.http_json_max_mb * 1024 * 1024 + 1),
        },
        content=b"{}",
    )
    assert response.status_code == 413 and response.json()["error"]["code"] == "upload_limit"


async def test_chunked_json_is_rejected_before_unbounded_body_parsing(client, container):
    """Отсутствие Content-Length не обходит отдельный счётчик JSON body."""

    async def stream():
        """Передаёт немного больше разрешённого JSON без выделения большого payload."""
        block = b" " * (1024 * 1024)
        for _ in range(container.settings.http_json_max_mb + 1):
            yield block

    response = await client.patch(
        "/api/v1/jobs/unknown/mode",
        headers={**KEY, "Content-Type": "application/json"},
        content=stream(),
    )
    assert response.status_code == 413 and response.json()["error"]["code"] == "upload_limit"
