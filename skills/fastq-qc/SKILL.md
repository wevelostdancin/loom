---
name: fastq-qc
category: qc
description: Read-level QC of FASTQ before any assembly or mapping
when: Short reads, single or paired, before choosing a downstream pipeline
pipelines: [fastq-qc-local]
version: 1
---
# Когда применять

Когда оператор дал FASTQ и просит «посмотреть качество», «проверить данные»,
«стоит ли запускать сборку» или когда следующий шаг (сборка/картирование)
дорогой и его надо обосновать.

# Что запускать

`run_plan` с одним шагом `fastq-qc-local`; вход — каталог с FASTQ, а не
отдельный файл. Шаг пишет `results/qc/summary.tsv` и
`results/qc/per_sample.json`.

# Что читать в результате

- `reads`, `q30_fraction`, `gc_fraction`, доля адаптеров и дубликатов;
- предупреждения одиночных ридов, смешанных образцов и малого покрытия;
- порог `q30_fraction_min` из манифеста пайплайна — это вердикт, а не мнение.

# Ловушки

- Не читай сами FASTQ инструментом `read_file`: gzip-файлы бинарные, числа
  даёт только QC-пайплайн.
- Не запускай QC повторно на тех же данных: сначала `read_run` прошлого шага.
- Если данные не FASTQ, а FASTA/BAM/таблица, этот скилл не подходит: сначала
  определи формат через `list_dir`/`read_file`.
