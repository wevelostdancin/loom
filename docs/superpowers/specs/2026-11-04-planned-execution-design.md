# Плановое исполнение: цепочка шагов в сессии (дизайн)

> Статус: дизайн первого среза A. Реализуется по частям; процент прогресса
> появляется только после подключения цепочки к сессии.

## Зачем

Сейчас сессия запускает **один** пайплайн, а «план» — это текст/JSON без
исполнения. Из-за этого процента прогресса нет: `trace.txt` сообщает только
о завершённых задачах, а Nextflow до конца запуска не публикует план задач
(разбор: `2026-11-04-agent-s5-progress.md`).

Цель: сессия исполняет **цепочку** (`pipelines/chains/*.yaml`) как DAG;
процент = завершённые шаги / всего шагов; это число уходит в
`pipeline_progress` и в полосу цепочки.

## Поток данных

```text
analysis.yaml (chain: <id>)  -> ChainSpec (loom/chains/loader.py)
   -> run_dag(spec, run_step, data_dir)        # loom/chains/dag.py
        run_step(step, inputs):
          pipeline = RegistryIndex.get(step.pipeline)
          work_dir = <chain_root>/<step.id>
          runner_fn(request, nextflow_config, run_id, work_dir, resume)
          outputs  = expected_outputs(step_dir)  # имя -> путь
   -> ChainRun(results, success)
```

- Входы шага: `{data_dir}` и ссылки `$steps.<id>.<key>` (уже поддержаны
  `_resolve_inputs`). Выходы шага — первые совпадения глобов
  `expected_outputs` относительно его work dir.
- Параметры шага — из манифеста цепочки (`params`), глобальные
  `analysis.parameters` — база, шаг переопределяет.
- `run_dag` ограничивает параллелизм (`max_parallel`, сумма `memory_gb`).

## Контракт прогресса

После каждого завершённого шага сервис публикует:

```json
{"kind": "pipeline_progress",
 "step": "assemble", "status": "ok",
 "completed_steps": 1, "total_steps": 3, "percent": 33}
```

UI: fold хранит последнее `percent` (`FoldResult.progress`), полоса в цепочке
становится determinate (`role="progressbar"`, ширина по проценту); нет поля —
полоса анимируется как раньше.

## Provenance

- `run_result` цепочки: `{run_id, work_dir, exit_code, steps: [{id, run_id,
  work_dir, exit_code}]}`.
- `finalize_provenance` читает `trace.txt` **каждого** шага, кладёт все строки
  в crate, все файлы — в `hasPart`, все трассы — артефактами `trace`.
- Вердикт в explore-сессии не пишется (нет ground truth); отчёт перечисляет
  шаги и их статусы.

## Отказ и HITL

- Обязательный шаг упал → зависимые `skipped`, сессия `failed`; provenance
  пишется **до** терминального статуса (как в `_finish`).
- Необязательный шаг упал → цепочка продолжается, ошибка остаётся в отчёте.
- Аппрув человека на всю цепочку — существующий `approve_params`; per-step
  HITL — следующий инкремент.

## Срезы

| # | Что | Проверка |
|---|---|---|
| S6a | автовыбор цепочки + `run_dag` + выходы шагов + provenance шагов | фейковый runner, 2 шага, 50/100 % |
| S6b | явный `chain` в манифесте (переопределяет автовыбор) | юнит-тесты выбора |
| S6c | запуск по голому каталогу данных (samplesheet) | фикстура-сэмплшит |
| S6d | UI: determinate-полоса, mission strip | fold-тесты + playwright |

## Препятствия, найденные при разборе

- Автовыбор цепочки: матч по `DataKind`; organism — мягкий фильтр.
- Голый каталог FASTQ не даёт `params.input` для nf-core: нужен генератор
  сэмплшита (S6c), иначе цепочка падает на «input not specified».
- Реальный воркер лаунчера (бэклог п. 4) не нужен для графового пути: шаги
  идут через `runner_fn`.
- Resume: у каждого шага свой work dir и `detect_run_state`.

## Что уже сделано в этом срезе

- `loom/chains/registry.py`: загрузка всех цепочек реестра и выбор по профилю.
- `run_dag(..., on_step_done=...)`: колбэк прогресса (completed/total).

## Что дальше

S6a: выбор цепочки после профилирования, ветка `run_pipeline_node` для
цепочки, агрегация трасс в `finalize_provenance`, события процента; затем
S6d (UI-полоса).
