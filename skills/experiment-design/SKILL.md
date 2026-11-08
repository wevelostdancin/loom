---
name: experiment-design
description: Turn a research question into a runnable design, with the literature as evidence
when: The operator asks how to design an experiment, how many replicates/depth, or to justify a plan
pipelines: []
version: 1
---
# Когда применять

Оператор просит «спланируй эксперимент», «сколько реплик/какая глубина»,
«обоснуй дизайн», «подбери параметры по статьям» — или задача звучит как
гипотеза, а не как готовый анализ.

# Порядок работы

1. **Разведка данных.** Если каталог есть — `profile_data(path)`: вид данных,
   layout, число образцов, Q30/GC/дупликация, риски. Не читай FASTQ через
   `read_file`.
2. **Литература.** `delegate_research(task="найди методы и численные параметры ...")`.
   Субагент сам вызовет `literature` (включая `action=fulltext` по PMC id) и
   вернёт выжимку с числами и DOI. Не тащи в основной контекст десятки статей.
3. **Черновик дизайна.** `design_experiment(task, pipeline=..., data_dir=...)`:
   гипотеза, группы, реплики, контрасты, контроли, глубина, рандомизация,
   конфаундеры, риски. Это draft для человека, а не приказ.
4. **Предложение запуска.** Из черновика собери `run_plan` (pipeline, inputs,
   params) и назови, какие параметры взяты из статей, а какие — дефолт манифеста.

# Что читать в результате

- `groups[].n` и `sample_size_rationale` — обоснование числа реплик;
- `sequencing_depth` — глубина и её источник;
- `confounders` и `risks` — что оператор должен знать до запуска;
- `parameters` — кандидаты в `run_plan.params`, а не готовый план.

# Ловушки

- Не выдумывай числа: глубина и реплики либо из статьи (с DOI/PMC id), либо
  явно помечены как дефолт.
- Не запускай `run_plan` в том же шаге, что и дизайн: сначала покажи план.
- Если `profile_data` нашёл blocking-риск (нет ридов, смешанный layout),
  дизайн бессмысленен — сначала спроси оператора.
