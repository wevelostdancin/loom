"""Application layer (T14): graph building and session orchestration.

Holds the pieces shared by every entry point (CLI, HTTP API, queue worker)
without depending on the server layer: stage-node construction, session
graph assembly, the default Nextflow launch path, reference resolution and
the checkpointer factory. [loom/server/runner_service.py](loom/server/runner_service.py)
and [loom/cli/main.py](loom/cli/main.py) are thin consumers of this layer.
"""
