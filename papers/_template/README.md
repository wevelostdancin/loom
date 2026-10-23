# papers/_template — шаблон манифеста статьи

1. Скопируйте каталог: `cp -r papers/_template papers/<slug>`.
2. Заполните `paper.yaml`: DOI, пайплайн, входные данные, референс, `expected_results`.
3. Запините референс: `loom references --hash <dir>` → `sha256` в `references/registry.yaml`.
4. Проверка без вычислений: `loom reproduce papers/<slug>/paper.yaml --dry-run`
   (пока шаблон не заполнен, она вернёт exit 2 с перечнем FAIL — это ожидаемо).
5. Дымовой прогон: `LOOM_NEXTFLOW_PROFILE=test,docker loom reproduce papers/<slug>/paper.yaml`.
6. Реальный прогон: `loom reproduce papers/<slug>/paper.yaml --profile <profile>`.

`expected/de_genes.txt` — один ген на строку; `expected/log2fc.tsv` — колонки
`gene`, `log2fc`. Замените вымышленные идентификаторы на таблицу из статьи.

Полное руководство: [docs/paper-reproducibility.md](../../docs/paper-reproducibility.md).
