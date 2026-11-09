"""Typed research corpus (spec §8): entities with provenance and links.

Modules:

- [loom/corpus/models.py](loom/corpus/models.py) — entity kinds, their
  dataclasses and the payload budget;
- [loom/corpus/store.py](loom/corpus/store.py) — ``CorpusStore`` protocol and
  its SQLite implementation over the shared durable store;
- [loom/corpus/service.py](loom/corpus/service.py) — provenance-checked
  attachments (claim, algorithm, experiment note) written atomically with
  their audit entry and session fact.
"""
