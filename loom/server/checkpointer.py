"""Backward-compat shim (T14): the implementation moved to the app layer.

[loom/app/checkpointer.py](loom/app/checkpointer.py) owns the factory now —
the CLI imports it from there and must not depend on the server layer.
"""

from loom.app.checkpointer import make_checkpointer

__all__ = ["make_checkpointer"]
