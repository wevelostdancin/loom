---
name: bacterial-assembly
category: assembly
description: De novo assembly and typing of a bacterial isolate
when: WGS isolate, short or hybrid reads, no reference genome required
pipelines: [bacass, mlst]
version: 1
---
# Когда применять

Изолят бактерии, короткие риды (или гибрид), задача «собрать геном»,
«определить вид/ST», «нужна аннотация». Референс не нужен.

# Что запускать

1. `bacass` — сборка и аннотация. Параметры: `assembler=unicycler` для
   коротких ридов, `flye` для длинных/гибридных; `annotation_tool=prokka`.
2. `mlst` — типирование уже собранного FASTA (вход — выход `bacass`, а не
   исходные FASTQ).

# Что читать в результате

- `results/assembly/*.fasta` — сборка; `results/annotation/*.gff` — аннотация;
- `results/mlst/mlst.tsv` — схема, аллели, ST;
- MultiQC — сводка, но числа для отчёта бери из таблиц, не из HTML.

# Ловушки

- `bacass` — draft-пайплайн: перед запуском проверь статус в манифесте и
  предупреди оператора, если он draft.
- Не подавай исходные FASTQ в `mlst`: ему нужен собранный геном.
- Не обещай «полный геном»: сборка из коротких ридов — черновик.
