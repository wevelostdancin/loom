"""SqliteSaver factory for durable LangGraph checkpoints (tech-spec §2.2, §11, T0.11).

``thread_id = session_id`` is already enforced by [loom/core/agent_graph.py](loom/core/agent_graph.py)
(``run``/``approve``/``reject``/``get_pending``); this module only owns
checkpointer construction: one ``SqliteSaver`` per sqlite file, ``setup()``
applied at creation so the checkpoint tables exist before the first run.

Moved here from [loom/server/checkpointer.py](loom/server/checkpointer.py) in
T14: the CLI needs the same factory and must not import the server layer.
"""

from __future__ import annotations

import sqlite3

from langgraph.checkpoint.sqlite import SqliteSaver

__all__ = ["make_checkpointer"]


def make_checkpointer(db_path: str) -> SqliteSaver:
    """Create a ready-to-use ``SqliteSaver`` backed by a sqlite file.

    Args:
        db_path: Path to the sqlite database file (may be the same file as
            the ``SessionStore`` — SqliteSaver manages its own tables).

    Returns:
        A ``SqliteSaver`` with ``setup()`` already applied (checkpoint
        tables created). The underlying connection is created with
        ``check_same_thread=False`` so the saver is usable across threads.

    """
    conn = sqlite3.connect(db_path, check_same_thread=False)
    saver = SqliteSaver(conn)
    saver.setup()
    return saver
