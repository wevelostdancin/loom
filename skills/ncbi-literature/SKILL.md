---
name: ncbi-literature
category: literature
description: Find papers, sequences and taxonomy in NCBI and Europe PMC
when: The task needs external biological context or a citation
pipelines: []
version: 1
---
# Когда применять

Нужен контекст из литературы, таксономия, последовательность из базы или
проверка, что ген/вариант вообще существует. Это чтение, а не анализ данных
оператора.

# Инструменты

- `ncbi` action=`search` db=`pubmed` term=`...` — найти PMID;
- `ncbi` action=`summary` db=`pubmed` ids=`...` — названия и авторы;
- `ncbi` action=`fetch` db=`nuccore` ids=`...` rettype=`fasta` — последовательность;
- `ncbi` action=`search` db=`taxon` term=`Escherichia coli` — таксономия;
- `web_fetch` url=`https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=...&format=json` — аннотации Europe PMC.

# Правила

- В отчёте указывай идентификаторы (PMID, accession), а не «в интернете
  написано».
- Не выдумывай числа: если поиск ничего не вернул, так и скажи.
- Скачивание файла (`download`) требует подтверждения оператора; поиск — нет.
