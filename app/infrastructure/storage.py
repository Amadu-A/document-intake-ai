# app/infrastructure/storage.py
"""Приватное файловое хранилище с ограниченной загрузкой и изолированной конвертацией."""

import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

from app.application.ports import Emit, Upload
from app.domain.errors import IntakeError, LeaseLost
from app.domain.jobs import Job, Source
from app.domain.limits import UploadBudget
from app.domain.segmentation import PageRef
from app.infrastructure.conversion import stop_process, validate_signature


class FileStorage:
    """Каждое задание имеет отдельный каталог, каждый lease — отдельное поколение файлов."""

    def __init__(self, settings) -> None:
        """Фиксирует единственный разрешённый корень; не принимает пути из HTTP/VLM."""
        self.settings = settings
        self.root = settings.data_dir.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._archive_lock = asyncio.Lock()

    def directory(self, job_id: str) -> Path:
        """Разрешает только UUID задания и гарантирует принадлежность пути хранилищу."""
        UUID(job_id)
        path = (self.root / job_id).resolve()
        if path.parent != self.root:
            raise IntakeError("access_denied", "Недопустимый путь", 403)
        return path

    def resolve(self, path: str) -> Path:
        """Проверяет приватный путь из DB manifest перед чтением файла."""
        result = Path(path).resolve()
        if not result.is_relative_to(self.root):
            raise IntakeError("access_denied", "Артефакт вне хранилища", 403)
        return result

    async def ingest(self, job_id: str, uploads: list[Upload]) -> list[Source]:
        """Потоково сохраняет оригиналы, считая размер и хеш без загрузки пачки в память."""
        if not 1 <= len(uploads) <= self.settings.upload_max_files:
            raise IntakeError("upload_limit", "Недопустимое число файлов")
        directory = self.directory(job_id)
        directory.mkdir(mode=0o700)
        budget = UploadBudget(
            self.settings.upload_max_file_mb * 1024 * 1024,
            self.settings.upload_max_mb * 1024 * 1024,
        )
        result = []
        for upload in uploads:
            budget.next_file()
            name = (upload.filename or "document").replace("\\", "/").split("/")[-1]
            if len(name) > 240 or any(ord(c) < 32 for c in name):
                raise IntakeError("invalid_filename", "Недопустимое имя файла")
            suffix = Path(name).suffix.lower()
            file_id = str(uuid4())
            path = directory / (file_id + suffix)
            digest, size = hashlib.sha256(), 0
            with path.open("xb") as stream:
                while chunk := await upload.read(1024 * 1024):
                    budget.consume(len(chunk))
                    size += len(chunk)
                    await asyncio.to_thread(self._disk_space, len(chunk))
                    digest.update(chunk)
                    await asyncio.to_thread(stream.write, chunk)
            mime = await asyncio.to_thread(validate_signature, path, suffix)
            supplied = upload.content_type
            if supplied and supplied not in {mime, "application/octet-stream"}:
                raise IntakeError("invalid_mime", "MIME не соответствует содержимому файла")
            result.append(
                Source(
                    file_id=file_id,
                    file_name=name,
                    mime_type=mime,
                    path=str(path),
                    byte_size=size,
                    sha256=digest.hexdigest(),
                )
            )
        return result

    def _disk_space(self, additional: int = 0) -> None:
        """Не расходует резерв файловой системы даже при корректном размере входного документа."""
        reserve = self.settings.storage_min_free_mb * 1024 * 1024
        if shutil.disk_usage(self.root).free < reserve + additional:
            raise IntakeError(
                "storage_insufficient", "Недостаточно свободного места в хранилище", 507
            )

    def temporary_upload(self):
        """Spool больших multipart идёт в private volume, а не в ограниченный RAM /tmp."""
        return tempfile.SpooledTemporaryFile(max_size=1024 * 1024, dir=self.root)

    async def reserve_upload(self, count: int) -> None:
        """Проверяет дисковый резерв до записи очередного multipart chunk."""
        await asyncio.to_thread(self._disk_space, count)

    async def remove(self, job_id: str) -> None:
        """Идемпотентно удаляет только собственный UUID-каталог без перехода по ссылкам."""
        directory = self.directory(job_id)
        if directory.exists():
            await asyncio.to_thread(shutil.rmtree, directory)

    async def _stop_converter(self, process) -> None:
        """После kill дренирует stdout: wait без чтения зависает при заполненном pipe."""
        await stop_process(process)

    async def normalize(self, job: Job, emit: Emit) -> tuple[list[dict], dict]:
        """Запускает конвертер отдельным процессом с deadline и независимым lease-каталогом."""
        directory = self.directory(job.id) / f"attempt-{job.fence}"
        directory.mkdir(mode=0o700, exist_ok=True)
        pages, counts = [], {}
        await asyncio.to_thread(self._disk_space)
        for source_order, source in enumerate(job.sources):
            request = directory / f"{source.file_id}.request.json"
            data = {
                "path": source.path,
                "target": str(directory / source.file_id),
                "settings": {
                    "timeout": self.settings.conversion_timeout_seconds,
                    "max_pages": min(
                        self.settings.upload_max_file_pages,
                        self.settings.upload_max_pages - len(pages),
                    ),
                    "max_pixels": self.settings.image_max_pixels,
                    "render_side": self.settings.render_max_side,
                    "min_free_bytes": self.settings.storage_min_free_mb * 1024 * 1024,
                },
            }
            request.write_text(json.dumps(data), "utf-8")
            process_environment = {
                key: os.environ[key]
                for key in ("PATH", "SystemRoot", "WINDIR")
                if key in os.environ
            }
            process_environment.update({"PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8"})
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "app.infrastructure.conversion",
                str(request),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=sys.platform != "win32",
                env=process_environment,
            )
            try:
                pending = []
                error_code = "corrupt_document"
                async with asyncio.timeout(self.settings.conversion_timeout_seconds + 5):
                    while line := await process.stdout.readline():
                        try:
                            event = json.loads(line)
                        except ValueError:
                            error_code = line.decode(errors="replace").strip()
                            continue
                        if event.get("event") == "source_discovered":
                            count = event["data"]["page_count"]
                            counts[source.file_id] = source.page_count = count
                            await emit(
                                "source_discovered",
                                {"file_id": source.file_id, "page_count": count},
                            )
                        elif event.get("event") == "page_ready":
                            item = {
                                **event["data"],
                                "file_id": source.file_id,
                                "source_order": source_order,
                                "global_position": len(pages) + 1,
                                "source_sha256": source.sha256,
                            }
                            pages.append(item)
                            pending.append(item)
                            if (
                                len(pending) >= 8
                                or len(pages) == 1
                                or item["page_number"] == counts[source.file_id]
                            ):
                                await emit("page_ready", {"pages": pending})
                                pending = []
                    await process.wait()
            except TimeoutError as exc:
                await self._stop_converter(process)
                raise IntakeError(
                    "preview_timeout", "Превышен срок подготовки исходного файла", 503
                ) from exc
            except BaseException:
                await self._stop_converter(process)
                raise
            if process.returncode:
                code = error_code
                allowed = {
                    "password_protected",
                    "page_limit",
                    "file_conversion_failed",
                    "invalid_mime",
                    "upload_limit",
                    "unsupported_file",
                    "storage_insufficient",
                }
                raise IntakeError(
                    code if code in allowed else "corrupt_document",
                    "Исходный документ не удалось безопасно преобразовать",
                )
            if source.file_id not in counts:
                raise IntakeError("corrupt_document", "Конвертер не сообщил реестр страниц")
        manifest = {
            "pages": pages,
            "source_counts": counts,
            "documents": {},
            "preview_complete": True,
        }
        await emit("normalized", manifest)
        return pages, manifest

    async def pdf(
        self,
        job: Job,
        documents: dict[str, list[PageRef]],
        is_active: Callable[[str, int], Awaitable[bool]],
    ) -> dict[str, dict]:
        """Собирает только своё поколение, выдаёт метаданные после проверки всего пакета."""
        root = self.directory(job.id)
        attempt = root / f"attempt-{job.fence}"
        lookup = {(p["file_id"], p["page_number"]): p["pdf"] for p in job.manifest["pages"]}
        angles = job.page_angles()
        sources = {}
        for path in set(lookup.values()):
            source = self.resolve(path)
            if not source.is_relative_to(root):
                raise IntakeError("access_denied", "Источник из другого задания", 403)
            sources[path] = str(source)
        await asyncio.to_thread(attempt.mkdir, mode=0o700, exist_ok=True)
        directory = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="pdf-", dir=attempt))
        artifacts = {}
        try:
            for batch in batched(documents.items(), self.settings.pdf_batch_size):
                if not await is_active(job.id, job.fence):
                    raise LeaseLost()
                items = []
                for index, (_, pages) in enumerate(batch, len(artifacts) + 1):
                    items.append(
                        {
                            "pages": [
                                {
                                    "pdf": sources[lookup[(page.file_id, page.page_number)]],
                                    "page_number": page.page_number,
                                    "ocr_rotation": angles.get((page.file_id, page.page_number), 0),
                                }
                                for page in pages
                            ],
                            "target": str(directory / f"{index}.pdf"),
                        }
                    )
                await self._pdf_batch(directory, items)
                for (identifier, pages), item in zip(batch, items, strict=True):
                    artifacts[identifier] = await asyncio.to_thread(
                        self._pdf_metadata, Path(item["target"]), identifier, pages
                    )
            if not await is_active(job.id, job.fence):
                raise LeaseLost()
            return artifacts
        except BaseException:
            # Каталог создан только этой сборкой. Предыдущие попытки и превью не затрагиваются.
            await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)
            raise

    async def _pdf_batch(self, directory: Path, items: list[dict]) -> None:
        """Запускает один изолированный процесс серии с прежними ограничениями ресурсов."""
        await self.reserve_upload(0)
        request = directory / "request.json"
        payload = {
            "operation": "pdf_pages",
            "documents": items,
            "settings": {
                "timeout": self.settings.conversion_timeout_seconds,
                "max_bytes": self.settings.document_max_mb * 1024 * 1024,
                "min_free_bytes": self.settings.storage_min_free_mb * 1024 * 1024,
            },
        }
        environment = {
            key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR") if key in os.environ
        }
        environment.update({"PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8"})
        process = None
        try:
            await asyncio.to_thread(request.write_text, json.dumps(payload), "utf-8")
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "app.infrastructure.conversion",
                str(request),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=sys.platform != "win32",
                env=environment,
            )
            try:
                async with asyncio.timeout(self.settings.conversion_timeout_seconds):
                    stdout, _ = await process.communicate()
            except TimeoutError as exc:
                await self._stop_converter(process)
                raise IntakeError(
                    "file_conversion_failed", "Истёк срок сборки PDF-комплекта"
                ) from exc
            if process.returncode:
                if stdout.strip() == b"storage_insufficient":
                    raise IntakeError("storage_insufficient", "Недостаточно места для PDF", 507)
                if stdout.strip() == b"upload_file_limit":
                    raise IntakeError(
                        "upload_file_limit", "PDF-комплект превышает допустимый размер", 413
                    )
                raise IntakeError("file_conversion_failed", "Не удалось собрать PDF-комплект")
        except BaseException:
            if process is not None and process.returncode is None:
                await self._stop_converter(process)
            raise
        finally:
            await asyncio.to_thread(request.unlink, missing_ok=True)

    def _pdf_metadata(self, path: Path, document_id: str, pages: list[PageRef]) -> dict:
        """Проверяет реальный размер и потоковый SHA-256, не загружая весь PDF в worker."""
        self._disk_space(0)
        size = path.stat().st_size
        if not size:
            raise IntakeError("file_conversion_failed", "Создан пустой PDF-комплект")
        if size > self.settings.document_max_mb * 1024 * 1024:
            raise IntakeError("upload_file_limit", "PDF-комплект превышает допустимый размер", 413)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return {
            "path": str(path),
            "file_name": f"{document_id}.pdf",
            "mime_type": "application/pdf",
            "byte_size": size,
            "sha256": digest,
            "pages": [p.model_dump() for p in pages],
        }

    async def archive(self, job: Job, documents: list[dict]) -> dict:
        """Кеширует ZIP атомарно; потоки и отмена не оставляют доступного неполного архива."""
        identity = hashlib.sha256(
            json.dumps(
                ["archive-folders-time-v2", [(d["file_name"], d["sha256"]) for d in documents]],
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        directory = self.directory(job.id)
        path = directory / f"archive-{identity}.zip"
        deadline = monotonic() + self.settings.conversion_timeout_seconds

        def build() -> dict:
            """Копирует PDF порциями, проверяет их хеши, TTL и свободное место без RAM-архива."""

            def alive() -> None:
                """Не публикует файлы после TTL и не создаёт удалённый cleanup каталог заново."""
                job.authorize(job.owner)
                if monotonic() >= deadline:
                    raise IntakeError("archive_timeout", "Истёк срок сборки архива", 503)
                if not directory.is_dir():
                    raise IntakeError("artifact_not_found", "Данные пакета уже удалены", 404)

            alive()
            if not path.is_file():
                self._disk_space(sum(d["byte_size"] for d in documents) + 65536 * len(documents))
                temporary = directory / f"archive-{uuid4()}.tmp"
                try:
                    with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_STORED) as archive:
                        for item in documents:
                            source = self.resolve(item["path"])
                            if not source.is_relative_to(directory) or not source.is_file():
                                raise IntakeError(
                                    "artifact_not_found", "PDF-комплект недоступен", 404
                                )
                            digest, size = hashlib.sha256(), 0
                            created = datetime.now(UTC)
                            date_time = (
                                max(1980, min(2107, created.year)),
                                created.month,
                                created.day,
                                created.hour,
                                created.minute,
                                created.second,
                            )
                            info = zipfile.ZipInfo(item["file_name"], date_time=date_time)
                            info.external_attr = 0o600 << 16
                            with (
                                source.open("rb") as stream,
                                archive.open(info, "w", force_zip64=True) as target,
                            ):
                                while chunk := stream.read(256 * 1024):
                                    alive()
                                    self._disk_space(len(chunk))
                                    digest.update(chunk)
                                    size += len(chunk)
                                    target.write(chunk)
                            if size != item["byte_size"] or digest.hexdigest() != item["sha256"]:
                                raise IntakeError(
                                    "artifact_integrity", "Нарушена целостность PDF-комплекта", 409
                                )
                    alive()
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
            alive()
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            return {
                "path": str(path),
                "file_name": "documents.zip",
                "mime_type": "application/zip",
                "byte_size": path.stat().st_size,
                "sha256": digest,
            }

        async with self._archive_lock:
            task = asyncio.create_task(asyncio.to_thread(build))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # Дожидаемся закрытия ZIP/file descriptors до освобождения single-flight lock.
                await asyncio.gather(task, return_exceptions=True)
                raise
