# Что мы хотим сделать

Документ фиксирует цели проекта по работе с видео с регистратора **70mai**.

## Основная задача

Автоматизировать путь от SD-карты до удобных для просмотра и хранения видеофайлов на локальном диске.

## Шаг 1 — экспорт с флеш-карты

- Считывать видео с SD-карты регистратора (типичный путь: `/Volumes/Untitled` или аналог).
- Копировать файлы в локальный каталог проекта (`video/`), не трогая оригиналы на карте.
- Учитывать структуру папок 70mai:
  - `Normal/` — непрерывная запись
  - `Event/` — события
  - `Parking/` — парковочный режим
  - `Lapse/` — таймлапс
- Внутри каждой категории — подпапки `Front/` и `Back` (передняя и задняя камеры).
- Имена файлов содержат дату и время, например: `NO20260425-130119-040747F.MP4`.

## Шаг 2 — сборка видео по 10 минут

Регистратор пишет короткие клипы (~1 минута). Нужно склеивать их в более длинные ролики **~10 минут**.

- Группировать клипы по камере (`Front` / `Back`), категории (`Normal`, `Event` и т.д.) и хронологии.
- Сохранять результат в локальный каталог с понятной структурой и именами.
- Сохранять порядок записи; не смешивать разные камеры в одном файле.

## Открытый вопрос — сжатие

**Пока не решено**, нужно ли перекодировать видео для экономии места.

| Вариант | Плюсы | Минусы |
|---------|-------|--------|
| Без сжатия (копия / concat без перекодирования) | Быстро, без потери качества | Много места на диске |
| Со сжатием (H.264/H.265, CRF и т.п.) | Меньше объём | Дольше, возможна потеря качества |

Решение можно принять позже, когда станет ясен типичный объём сырых файлов и требования к качеству.

## Шаг 3 — публикация 2-cam на YouTube

- **`lib/plan_estimate.py`** — pre-flight: поездки, куски, `publish_plan.md`
- **`lib/compose_2cam_70mai.py`** — Front↑ Back↓ vertical, wall-clock sync
- **`lib/publish_70mai.py`** — trip chunks → compose → YouTube → delete; `--per-trip-upload`, `--upload-only`, `--resume-upload`, `--mark-uploaded`
- **`lib/youtube_upload.py`** — OAuth + resumable upload (256 MB chunks по умолчанию, `--upload-chunk-mb 0` = один PUT, `.upload.json` resume) + playlist + update metadata / comment (`youtube.force-ssl`)
- **`lib/youtube_metadata.py`** — title `70mai | {тип RU} | {начало — конец}`, description/comment со списком клипов; **`scripts/update_youtube_metadata.py`** — backfill уже залитых роликов
- **`lib/youtube_upload_diagnostics.py`** + **`scripts/analyze_youtube_upload.py`** — JSONL diag log + failure analysis
- По умолчанию загрузка **private** (не public/unlisted)

Target chunk: **2 ч по поездкам** (короткие поездки склеиваются; длинная ≥2 ч — solo).

### План публикации Normal (Apr 2026)

| Chunk | Поездки | ~MB | Статус |
|-------|---------|-----|--------|
| 1 | 1–5 | 6074 | upload готовых MP4 (trip 1–2 ✅, 3–5 в процессе) |
| 2 | 6–7 | 403 | compose → upload → delete |
| 5 | 11 | 26 | compose → upload → delete (быстрый хвост) |
| 4 | 9–10 | 6008 | compose → upload → delete |
| 3 | 8 | 7729 | compose → upload → delete (самый долгий) |

**Статус Jul 2026:** Normal **11/11** + Event **1/1** на YouTube ✅ (см. `отчеты/` или `/.70mai/reports/` на SD — `./scripts/generate_card_reports.sh`).

### Следующий этап — Parking

Parking входит в **дефолт autopilot** (`Normal Event Parking`). На карте **~506** клипов — **1 YouTube-видео** (как Event). Если merge ещё не делался:

```bash
./scripts/publish_all_70mai.sh --types Parking          # import + publish
./scripts/publish_all_70mai.sh --types Parking --skip-import   # если PA уже merged
```

Watchdog `./scripts/watch_publish_all_70mai.sh` — **legacy**; для Parking достаточно `./scripts/autopilot.sh` (типы по умолчанию включают Parking).

**Self-healing (Jul 2026):** короткий/stale `PA_` больше не скипается import’ом (tolerance Event/Parking **0.98**; fingerprint `clip_count`/`last_clip`). Autopilot `--repair auto` диагностирует gap до compose, удаляет битый merge и пересобирает; compose fallback = `min(trip, front, back)`. Stage-merge: независимые parts + один final concat; при fail parts сохраняются; после **3× merge short** — интерактивный выбор ignore/retry (маркер `.accept_short`). Битый клип без `moov` (битый `mdat` на карте) → quarantine `*.MP4.bad`, merge без него; история host + SD (`bad_clips.jsonl`); счётчик в дашборде «Сбои».

**Синхронизация Front/Back без drift (Jul 2026):** раньше камеры склеивались независимо, и один пропавший/короткий клип сдвигал всю дорожку до конца (drift до 5–6 мин). Теперь import пишет рядом с merge атомарный timeline-manifest (`<merge>.timeline.json`: ключ клипа, wall-time, длительность, media-offset), а `compose_2cam` строит для каждой камеры дорожку одинаковой длины по общим слотам:
- **Parking/Event** — compressed timeline из union слотов `(timestamp, sequence)` (реальные многомесячные паузы между событиями не вставляются, длина слота = большая из пары);
- **Normal** — wall-clock timeline поездки.
Отсутствующая/короткая камера в слоте заменяется **чёрным видео + тишиной** (`color=black` / `anullsrc`), длина `plan_estimate` для Parking/Event = сумма union-слотов `max(front, back)`. После compose ffprobe сверяет итоговую длительность с целевой; **после upload** — длительность на YouTube (`contentDetails.duration`) vs локальный mp4 (≥98%, иначе upload failed, state не обновляется). `--repair` требует свежий manifest (иначе `manifest_missing` → rebuild); при наличии manifest coverage-gap’ы — предупреждение с black-fill, а не blocker/cap. Legacy-путь (без manifest) сохранён для старых merge. Логика: `lib/clip_timeline.py`.

### Ускорение пайплайна (Jul 2026)

- **Import:** 2 параллельных ffmpeg concat, фоновый прогрев page cache следующего чанка, общий ffprobe-кэш (`.probe_cache.json`) для plan/import/publish. Concat **без** `-probesize 1M` (у 70mai `moov` в конце файла — иначе part схлопывался до ~30s). Перед ffprobe — быстрый walk атомов (`mp4_has_moov_atom`), чтобы не зависать на битом `mdat`.
- **Compose:** hw decode по умолчанию, профиль **`youtube`** в автопилоте (720p/20fps/3 Mbps H.264; `hevc` ~3.5 Mbps если HW есть). Fallback hevc→h264 без раздувания битрейта. Bench: `scripts/bench_hevc_no_lock.sh`, мониторинг: `scripts/monitor_autopilot_perf.py`.
- **Publish:** prep (import→compose→concat `part_NN.mp4`) **∥** фоновая очередь YouTube upload (`publish_all`: worker drain `part_*.mp4`; **import** не ждёт очередь; **compose** пауза при ≥`max_pending_parts` (default **3**, CLI/`70mai_runtime.json`/Dashboard) или `min_free_gb`; sequential: `--no-overlap`); disk guard `--min-free-gb`, `--prune-merged after-upload|after-compose` (merged-файлы удаляются после использования; исходники остаются на SD). Dashboard: панель Upload + snapshot `upload_queue.json`.

### Автопилот (один скрипт, без Cursor)

**`publish_all_70mai.py`** / **`scripts/publish_all_70mai.sh`** — вставил флешку → import → compose → YouTube → delete:

```bash
./scripts/publish_all_70mai.sh --wait
```

- Авто-поиск SD в `/Volumes/Untitled` или любой том с `Normal/Front` + `Normal/Back`
- **Статус загрузки на флешке:** `/.70mai/publish/publish_Normal.state.json` + `sessions/*.upload.json` (resume)
- **OAuth на флешке (по умолчанию):** `/.70mai/auth/` — переносимая авторизация; отключение: `--no-auth-on-sd`
- **Новая флешка:** автопилот сам создаёт `.70mai/` (OAuth с хоста + browser login + пустой state), затем import → compose → upload
- **Инвентарь на флешке:** `/.70mai/import/CARD_SUMMARY.txt` — поездки, даты, статус склейки; переносим между Mac
- При повторном запуске или на **другом Mac** — продолжает с места остановки (`--resume` автоматически)
- Локально — только кэш state и временные MP4 (удаляются после upload)
- Лог: `video/Output/.publish_tmp/publish_all.log` (`tail -f …`)
- **Resume встроен** (state + `sessions/*.upload.json` на SD); рестарт при crash — **`./scripts/autopilot.sh`** (встроенный supervisor). Legacy: `watch_publish_all_70mai.sh`.
- `monitor_compose.sh` — отдельный watchdog только для compose (ffmpeg), не для upload и не внутри autopilot

## Autopilot + веб-Dashboard

**`scripts/autopilot.sh`** — оркестратор с веб-Dashboard на `127.0.0.1`: ждёт флешку и кнопку **Импорт** → import → compose → YouTube → idle. Управление: **Импорт** / **Перезапуск** / Stop / Skip / Repair / Quit. Автозапуска импорта нет. Hot-reload без ручного рестарта: UI/API — in-process по mtime; `autopilot.py` + publish/import/compose — внешний parent перезапускает `--worker` (и продолжает импорт, если он шёл). Резерв диска (`min_free_gb`, default **10 GB**) меняется с веб-Dashboard на лету.

**Лог проблем:** `lib/problem_log.py` сканирует `publish_all.log` / `repair_log.jsonl` / `bad_clips.jsonl` / upload-diag / статус конвейеров → пишет `video/Output/.publish_tmp/problems.jsonl` + `problems_analysis.json`. Autopilot (и dashboard-only) держит **фоновый watcher** (~15 с) — основной источник анализа (`mode=background`); веб/TTY читают кэш, если он свежий (<~30 с), и не сканируют логи на каждый poll. Блок **«Проблемы / узкие места»** отдельно от «Сбои».

**Новая флешка:** wipe старых merge/compose на хосте + сброс «Вся карта»; старт только по **Импорт**.

**Перезапуск:** kill + wipe + сброс статуса; импорт снова только по **Импорт**.

## Что не входит в текущие цели (пока)

- Системный автозапуск Autopilot при boot / `launchd` (процесс нужно держать запущенным: `./scripts/autopilot.sh`).
- Доступ к Dashboard из LAN.

## Backlog — позже

### GPS-телеметрия и миникарта в видео

**Статус: отключено** (`TELEMETRY_ENABLED = False` в `telemetry_overlay.py`). Черновик кода остаётся в репо; `--telemetry` в compose/publish игнорируется.

Наложение данных из `GPSData*.txt` на итоговое 2-cam видео (стиль 70mai RS / dashcam HUD).

**Что хотим на экране:**

| Элемент | Источник | Статус данных |
|---------|----------|---------------|
| Миникарта + хвост маршрута | lat/lon из GPS | ✅ есть в `GPSData*.txt` |
| Скорость (KM/H) | поле скорости в GPS | ✅ есть |
| Компас / направление | heading или bearing между точками | ✅ вычисляется |
| Координаты + время | GPS + wall-clock sync | ✅ есть |
| G-force | поля аксelerometer в GPS или Δspeed | ⚠️ на карте часто нули; fallback — из изменения скорости |
| Рамки машин, стрелки полос (AR) | приложение 70mai | ❌ в сырых файлах нет — только постобработка в приложении |

**Технический план (черновик):**

1. Парсинг `GPSData*.txt` по wall-clock диапазону видео (сканирование в `--scan` уже есть).
2. Рендер HUD-панели: OpenStreetMap-тайлы (кэш `~/.cache/70mai/map_tiles`), Pillow.
3. Наложение через ffmpeg `overlay` в `compose_2cam_70mai.py` — флаг `--telemetry`.
4. Прокинуть `--telemetry` в `publish_70mai.py` для YouTube-роликов.

**Заметки с пробы:**

- GPS покрывает не весь wall-clock диапазон клипов — нужен overlap или предупреждение.
- Рендер overlay + qtrle в filter_complex сильно замедляет encode; оптимизировать (5 Hz HUD, lighter codec).
- Черновик кода: `gps_70mai.py`, `telemetry_overlay.py` (WIP, не в prod-пайплайне).
- **Фиксы (Jul 2026):** авто `--gps-offset`; follow-map z18 + CARTO Voyager; movement-gate для скорости при стоянке; 2% прозрачность панели.

**Отдельно (низкий приоритет):** экспорт GPX/HTML-карты для просмотра треков без видео.

## Ожидаемый результат

1. Скрипт(ы) в `scripts/` для импорта с карты.
2. Скрипт(ы) для склейки клипов в сегменты ~10 минут.
3. Итоговые файлы в `video/Output/` — готовые к просмотру и архивации.
