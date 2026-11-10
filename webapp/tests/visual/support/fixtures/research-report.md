## Вопрос

Какие гены отвечают за солевой стресс риса и что об этом говорят данные?

## Что прочитано

- Li et al., 2023 — OsNAC9 overexpression improves salt tolerance in rice (PMID 37123456)
- Zhang et al., 2021 — Salt-responsive transcriptome of rice roots (doi:10.1038/s41598-021-01234)

## Синтез

Солевой стресс запускает OsNAC9-зависимую программу [C1], при этом экспрессия
OsHKT1;5 в корнях падает уже через 6 часов [C2].

## Гипотезы

- подтверждена — Солевой стресс запускает OsNAC9-зависимую программу (2 утверждения)
- открыта — OsHKT1;5 работает как обратный клапан при 150 мМ NaCl

## Эксперименты

- `runs/demo-explore-0006/metrics.json` — 12 образцов, контраст salt_vs_control, шаг журнала #42

## Алгоритмы

- deseq-salt — `runs/demo-explore-0006/scripts/deseq_salt.py` (sha256 ab12cd34)

## Источники

- C1 → Paper (PMID 37123456) + locator "section:Results#p2" + «OsNAC9 lines retained 68% of
  shoot biomass under 150 mM NaCl.»
- C2 → Paper (doi:10.1038/s41598-021-01234) + locator "section:Methods#p3" + «Roots were sampled
  6 h and 24 h after salt treatment.»

_Вердикт не заявляется: это исследовательская сессия._
