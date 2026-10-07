# rnaseq-de-rice

Дифференциальная экспрессия RNA-seq у риса на базе `nf-core/rnaseq`
(revision `3.14.0`): QC, выравнивание, подсчёт, DESeq2, GSEA.

> **Заполняется доменным экспертом.** Этот README — каркас; сюда добавляются:
> детали samplesheet, выбор контрастов, особенности референса IRGSP-1.0,
> известные ограничения пайплайна.

- Схема: [`pipeline.yaml`](pipeline.yaml) (валидация — `loom/registry/loader.py`)
- analysis_type: `rnaseq_de` (enum `loom/registry/enums.py`)
- Референс обязателен (`reference_required: true`), 4 ключа по §6.5.
