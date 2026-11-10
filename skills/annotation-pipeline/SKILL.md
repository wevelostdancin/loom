---
name: annotation-pipeline
category: annotation
description: Аннотация геномов и пан-геном: prokka, bakta, funannotate, roary — когда просит пользователь
when: задача про аннотацию сборки, генов, пан-геном, core/pan гены
---

# Аннотация и пан-геном (инструменты в распоряжении)

Четыре инструмента доступны как пайплайны (запускай run_plan с явным именем):

- **annotate-prokka** — аннотация бактериальной сборки (GFF/GBK/FAA). Вход: assembly (FASTA).
  Параметры: prefix, genus, species.
- **annotate-bakta** — быстрая бактериальная аннотация. Вход: assembly. Параметр db — путь к
  скачанной БД bakta (без неё не стартует; скачивание — отдельная задача оператора).
- **pan-genome-roary** — пан-геном по нескольким GFF (результат annotate-prokka). Вход: каталог
  с *.gff. Параметры: identity (95), core_definition (99).
- **annotate-funannotate** — эукариотическая аннотация (predict + annotate). Вход: assembly.
  Параметры: species, isolate, data (каталог данных funannotate).

## Порядок работы (обычный)

1. Сборка (bacass или готовый FASTA).
2. annotate-prokka (или annotate-bakta) для каждого изолята.
3. pan-genome-roary на наборе GFF, если сравниваете изоляты.

## Ловушки

- Версии пиннуты (см. instruments/registry.yaml) — не подменивай версии вручную.
- bakta/funannotate требуют внешние БД/данные — проверь параметры db/data перед запуском.
- Обёртки tier: optional: вызывай с явным именем пайплайна.
