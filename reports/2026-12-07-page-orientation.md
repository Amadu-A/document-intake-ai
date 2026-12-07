<!-- reports/2026-12-07-page-orientation.md -->
# Ориентация страниц при обработке и скачивании

Поворот одной страницы в просмотрщике или группы в ленте сохраняется командой
`PATCH /api/v1/jobs/{id}/segmentation/rotations`. Сервер принимает угол
по часовой стрелке относительно исходного превью и редакцию пакета. Угол
привязан к физическому адресу листа, поэтому перенос между диапазонами
сохраняет ориентацию именно этого листа. Shift выбирает интервал, Ctrl/Cmd
выбирает отдельные страницы.

Распознавание учитывает поворот до отправки страниц в Docling и VLM. Если
оператор задал угол явно, классификатор может по-прежнему предложить
корректировку, но для этой страницы используется угол оператора. Углы входят
в подтверждённый снимок и учитываются при восстановлении checkpoints.
Отдельный PDF и его копия в ZIP имеют одинаковое содержимое и ориентацию.
Оригинал доступен байт в байт через ссылку «Исходный файл ↓».

Углы можно изменить до запуска или при проверке границ. После блокировки
плана действуют утверждённые углы. Для ранее выгруженных пакетов нужно
загрузить оригинал и выставить повороты перед новым запуском. Старые углы,
которые хранились в браузере, можно выставить заново в редактируемом пакете.

## Проверки

- 30 проверок API, адаптеров OCR/VLM, OpenAPI, конвертации и порядка PDF.
  В синтетическом пакете есть две страницы с одинаковым физическим номером
  из разных исходников, нативный поворот PDF, исключённый лист и явный 0°.
  Проверены вход обоих адаптеров, визуальная ориентация PDF, совпадение
  PDF внутри ZIP с отдельным скачиванием и байты оригиналов.
- 5 сценариев Chromium для группового и одиночного поворота, переноса,
  перезагрузки, утверждения и скачивания архива. У заказанного архива
  проверены содержимое, порядок и ориентация страниц.
- На синтетическом PDF лист с нативным углом 270° и добавочным поворотом
  90° вышел вертикальным в OCR-окне и в выгруженном комплекте. Растровые
  изображения просмотрены, байты исходника совпали.
- В одноразовой PostgreSQL 16.15 проверены обе очередности гонки между
  поворотом и утверждением одной ревизии. Зафиксированная команда победила,
  вторая получила 409. Утверждённый снимок совпал с принятой редакцией.
- Windows с Chromium — 751 тест пройден, 26 пропущено.
  Ruff и проверка формата прошли.
- Linux с Chromium в изолированном контейнере — 745 тестов пройдено,
  32 пропущено. В набор вошли публичные примеры. Реальные shared Docling и
  VLM в этих прогонах заменены контрактными ответами.

## Ручная проверка

Откройте пакет с боковой страницей. Поверните её или группу и дождитесь
сохранения редакции. Проверьте угол в ленте и большом превью, в том числе
после обновления вкладки. Нажмите «Разрезать и скачать» и сравните угол
в PDF из архива с превью. Через «Исходный файл ↓» можно проверить
первоначальную ориентацию.

## Команды проверки и развёртывания

Windows

```powershell
.\ops\check-quality.ps1 -Browser
git diff --check
git add -- AGENTS.md README.md `
  app/application/analysis.py app/application/boundaries.py app/application/exports.py app/application/ports.py `
  app/domain/boundaries.py app/domain/document_processing.py app/domain/jobs.py app/domain/segmentation.py `
  app/infrastructure/boundary_transactions.py app/infrastructure/conversion.py app/infrastructure/storage.py `
  app/presentation/http/contracts.py app/presentation/http/routes.py `
  app/web/static/js/features/boundaries.js app/web/static/js/features/viewer.js app/web/templates/components/boundaries.html `
  docs/API.md docs/API_1C_document_intake.md docs/architecture.md docs/openapi.json `
  tests/test_page_order_browser.py tests/test_page_rotations_api.py reports/2026-12-07-page-orientation.md
git commit -m "Persist page rotation through processing and export"
git push origin main
```

Сервер

```bash
cd ~/projects/document-intake-ai
git pull --ff-only
bash scripts/test.sh --browser
bash scripts/up.sh
curl --fail http://127.0.0.1:8084/health/ready
```
