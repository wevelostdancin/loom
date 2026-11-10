---
name: metagenomics-qc
category: qc
description: 16S/ITS amplicon and raw-read QC before assembly or taxonomic profiling
when: The data are amplicon reads or unknown short reads before a metagenomics pipeline
pipelines: [ampliseq-16s-soil, fastq-qc-local]
version: 1
---
# Когда применять

Оператор дал ампликонные (16S/ITS) или неопознанные короткие риды и просит
«посмотреть, что это», «проверить качество», «профилировать микробиом».

# Порядок работы

1. `profile_data` — вид данных (amplicon определяется по маркерам 16S/ITS),
   число образцов, Q30, адаптеры.
2. Если качество плохое — `run_plan` с `fastq-qc-local`; если приемлемое —
   `ampliseq-16s-soil` с samplesheet.
3. `delegate(task=..., mode="research")` — параметры DADA2/таксономии из статей по сходному
   дизайну (длина ампликона, truncation, база SILVA).

# Что читать в результате

- `q30_fraction`, доля адаптеров и дубликатов — риск для DADA2;
- таксономический профиль и `overlap_taxa_genus` в вердикте;
- предупреждение о смешанных образцах: их нельзя объединять в один прогон.

# Ловушки

- SILVA-референс в реестре может быть не запинен — `pin_reference` до запуска.
- Не подавай в ampliseq FASTQ от WGS: профиль будет мусорным, а вердикт —
  `not_reproduced`.
- Не запускай два ампликонных пайплайна на одних данных «на всякий случай».
