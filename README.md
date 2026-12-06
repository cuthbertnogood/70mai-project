# 70mai — SD → YouTube

Автопилот: карта 70mai → склейка → 2-cam MP4 → YouTube. **Последовательно** по каждому ~2h ролику: import (copy+merge) → compose → upload → следующий ролик.

Детали, OAuth, тюнинг: [детальное_описание.md](детальное_описание.md) · цели: [GOALS.md](GOALS.md).

## Запуск

Все команды — из каталога проекта:

```bash
cd /Users/cuthbert/work/cursor/70mai_project

# Один раз: venv + OAuth (~/.config/70mai/youtube_credentials.json; первый upload — вход в браузере)
./scripts/setup-venv.sh

# Рекомендуется: Autopilot + веб-Dashboard (откроется http://127.0.0.1:8787/)
# По умолчанию держит Mac awake (pmset+caffeinate); крышка только на AC.
./scripts/autopilot.sh

# Без отключения сна / без открытия браузера
AUTOPILOT_AWAKE=0 ./scripts/autopilot.sh
./scripts/autopilot.sh --no-browser

# Аргументы publish_all после --
./scripts/autopilot.sh -- --skip-import
./scripts/autopilot.sh -- --types Parking
./scripts/autopilot.sh -- --profile youtube --min-free-gb 10

# Только UI на другом порту (конвейер не трогает; обычно не нужно —
# правки lib/autopilot_web.py и соседних модулей hot-reload сам):
./scripts/autopilot.sh --dashboard-only --no-browser --port 8788

# Не убивать процессы прошлого прогона при старте (по умолчанию убиваем)
./scripts/autopilot.sh --no-takeover

# Только терминал, без веба (ждать SD: --wait)
./scripts/publish_all_70mai.sh --wait

# Карта уже вставлена, без ожидания
./scripts/publish_all_70mai.sh

# Перезапуск, если lock занят другим процессом
./scripts/publish_all_70mai.sh --force-restart --wait

# План без работы / только Parking / merge уже на диске
./scripts/publish_all_70mai.sh --dry-run
./scripts/publish_all_70mai.sh --types Parking
./scripts/publish_all_70mai.sh --types Parking --skip-import

# Лог и TTY-статус (второй терминал, только просмотр)
tail -f video/Output/.publish_tmp/publish_all.log
./scripts/autopilot_dashboard.sh
```

**Веб-Dashboard** (`127.0.0.1:8787`): порядок сверху вниз — **кнопки** (Импорт / Stop / Skip / …) и бейдж **флешка: новая|известная**, конвейер **«Сейчас»**, блок **Compose** (прогресс-бар %, скорость, ETA, позиция encode, слоты / black fill / attempt из лога, pid ffmpeg + **карта**: исходники merged Front/Back окна поездки — по playhead encode: сейчас / готово / очередь — и итог `trip_*.mp4`; idle — «ожидание encode» + та же карта), блок **Upload · YouTube** (% · MB/s · ETA, title / privacy / quota / resume; после 100% — строка **Сейчас** с причиной ожидания: YouTube processing / duration или prep ждёт слот очереди; **ghost upload@100%** после завершения PUT сам сбрасывается в `done`/import на следующем poll — панель не залипает на прошлом ролике; **диаграмма процесса** очередь → OAuth → PUT → YouTube; **карта** всех `part_NN.mp4` в очереди на SSD — жёлтая рамка = текущий upload; idle — список part на диске или «прерван @ N%»), затем **«Вся карта»**, **карта файлов** (SD + HDD; квадратики **в работе** — жёлтая рамка, обновление ~1 с), затем таблицы прогона и SD. Слева — прогон (Import / Compose / Upload); над блоком **«Сбои»** — **«Сейчас (лог)»** (свежие строки copy/merge/encode/upload из сырых логов); ниже — **«Проблемы / узкие места»** (отдельный `problems.jsonl`: ошибки, bad clips, repair, stalls, текущий bottleneck + краткий анализ); **справа — таблица SD** (поездки, длительность, место на карте). Строки таблицы SD подсвечены по состоянию импорта: зелёный — **загружено** на YouTube, голубой — **импортировано** (merge реально есть на SSD; один только SD-ledger после wipe/restart не считается), жёлтый — **в плане** / **частично**, серый — **не импортировано**. Карта файлов: **два столбца** — слева SD, справа HDD (merge + compose/YouTube `trip_*.mp4`); счётчики + рамка «в работе». В пайплайне **«Сейчас»** — скорость и ETA. `GET /api/filemap` (~15 с) + `processing` в `/api/status` (~1 с). **Без ручного рестарта `./scripts/autopilot.sh`:**
- UI/API дашборда (`autopilot_web`, `sd_table`, `file_map`, `dashboard*`, `problem_log`, …) — in-process по mtime на следующем `/` или `/api/*` (`[dashboard] hot-reload: …`).
- Супервизор/конвейер (`autopilot.py`, `publish_*`, `import_70mai`, compose, youtube_*, …) — внешний parent сам перезапускает `--worker`; если шёл импорт — продолжает сам (`[autopilot] файл изменён …`). Отключить: `--no-hot-reload`.

Нужны: Mac, Python 3.10+, ffmpeg, SD-карта 70mai (обычно `/Volumes/Untitled`).

---

## Основные скрипты (только эти)

Все команды — из каталога проекта (см. **Запуск** в начале файла).

```bash
cd /Users/cuthbert/work/cursor/70mai_project
```

| Скрипт | Зачем |
|--------|--------|
| `./scripts/autopilot.sh` | **Autopilot** — import → compose → YouTube + веб-Dashboard (`127.0.0.1:8787`) |
| `./scripts/publish_all_70mai.sh` | Тот же пайплайн в терминале (CLI, без веба) |
| `./scripts/autopilot_dashboard.sh` | Живой статус (второй терминал) |
| `./scripts/generate_card_reports.sh` | Отчёт по карте (MD/CSV) |
| `./scripts/run-tests.sh` | Unit-тесты (`tests/`) |
| `./scripts/smoke-test.sh` | **Smoke после правок** — тесты + синтаксис скриптов + `--help` CLI |
| `./scripts/bench_1h_run.sh` | **Тест ~1h** с SD: import → compose → private YouTube + `timing.jsonl` |
| `./scripts/bench_1h_dashboard.sh` | Дашборд для 1h-bench (те же пути, что у run) |
| `./scripts/bench_hevc_no_lock.sh` | Bench compose+upload hevc **без lock** (параллельно с автопилотом) |
| `./scripts/monitor_autopilot_perf.py` | Снимки метрик в `perf_monitor.jsonl` (copy/merge/encode/upload) |
| `python3 scripts/analyze_host_perf.py` | Разбор `perf_trace.jsonl`: этапы, CPU, RAM и диск |
| `./run scripts/update_youtube_metadata.py` | Обновить title/description/comment у уже залитых роликов |

Python — в `lib/`, тесты — в `tests/`. Вручную: `./run publish_70mai.py …`.

### Bench 1h (узкие места)

Тайминг по фазам → `video/Output/.publish_tmp/bench_1h/{timing.jsonl,summary.md,bench.log}`.

```bash
# terminal 1
./scripts/bench_1h_dashboard.sh
# terminal 2
./scripts/bench_1h_run.sh
# plan only
./scripts/bench_1h_run.sh --dry-run
# fixed window
./scripts/bench_1h_run.sh --from "2026-07-18 11:12" --to "2026-07-18 12:12"
```

По умолчанию: Normal Front+Back, первая сессия ≥60 мин на карте, profile `balanced` (bench), YouTube **`unlisted`** (нужно для комментария со списком клипов; `private` блокирует API). Автопилот: profile **`youtube`** + privacy **`unlisted`** в `70mai_runtime.json` (720p/20fps/3 Mbps H.264 — быстрый upload; `hevc` если HW доступен).

**Мониторинг узких мест:**

```bash
# terminal 1 — live snapshots каждые 30s
./scripts/monitor_autopilot_perf.py

# terminal 2 — отчёт balanced vs hevc + live stats
python3 анализ/generate_bottleneck_report.py
python3 анализ/analyze_performance.py   # исторический отчёт по publish_all.log
```

Артефакты: `video/Output/.publish_tmp/perf_monitor.jsonl`, `анализ/bottleneck_report.md`.

### Профиль ресурсов хоста

Autopilot автоматически пишет `video/Output/.publish_tmp/perf_trace.jsonl`.
В trace есть wall time каждого Import/Compose/Upload и снимки каждые 10 секунд:
CPU дерева процесса, RSS, load average и свободное место на диске.

После тестового прогона:

```bash
python3 scripts/analyze_host_perf.py -o анализ/host_perf_report.md
```

Не удаляй `perf_trace.jsonl` до анализа: по нему подбираются профиль encode,
число merge workers, параллелизм compose/upload и upload chunk size.

---

## Autopilot (веб-Dashboard)

Подробные команды — в **Запуск** в начале README.

- **Takeover при старте** — новый запуск всегда побеждает: перед стартом autopilot гасит прежние `autopilot.py`, `publish_all_70mai.py` и их воркеры (`import_70mai.py`, `publish_70mai.py`, ffmpeg по `video/Output`) и снимает `autopilot.lock`. Это лечит случай, когда супервизор убит из консоли, а осиротевший конвейер держит лок — иначе новый запуск бесконечно крутил бы «сбой exit 1, рестарт через 60s». Конвейер запускается с `--force-restart`, поэтому каждый авторестарт тоже забирает остатки прошлого. Отключить: `--no-takeover`; `--dashboard-only` не трогает процессы никогда. CLI (`./scripts/publish_all_70mai.sh`) поведение не менял — там по-прежнему вопрос в терминале или явный `--force-restart`.
- **Импорт только по кнопке** — Autopilot сам **не** стартует конвейер (ни при старте, ни при появлении флешки). Вставил карту → смотри бейдж → жми **Импорт**.
- **Новая флешка → wipe, без автозапуска** — при появлении неизвестной карты очищаются старые merge/compose в `video/Output/` и сбрасывается «Вся карта»; дальше ждём кнопку **Импорт**.
- **Кнопка «Импорт»** — старт прогона при вставленной карте (`waiting_card` / `done` / `stopped` / `error`). `POST /api/control` `{ "action": "start" }`.
- **Кнопка «Перезапуск»** — убить конвейер, удалить скачанные merge/compose, сбросить статус/«Вся карта»; **импорт не стартует** — снова жми **Импорт**. `POST /api/control` `{ "action": "restart" }`.
- **Цвет строк SD** — состояние импорта поездки. Источник: merge-леджер карты (`.70mai/import/import_*.state.json` + `merge_outputs` в `card_inventory.json`), поэтому статус переживает prune merged с SSD. Normal: поездка «импортирована», если все merge-файлы, попадающие в её окно, в статусе `merged`/`skipped`. Event/Parking: по мега-merge (>1 клипа) на каждую камеру — одиночные stale-записи не учитываются. Если леджера нет, используется покрытие merged-файлов в `video/Output/` (≥98%). YouTube-ссылка в инвентаре перекрывает статус на «загружено».
- **Карта файлов (внизу страницы)** — пофайловая матрица исходных клипов на SD. Каждый блок = один `*.MP4` на карте; сетки отдельно по типу записи и камере (Front/Back), слева направо по времени. Цвета (приоритет сверху вниз): красный — `bad_clips.jsonl` или failed merge; **зелёный — залит на YouTube** (`clip_youtube` / trips в `card_inventory.json`, `publish_*.state.json` + план, или `Dashboard.rows` со статусом done); оранжевый — trip уже в compose/upload/done; голубой — клип в `*.timeline.json` или merge `merged`/`skipped` **и** merge-файл реально есть на SSD (stale ledger без файла → не «merged»; при активном import окно ролла сбрасывается в «в плане»); жёлтый — клип в окне трипа из `autopilot_plan.json`; серый — только на карте. Ниже — **файлы на хосте (HDD)**: счётчики «скопировано с флешки» (клипы в статусе merged/composed/uploaded / всего на карте), «смержено на диске» (число merge-MP4 в `video/Output/` + покрытые клипы) и **YouTube** (готовые ролики / всего по плану); плюс матрица текущих merge-файлов на SSD с теми же цветами. Конвейер **«Вся карта»** сразу показывает live copy/merge, когда import идёт. API: `GET /api/filemap` (поле `host`, кэш 45 с на сервере, опрос в браузере 15 с; при смене import-шага filemap пересобирается). Код: `lib/autopilot_file_map.py`, рендер — `lib/autopilot_web.py`.
- **Профилировать хост** — безопасный локальный compose-тест и hardware-метрики; upload, SD и publish state не затрагиваются.
- Результат сохраняется в `video/Output/.publish_tmp/autopilot_diagnostics.json`.
- Полный compose-тест выполняется только при наличии локальных ScreenRecording и merged Front/Back; иначе Dashboard показывает hardware-информацию и сообщает, что нужен тестовый набор.

---

## Smoke-тесты после правок

После изменений в `lib/`, `scripts/` или `tests/` прогоняй smoke **до** запуска автопилота на карте:

```bash
cd /Users/cuthbert/work/cursor/70mai_project
./scripts/smoke-test.sh
```

Что проверяется:

| Шаг | Что |
|-----|-----|
| `bash -n` | Синтаксис `./run`, `publish_all_70mai.sh`, `autopilot_dashboard.sh`, … |
| `tests/` | Все unit-тесты (`unittest discover`) |
| `tests/test_smoke.py` | Импорт ключевых модулей, API `Dashboard` (`start`, `render`, …), `--help` у CLI |

Только smoke-модуль (быстрее):

```bash
./scripts/smoke-test.sh tests.test_smoke
```

Только unit-тесты без bash-проверок:

```bash
./scripts/run-tests.sh
```

**Если smoke падает** — чини код/скрипты и прогоняй снова, пока не будет `Smoke OK`. Типичные поломки после рефакторинга: метод класса оказался вне `@dataclass`, сломан `PYTHONPATH`, `--help` падает на импорте.

---

## Как запускать (TTY-дашборд)

Команды запуска — в **Запуск** в начале README. Ниже — подсказки по экрану TTY-дашборда (`./scripts/autopilot_dashboard.sh`):

- **prefetch** — import следующего окна ∥ upload текущего (`[prefetch] …` в логе)
- шапка YouTube M/N = ~2h **ролики** (не поездки); в таблице `рM/N` — тот же счётчик
- compose tmp: `.publish_tmp/{Normal|Event|Parking}/chunk_NN/trip_NN.mp4`
- блок «Локальные файлы» — один путь; над «Сбои» — **«Сейчас (лог)»** (свежий прогресс из `publish_all.log` / encode); под «Сбои» — всегда видимый блок **«Проблемы / узкие места»** (`problems.jsonl`; **фоновый** watcher Autopilot ~15 с пишет анализ, UI читает кэш если свежий; сортировка по времени события)
- Parking: после 3× short — [i]gnore/[r]etry
- битый клип на SD → **удаление** (история в `bad_clips.jsonl`); legacy `*.MP4.bad` чистятся при старте
- compose % в шапке — **по ролику** (chunk), не сбрасывается на следующей поездке
- таблица прогона: `compose` только у **активной** поездки; готовые без YouTube — `composed` / «собрано»; в панели Compose **итог** — один `trip_NN.mp4` текущего encode (не все файлы чанка)
- Front+Back ≥98%; блок «процессы» — pid, uptime, merge_stage
- правки экрана — `lib/autopilot_dashboard_view.py` (автоперезагрузка)

### Этапы в дашборде (конвейер)

Один **ролик** (~2h, `рM/N`): import → compose → concat → **upload ∥ import следующего** → следующий ролик (compose/upload текущего).

| Этап | Что делает | Когда «► активно» |
|------|------------|-------------------|
| **copy** | Копирование минутных `.MP4` с флешки на SSD | `import_70mai` для текущего chunk |
| **merge** | Concat ~10‑мин `NO_*.mp4` Front/Back на SSD | После copy в том же import-окне |
| **compose** | 2‑cam vertical **trip** MP4 из merged + black/silence sync | `publish_70mai` / ffmpeg encode (по каждой поездке в ролике) |
| **concat** | Склейка `trip_01…N.mp4` → один `part_NN.mp4` ролика | После всех trip encode; в логе `Concat N trip(s) → …` (1 trip = copy) |
| **upload** | Resumable PUT на YouTube | После concat, до `upload OK` в state |

**Маркеры:** `► активно` · `✓ готово` · `· ждёт`. На каждой карточке — **файлы: вход N · размер → выход M · размер** (план шага + суммарный объём). Клипы/merge — сумма с карты; compose/concat/upload — оценка `~37.5 MB/мин` (balanced) или факт с диска, если больше. **«Сейчас»** — один ролик (`прошло`). **«Вся карта»** — **накопительный итог** после каждого завершённого цикла «Сейчас» (`итого` / `осталось`): клипы (copy/merge), trip (compose), ролики (concat/upload). Счётчики живут в статусах filemap + plan/YouTube и **не сбрасываются** после prune merge/compose с диска.

Для «Сейчас» число merge берётся из карты compose (если уже есть), иначе оценка `ceil(длительность/10 мин)×2` камеры; Event/Parking — 2 merge (Front+Back). На «Вся карта» план merge ≈ `ceil(клипы_Front+Back / 10)`.

**Шапка:** `YouTube 0/6 (0/18 поездок)` — 6 роликов на выгрузку, 18 строк-поездок в плане; `todo:6р` — роликов осталось. В таблице `р1/6` = ролик 1 из 6 (не «клип 1 из 18»).

**prefetch:** после compose текущего ролика (merges уже prune) — copy/merge **следующего** окна ∥ YouTube upload; в логе `[prefetch] import chunk N ∥ upload chunk M`.

По умолчанию типы: **Normal Event Parking**.

**Parking / Event = один ролик:** все клипы типа за месяцы склеиваются в **один** 2-cam ролик (~длительность суммы клипов, часто ~2 ч), не «окно поездки по wall-clock». В логе merge `… final (30s)` / `1m 30s` — это **heartbeat прогресса** final concat, не длина файла.

**Синхронизация камер (Normal, Event, Parking):** import пишет рядом с **каждым** merge timeline-manifest (`<merge>.timeline.json`); compose **всегда** выравнивает Front/Back по общим слотам (Event/Parking — slot, Normal — wall-clock внутри окна поездки) и заменяет пропавшую/короткую камеру чёрным + тишиной. Compose берёт только клипы **окна текущей поездки** (Normal); Event/Parking — все слоты манифеста. Без manifest compose не стартует — нужен re-import. Имена merge хранят end как `%H%M%S` без даты: при пересечении полуночи `parse_merged_file` / Event-аналог делают `end += 1 day` (иначе prune/compose видят `end < start`). Логи: `Slots/Black fill`, `Window clips`, `[sync] output duration`. Подробнее — [GOALS.md](GOALS.md).

**YouTube — название и клипы:** при upload title = `70mai | {тип} | {начало} — {конец}` (тип: *простые записи* / *запись события* / *запись парковки*). В **описании и комментарии** — цельные диапазоны wall-clock: подряд идущие клипы без паузы схлопываются в одну строку; разрыв >2 с → новый диапазон. У каждой строки — таймкод/ссылка на **начало этого куска в ролике** (`0:00 …` при upload; после update с `video_id` — `https://youtu.be/ID?t=N`). Normal: короткие дыры ≤ session-gap считаются black-fill в таймкоде; Event/Parking — packed slots. Комментарий обрезается до ~7000 символов с пометкой «… и ещё N диапазонов». Комментарий через API работает только при **`unlisted` или `public`** (`private` → 403). Default autopilot: `privacy: unlisted` в `70mai_runtime.json`. OAuth после обновления кода: удалить token и войти снова (нужен scope для comment + update). Уже залитое видео:

```bash
./run scripts/update_youtube_metadata.py --types Parking
./run scripts/update_youtube_metadata.py --video-id VIDEO_ID --record-type Parking --apply
```

---

## Полезные параметры автопилота

| Флаг | Default | Смысл |
|------|---------|--------|
| `--wait` | off | Ждать SD |
| `--force-restart` / `--restart` | off | Убить предыдущий автопилот и взять lock. **Не** жать mid-import (`[copy]`) / mid-upload (`Upload part_`) — потеряешь resumable progress |
| `--types …` | Normal Event Parking | Что заливать |
| `--profile` | `youtube` | `balanced` / `draft` / `quality` / `hevc` / `youtube` (default в `70mai_runtime.json`) |
| `--privacy` | `unlisted` | YouTube privacy: `unlisted` (default, комментарии OK) / `private` / `public` |
| `--chunk-minutes` | `120` | Длина ролика (~мин) |
| `--min-free-gb` | `10` | Резерв на SSD (также поле **Резерв GB** в веб-Dashboard, без рестарта). **import/copy** — ждёт, пока merge освободит stage; **compose** — wait/prune/retry. CLI `--min-free-gb` фиксирует значение до конца процесса |
| `--max-pending-parts` | `3` | Макс. незалитых `part_NN.mp4` на диске (`70mai_runtime.json` / поле **Part** в Dashboard). **import/copy** следующего окна идёт сразу; **compose** ждёт свободный слот (+ `min_free_gb`). CLI фиксирует до конца процесса |
| `--prune-merged` | `after-compose` | Удалять 10‑мин склейки: `after-compose` / `after-upload` / `off`. После полной заливки автопилот ещё раз чистит merges + `.merge_stage` + compose tmp |
| `--repair` | `auto` | Чинить короткий Parking/Event merge: `auto` / `diagnose` / `off` |
| `--skip-import` | off | Только compose+upload (merge уже на диске) |
| `--no-overlap` | off | Последовательно compose → upload на каждый chunk (default: **отдельная очередь upload** — `publish_all` заливает готовые `part_NN.mp4` в фоне; import следующего окна ∥ upload; compose пауза при ≥`max_pending_parts` незалитых part или нехватке места) |
| `--no-prefetch-import` | off | Не стартовать import следующего ролика параллельно upload/prep |
| `--dry-run` | off | План без работы |
| `--no-dashboard` | off | Без таблицы в том же терминале (удобно с `autopilot_dashboard.sh`) |
| `--no-hot-reload` | off | Один процесс без внешнего parent (правки publish/import → нужен ручной рестарт) |

Окружение оболочки: `AUTOPILOT_AWAKE=1` (default) — `pmset disablesleep` + `caffeinate` на время прогона (не для `--dashboard-only`); `AUTOPILOT_AWAKE=0` отключает. Legacy watchdog: `WATCH_AWAKE`.

Пример:

```bash
cd /Users/cuthbert/work/cursor/70mai_project
./scripts/autopilot.sh -- --profile youtube --min-free-gb 10
```

**Очистка SSD после успешного upload** (merges / `.merge_stage` / `part_*.mp4`; клипы на SD не трогает):

```bash
./scripts/cleanup_uploaded_70mai.sh --dry-run   # что удалит
./scripts/cleanup_uploaded_70mai.sh             # удалить
```

Автопилот вызывает ту же очистку сам, когда `pending=0` или прогон закончился без ошибок.

---

## Auto-recovery

Рестарт при crash и stall встроены в **`./scripts/autopilot.sh`**. Старый watchdog — legacy, см. ниже.

| Проблема | Поведение |
|----------|-----------|
| **Encode stall (VT @ ~100%)** | Heartbeat: нет роста `%`/файла → STALLED (5 мин). Abort: **2 мин** при ≥99% (mux hang), иначе **8 мин**. Kill process group. После stall — сразу **software encode** (libx264), без повтора VideoToolbox. |
| **Dashboard «завис»** | `/api/status` больше не делает cold-scan SD на каждый опрос (~1 с) — берёт кэш filemap; полный скан только `/api/filemap`. Orphan-kill ffmpeg смотрит только argv0=`ffmpeg` (не shell с текстом «ffmpeg» в команде). |
| **Watchdog stall (2 ч)** | Legacy `watch_publish_all_70mai.sh`: прогресс по `trip_*.mp4` / log / `import`/`publish`. В **autopilot.sh** — свой рестарт child при ненулевом exit (кроме Stop). |
| **Watchdog не убивает live work** | Если log/status свежие и жив import/ffmpeg/upload — cleanup **не** kill; второй watchdog ждёт. Default `WATCH_STOP_ON_SUCCESS=0` (крутить, пока есть pending). Force: `WATCH_FORCE_KILL=1`. Один instance: atomic mkdir lock (и для watchdog, и для `.publish_all.lock/` + `pid`). |
| **Мало места перед compose** | `guard_free_disk`: ждёт фоновый upload → prune merged + composed для уже залитых trips → retry до 4× (30 с). Prune merged зовёт `scan_merged_clips(probe=True)` (реальная длительность, не end из имени). В **chunk mode** prune только после `chunk_uploaded` (не по trip_parts внутри незалитого чанка). При неудаче chunk помечается failed, автопилот идёт дальше (`--continue-on-error`). |
| **Kill import / watchdog restart** | Import resume: готовые SSD merges + `chunk_merges_ready` → пропускает re-copy только при **Trip coverage ≥98%** (тот же порог, что compose; для Normal — aligned wall duration, не «есть ли хоть один entry»). `Trip.end` = конец footage (last clip start + duration), не timestamp последнего файла. Event/Parking slot-timeline: **не** фильтровать manifest по wall-clock окну поездки (месяцы клипов → один ролик). Repair **не** удаляет PA_*/EV_* при валидных `_part_*` или merge ≥98% — только force import resume. |
| **Недописанный merge (moov missing)** | Concat пишет в `*.mp4.partial` → atomic rename. Kill/restart mid-concat не оставляет битый `NO_*.mp4`. `scan_merged_clips` при ffprobe fail **удаляет** corrupt merge + `.timeline.json` (лог `[bad-merge]`) вместо crash repair → exit 1. |
| **Длинная Normal-поездка vs мало SSD** | Если одна поездка в chunk не влезает в свободное место: **preflight** чистит partial/`.merge_stage`/orphan compose, затем **disk slices** — import→compose→prune по wall-clock срезам (~20–60 мин), `slice_*.mp4` → один `part_NN` → один YouTube. Prefetch следующего chunk на время slice **выключен**. Лог: `[slice]`, `[preflight]`. |
| **Upload OK, state не успел** | После `video_id` от YouTube state пишется на SD+host **до** удаления composed mp4 (`on_video_id` checkpoint). Comment 403 не откатывает upload. |
| **Проверка длины на YouTube** | После upload: `videos.list(contentDetails)` vs ffprobe локального mp4 (≥98%). Сразу после заливки YouTube часто отдаёт `P0D` (ещё processing) — ждём до ~15 мин с повтором. Короткий ролик → fail; `video_id` сохраняется в state до verify, чтобы не перезаливать. |
| **Dashboard: compose как upload** | 2-cam encode в `filter_complex` содержит `concat=n=…`. Дашборд отличает это от merge `-f concat` и показывает **compose** + правильный `trip_NN`, а не ложный upload/trip 1. |
| **Prefetch import ∥ upload** | После compose (+ prune merges) стартует **import следующего** ~2h окна параллельно upload текущего. Отключить: `--no-prefetch-import`. Правки `publish_all_70mai.py` **не** hot-reload’ят воркер (чтобы не рвать YouTube PUT). |

### Чеклист (операции)

1. Питание + awake по умолчанию: `./scripts/autopilot.sh` (`AUTOPILOT_AWAKE=1`) и legacy watchdog (`WATCH_AWAKE=1`) — `pmset disablesleep` + `caffeinate`; крышка только на AC. Отключить: `AUTOPILOT_AWAKE=0` / `WATCH_AWAKE=0`.
2. **Не** `--force-restart`, пока в логе `[copy]` / `Upload part_`.
3. Смотреть: `tail -f video/Output/.publish_tmp/publish_all.log` или `./scripts/autopilot_dashboard.sh`.
4. После Parking upload — state `uploaded=true` и длина на YouTube ≥98% локального `part_01.mp4`.

---

```bash
cd /Users/cuthbert/work/cursor/70mai_project
tail -f video/Output/.publish_tmp/publish_all.log
tail -f video/Output/.publish_tmp/publish_all_watchdog.log
tail -f video/Output/.publish_tmp/repair_log.jsonl
tail -f video/Output/.publish_tmp/bad_clips.jsonl
```

Watchdog (`watch_publish_all_70mai.sh`) — **legacy**, только если нужен отдельный shell-watchdog без веб-Dashboard. См. **Auto-recovery**.

Upload считается успешным даже если YouTube comment не прошёл (например `private` или processing) — state сохраняется, ролик не перезаливается.

Статус на карте: `/.70mai/` (publish state, OAuth, inventory). При смене физической карты (новый `card_id.txt`) autopilot очищает publish/import state на SD и локальный кэш (`autopilot_plan.json`, `import_*.state.json`); OAuth (`auth/`) сохраняется.

Uploaded-статус привязан не только к номеру чанка, а к **`wall_start` + `trip_indices`** (для Event/Parking ещё и `duration_sec`). То же для per-trip строк в `trip_parts`: без `wall_start` или при другом времени съёмки строка не считается uploaded и не попадает в inventory/dashboard. Если на карте другой период съёмки при тех же индексах chunk 1/2/3 (перезапись, скопированный `.70mai/`, старый state), autopilot пишет `Publish state mismatch` / `Stale publish state: dropped …` и ставит такие чанки обратно в очередь — без полного сброса OAuth.
