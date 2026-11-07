# Инструменты (instruments)

Каталог биоинформатических инструментов в распоряжении агента.
Источник истины — [`instruments/registry.yaml`](../instruments/registry.yaml):
версии и контейнеры зафиксированы (тег — часть контракта).

## Доступные инструменты

| Инструмент | Версия | Пайплайн | Что делает |
|---|---|---|---|
| prokka | 1.15.6 | `annotate-prokka` | аннотация бактериального генома (GFF/GBK/FAA) |
| bakta | 1.12.2 | `annotate-bakta` | быстрая аннотация бактериального генома (нужна БД `--db`) |
| roary | 3.13.0 | `pan-genome-roary` | пан-геном по набору GFF (от prokka) |
| funannotate | 1.8.17 | `annotate-funannotate` | эукариотическая аннотация (predict + annotate) |

Каждый пайплайн запускается агентом через `run_plan` с явным именем пайплайна
(`analysis.yaml`) или через цепочку шагов. Контейнеры тянет Nextflow (профиль `docker`).

Пайплайны зарегистрированы: `pipelines/annotate-prokka`, `pipelines/annotate-bakta`,
`pipelines/annotate-funannotate`, `pipelines/pan-genome-roary` (`pipeline.yaml` + `main.nf`,
`status: approved`, `tier: optional`, контейнер процесса = контейнер каталога выше).
`loom doctor` дополнительно проверяет наличие образов (`docker image inspect`)
и подсказывает `docker pull` для отсутствующих.

## Как добавить новый инструмент

1. Запись в `instruments/registry.yaml` (name, version, container, invocation, pipeline).
2. Версия в `envs/annotation.yaml` (conda-окружение для ручной работы/валидации).
3. Пайплайн-обёртка `pipelines/<name>/` (`pipeline.yaml` + минимальный `main.nf`,
   контейнер процесса = контейнер из каталога). Схема параметров — по образцу соседей.
4. Строка в таблицу выше.

## Ограничения

- **bakta** требует скачанную БД (`bakta_db download`) и путь через параметр `db`.
- **funannotate** требует свои данные (`funannotate setup` / каталог через параметр `data`);
  полный путь predict+annotate тяжёлый — ресурсы манифеста стоит поднять под конкретный геном.
- **roary** принимает GFF от prokka/бактериальных аннотаторов (не рефсек-сборки).
- Обёртки помечены `tier: optional`: агент запускает их по явному запросу; после одной
  реальной валидации прогона — повышение до `core` (видимость селектору) одной строкой.
