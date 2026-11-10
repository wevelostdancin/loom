---
name: amr-screening
category: screening
description: AMR, virulence and BGC screening of a bacterial assembly
when: An assembled genome needs resistance or virulence screening
pipelines: [funcscan]
version: 1
---
# Когда применять

Есть сборка (FASTA) или аннотация (GFF) бактерии, и задача — найти
антибиотикорезистентность, факторы вирулентности или BGC.

# Что запускать

`run_plan` с `funcscan`; вход — выход `bacass` (assembly + gff), а не сырые
риды. Параметры по умолчанию: `run_amrfinderplus=true`, `run_abricate=true`.

# Что читать в результате

- `results/amrfinderplus/*.tsv` — гены резистентности, продукт, идентичность;
- `results/abricate/*.tsv` — вирулентность;
- MultiQC — только навигация.

# Ловушки

- Наличие гена — не фенотипическая резистентность; в отчёте пиши «ген найден»,
  а не «устойчив».
- Не запускай funcscan на FASTQ: ему нужна сборка.
- Если сборка не прошла QC, сначала покажи риск, потом спрашивай про запуск.
