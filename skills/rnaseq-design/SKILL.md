---
name: rnaseq-design
description: Design a bulk RNA-seq differential-expression experiment before running rnaseq-de-rice
when: The task is a differential-expression study on plant/agro material
pipelines: [rnaseq-de-rice]
version: 1
---
# Когда применять

Задача про сравнение экспрессии между условиями (стресс/контроль, генотипы,
обработки) на рисе или другой культуре, для которой есть манифест RNA-seq.

# Порядок работы

1. `profile_data` на каталоге FASTQ: парность, длина ридов, Q30, адаптеры.
2. `delegate_research` — методы и параметры из статей: число реплик, глубина,
   ридаут, выравниватель, порог FDR.
3. `design_experiment(pipeline="rnaseq-de-rice", data_dir=...)` — черновик.
4. `run_plan` с одним шагом `rnaseq-de-rice`; вход — каталог FASTQ или
   samplesheet, параметры — из шага 2, если они объявлены в манифесте.

# Что проверять в результате

- `overlap_de_genes` и `log2fc_correlation` из вердикта — это и есть
  воспроизводимость, а не «пайплайн отработал»;
- `read_run` показывает коды возврата и хвост лога;
- при падении по памяти self-healing сам поднимет память и перезапустит шаг.

# Ловушки

- Не запускай RNA-seq на одном образце: контраст без реплик не считается.
- Референс должен быть запинен: `pin_reference` до `run_plan`, иначе шаг
  откажется компилироваться.
- Не смешивай QC и DE в одном плане без `needs`: QC — отдельный шаг.
