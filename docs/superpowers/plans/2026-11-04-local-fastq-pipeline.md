# Свой реалистичный пайплайн для синтетики (дизайн)

> Вместо nf-core на синтетических данных: наш пайплайн без внешних контейнеров,
> но с настоящими вычислениями и метриками. Цель — прогнать агентом цепочку
> «данные → предобработка → QC → интерпретация → отчёт» на живом контейнере.

## Почему свой

- nf-core тянет образы на гигабайты и требует docker-in-docker; для демо это
  долго и хрупко.
- Свой `.nf` исполняется локально в образе платформы (`python3` уже есть),
  детерминирован на маленьких данных и всё равно настоящий Nextflow-пайплайн
  (процессы, каналы, trace, «-with-trace»).

## Пайплайны

### `fastq-trim-local` — предобработка

- Манифест `pipelines/fastq-trim-local/pipeline.yaml`: `input_types: [fastq]`,
  `analysis_type: preprocessing`, параметры `min_quality` (20), `min_length` (50).
- `pipelines/local/fastq_trim.nf`: один процесс на образец; режет риды по
  качеству/длине, пишет `<sample>.trimmed.fastq.gz` и `trim_stats.tsv`
  (до/после, отброшено, средняя длина).

### `fastq-qc-local` — контроль качества

- Манифест `pipelines/fastq-qc-local/pipeline.yaml`: `analysis_type:
  qc_assessment`, `expected_outputs: [{name: qc_summary_table, path:
  results/qc/summary.tsv, format: tsv}]`, пороги `q30 >= 0.85`, `gc 0.4..0.6`,
  `adapter_fraction <= 0.05`.
- `pipelines/local/fastq_qc.nf`: по каждому FASTQ считает чтения, Q30, GC,
  долю адаптеров, дубликаты (первые 10k ридов); пишет `summary.tsv` и
  `per_sample.json`.

### Цепочка `synthetic_fastq`

```yaml
id: synthetic_fastq
data_kind: wgs
steps:
  - id: trim
    pipeline: fastq-trim-local
  - id: qc
    pipeline: fastq-qc-local
    inputs: {fastq: "$steps.trim.trimmed"}
```

Выбор цепочки для демо — явный (`chain: synthetic_fastq`), чтобы не спорить с
автовыбором `ecoli_wgs`.

## Сценарий агента (auto)

1. Профилирование данных (уже есть в `_profile`): вид, образцы, риски.
2. Агент читает профиль и решает: предобработка -> QC.
3. `run_pipeline` (инструмент) запускает шаги; журнал и SSE фиксируют каждый.
4. Интерпретация: техническая (Q30, GC, адаптеры, отброшенные риды) и
   биологическая (что это за данные, что можно/нельзя заключить).
5. `done` -> отчёт `report.md` + RO-Crate (S4 уже пишет его для агента).

## Что нужно доделать

- Реальный воркер `ThreadedLauncher` для агентского пути (бэклог п. 4):
  запуск `loom.runner.nextflow.run_pipeline` в фоне, статус/логи/отмена.
- Регистрация скилла «когда какой шаг» (или явная задача агенту).
- Событие `percent` по шагам (S6a) — после проводки цепочки.

## Проверка

- Юнит: манифесты валидны, `.nf` собирается `nextflow -version`/`-preview`.
- Живой прогон в контейнере: синтетические FASTQ (2 образца × 2 рида, 600
  чтений), агент в auto, отчёт с числами и интерпретацией.
