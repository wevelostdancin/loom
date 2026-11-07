"""Programmatic tool calling: agent tools invoked from inside the run_python sandbox.

Spec §3.3 (PTC, the Hermes execute_code pattern): code running in the sandbox
may call the agent's other tools as ``tools.<name>(**kwargs)``, each call
returning the observation string the model would see. Multi-step pipelines run
in one step without growing the context.

The sandbox worker denies sockets and inherits only the parent-owned protocol
pipes, so the bridge adds its own channel with the same mechanism: two named
pipes in the sandbox workspace, line-delimited JSON requests (child -> host)
and replies (host -> child). On the host every call goes through the same
ToolDispatcher and EffectPolicy as a direct tool call: a deny or an ask becomes
an exception in the sandbox code (an approval cannot be granted from inside
run_python), and at most :data:`MAX_TOOL_CALLS_PER_RUN` calls are served per
run_python execution.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from loom.agent.policy import EffectPolicy, PolicyAction
from loom.agent.tools.base import ToolDispatcher, ToolRegistry

__all__ = ["MAX_TOOL_CALLS_PER_RUN", "PTCCallError", "ToolBridge"]

#: Tool calls served per run_python execution (the Hermes execute_code budget).
MAX_TOOL_CALLS_PER_RUN = 50


class PTCCallError(RuntimeError):
    """A tools.* call from the sandbox was refused or failed.

    The message is what the sandbox code sees as its ToolCallError text.
    """


#: Sandbox-side bootstrap source (raw: its escapes belong to the embedded
#: code), defining ``tools`` and ``ToolCallError``.
#:
#: The state lives in the namespace (``__loom_ptc__``) and survives between
#: executions; a restarted worker starts fresh and re-connects on its first
#: call. The call is one round trip under a lock (one outstanding request), and
#: stale replies are skipped by their random request id.
_PREAMBLE = r'''
import json as _ptc_json
import os as _ptc_os
import threading as _ptc_threading


class ToolCallError(Exception):
    """A tools.* call from inside run_python was refused or failed."""


class _PtcState:
    """One request/response round trip to the host over the tool bridge."""

    def __init__(self, request_path, response_path):
        self.request_path = request_path
        self.response_path = response_path
        self.request = None
        self.response = None
        self.lock = _ptc_threading.Lock()
        self.counter = 0

    def call(self, tool, arguments):
        with self.lock:
            if self.request is None:
                self.request = _ptc_os.fdopen(
                    _ptc_os.open(self.request_path, _ptc_os.O_WRONLY), "w"
                )
            self.counter += 1
            request_id = "%d-%x" % (self.counter, int.from_bytes(_ptc_os.urandom(6), "big"))
            self.request.write(
                _ptc_json.dumps({"id": request_id, "tool": tool, "arguments": arguments}) + "\n"
            )
            self.request.flush()
            if self.response is None:
                self.response = open(self.response_path, "r")
            while True:
                line = self.response.readline()
                if not line:
                    raise ToolCallError(tool + ": tool bridge connection closed")
                message = _ptc_json.loads(line)
                if message.get("id") == request_id:
                    break
            if message.get("ok"):
                return str(message.get("observation") or "")
            raise ToolCallError(str(message.get("error") or "tool call failed"))


class _PtcTools:
    """The tools object: tools.<name>(**kwargs) -> observation string."""

    def __init__(self, state):
        self._state = state

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def invoke(**kwargs):
            return self._state.call(name, kwargs)

        return invoke


if "__loom_ptc__" not in globals():
    __loom_ptc__ = _PtcState(__PTC_REQUEST__, __PTC_RESPONSE__)
tools = _PtcTools(__loom_ptc__)
'''


class ToolBridge:
    """Host end of the PTC channel: FIFO transport plus policy-gated dispatch.

    Args:
        directory: Session workspace; the channel lives in its `.loom-ptc`
            directory (inside the sandbox write root).
        registry: Registered tools, keyed by name.
        dispatcher: Invocation seam (argument validation + handler call); a
            permissive default for callers without an effect allow-list.
        effect_policy: The same effect policy the loop applies to direct calls.
        on_tool_call: Sub-step callback `(tool, arguments, observation, ok)`,
            invoked for every call attempt with the text the sandbox receives
            and whether the call succeeded (a refusal is ok=False).
        max_calls: Per-run call budget (:data:`MAX_TOOL_CALLS_PER_RUN`).
        exclude: Tools that must not be reachable from inside run_python.
    """

    def __init__(
        self,
        *,
        directory: str | Path,
        registry: ToolRegistry,
        dispatcher: ToolDispatcher | None = None,
        effect_policy: EffectPolicy | None = None,
        on_tool_call: Callable[[str, Mapping[str, Any], str, bool], None] | None = None,
        max_calls: int = MAX_TOOL_CALLS_PER_RUN,
        exclude: frozenset[str] = frozenset(),
    ) -> None:
        self._directory = Path(directory).resolve() / ".loom-ptc"
        self._request_path = self._directory / "request.fifo"
        self._response_path = self._directory / "response.fifo"
        self._registry = registry
        self._dispatcher = dispatcher or ToolDispatcher()
        self._effect_policy = effect_policy
        self._on_tool_call = on_tool_call
        self._max_calls = max_calls
        self._exclude = exclude
        self._calls = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- sandbox side ---------------------------------------------------------

    def preamble(self) -> str:
        """Bootstrap source for the sandbox namespace (run before user code)."""
        return _PREAMBLE.replace("__PTC_REQUEST__", repr(str(self._request_path))).replace(
            "__PTC_RESPONSE__", repr(str(self._response_path))
        )

    def begin_run(self) -> None:
        """Start a new run_python execution: the call budget resets here."""
        self._calls = 0

    def call(self, tool: str, arguments: Mapping[str, Any]) -> str:
        """Dispatch one sandbox call; returns the observation.

        Raises :class:`PTCCallError` for a refusal (unknown tool, invalid
        arguments, policy deny/ask, budget exceeded) or a failed tool.
        """
        self._calls += 1
        try:
            observation = self._invoke(tool, arguments)
        except PTCCallError as exc:
            self._notify(tool, arguments, str(exc), ok=False)
            raise
        self._notify(tool, arguments, observation, ok=True)
        return observation

    def _invoke(self, tool: str, arguments: Mapping[str, Any]) -> str:
        if self._calls > self._max_calls:
            raise PTCCallError(
                f"tool call budget exceeded: at most {self._max_calls} tools.* calls per run_python"
            )
        if tool in self._exclude:
            raise PTCCallError(f"{tool}: cannot be called from inside run_python")
        try:
            spec = self._registry.get(tool)
        except KeyError as exc:
            raise PTCCallError(f"{tool}: error: {exc}") from None
        if self._effect_policy is not None:
            verdict = self._effect_policy.check(spec, arguments)
            if verdict.action is PolicyAction.DENY:
                raise PTCCallError(f"{tool}: denied by policy: {'; '.join(verdict.findings)}")
            if verdict.action is PolicyAction.ASK:
                raise PTCCallError(
                    f"{tool}: requires approval: "
                    f"{'; '.join(verdict.findings) or verdict.provenance}; "
                    "effect approvals cannot be granted from inside run_python"
                )
        try:
            result = self._dispatcher.run(spec, arguments)
        except Exception as exc:  # a tool bug is an error for the caller code
            raise PTCCallError(f"{tool} failed: {exc}") from None
        if not result.ok:
            raise PTCCallError(f"{tool}: {result.error or result.observation or 'tool failed'}")
        return result.observation

    def _notify(
        self, tool: str, arguments: Mapping[str, Any], observation: str, *, ok: bool
    ) -> None:
        if self._on_tool_call is None:
            return
        # The journal never breaks the call it observes.
        with suppress(Exception):
            self._on_tool_call(tool, arguments, observation, ok)

    # -- transport ------------------------------------------------------------

    def start(self) -> None:
        """Create the channel and start the service thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._directory.mkdir(parents=True, exist_ok=True)
        for path in (self._request_path, self._response_path):
            if not path.exists():
                os.mkfifo(path)
        self._thread = threading.Thread(target=self._serve, name="loom-ptc", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop the service thread and remove the channel."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            self._wakeup(thread)
        with suppress(OSError):
            shutil.rmtree(self._directory)

    def _wakeup(self, thread: threading.Thread) -> None:
        """Unstick the service thread and stop it, whichever open it is parked in."""
        dummy_fd: int | None = None
        with suppress(OSError):
            # A reader so its reply writer can complete a pending open.
            dummy_fd = os.open(self._response_path, os.O_RDONLY | os.O_NONBLOCK)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                fd = os.open(self._request_path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                time.sleep(0.05)  # the service is still opening its reader
                continue
            with suppress(OSError), os.fdopen(fd, "w") as stream:
                stream.write(json.dumps({"stop": True}) + "\n")
            break
        thread.join(timeout=2.0)
        if dummy_fd is not None:
            with suppress(OSError):
                os.close(dummy_fd)

    def _serve(self) -> None:
        request: io.TextIOWrapper | None = None
        response: io.TextIOWrapper | None = None
        while not self._stop.is_set():
            if request is None:
                try:
                    # Long-lived channel stream, closed on EOF/stop.
                    request = open(self._request_path, encoding="utf-8")  # noqa: SIM115
                except OSError:
                    time.sleep(0.05)
                    continue
            try:
                line = request.readline()
            except OSError:
                line = ""
            if not line:
                # Every writer is gone (the sandbox worker died): wait for the
                # next one instead of spinning on EOF.
                with suppress(OSError):
                    request.close()
                request = None
                continue
            try:
                message = json.loads(line)
            except ValueError:
                message = {}
            if message.get("stop"):
                break
            reply = self._reply(message)
            if response is None:
                try:
                    response = open(self._response_path, "w", encoding="utf-8")  # noqa: SIM115
                except OSError:
                    response = None
            if response is not None:
                try:
                    response.write(json.dumps(reply) + "\n")
                    response.flush()
                except OSError:
                    # The child died before reading its reply; the next call
                    # re-opens the writer on the same channel.
                    with suppress(OSError):
                        response.close()
                    response = None
        for stream in (request, response):
            if stream is not None:
                with suppress(OSError):
                    stream.close()

    def _reply(self, message: Any) -> dict[str, Any]:
        request_id = message.get("id")
        tool = message.get("tool")
        arguments = message.get("arguments")
        if not isinstance(tool, str) or not isinstance(arguments, dict):
            return {"id": request_id, "ok": False, "error": "malformed tool request"}
        try:
            observation = self.call(tool, arguments)
        except PTCCallError as exc:
            return {"id": request_id, "ok": False, "error": str(exc)}
        return {"id": request_id, "ok": True, "observation": observation}
