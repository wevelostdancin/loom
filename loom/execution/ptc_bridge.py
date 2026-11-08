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
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any

from loom.agent.policy import EffectPolicy, PolicyAction, PolicyDecision
from loom.agent.tools.base import ToolDispatcher, ToolRegistry, ToolResult

logger = logging.getLogger(__name__)

__all__ = ["MAX_TOOL_CALLS_PER_RUN", "PTCCallError", "ToolBridge"]

#: Tool calls served per run_python execution (the Hermes execute_code budget).
MAX_TOOL_CALLS_PER_RUN = 50

#: tools.parallel runs at most this many calls at once.
MAX_PARALLEL_CALLS = 4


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


class ToolOutput(str):
    """The observation string plus the tool's structured facts.

    It behaves exactly like the string the model already received, so existing
    code (print(tools.x()), slicing, concatenation) keeps working; .data and
    .ok carry the ToolResult facts for code that wants them.
    """

    def __new__(cls, text, data=None, ok=True):
        obj = str.__new__(cls, text)
        obj.data = data or {}
        obj.ok = ok
        return obj


class _PtcState:
    """One request/response round trip to the host over the tool bridge."""

    def __init__(self, request_path, response_path):
        self.request_path = request_path
        self.response_path = response_path
        self.request = None
        self.response = None
        self.lock = _ptc_threading.Lock()
        self.counter = 0

    def _exchange(self, payload, failure):
        with self.lock:
            # Order matters: write the request first, then open the reply
            # reader. Opening both before the write deadlocks the host, which
            # only opens its writer after it has read a request.
            if self.request is None:
                self.request = _ptc_os.fdopen(
                    _ptc_os.open(self.request_path, _ptc_os.O_WRONLY), "w"
                )
            self.counter += 1
            request_id = "%d-%x" % (self.counter, int.from_bytes(_ptc_os.urandom(6), "big"))
            payload["id"] = request_id
            self.request.write(_ptc_json.dumps(payload) + "\n")
            self.request.flush()
            if self.response is None:
                self.response = open(self.response_path, "r")
            while True:
                line = self.response.readline()
                if not line:
                    raise ToolCallError(failure + ": tool bridge connection closed")
                message = _ptc_json.loads(line)
                if message.get("id") == request_id:
                    return message

    def call(self, tool, arguments, justification=None):
        payload = {"tool": tool, "arguments": arguments}
        if justification:
            payload["justification"] = justification
        message = self._exchange(payload, tool)
        if message.get("ok"):
            return ToolOutput(
                str(message.get("observation") or ""), message.get("data") or {}, True
            )
        raise ToolCallError(str(message.get("error") or "tool call failed"))

    def parallel(self, calls):
        """Run several tools in one round trip; results keep the input order."""
        message = self._exchange({"parallel": list(calls)}, "tools.parallel")
        results = []
        for item in message.get("results") or []:
            if item.get("ok"):
                results.append(
                    ToolOutput(str(item.get("observation") or ""), item.get("data") or {}, True)
                )
            else:
                results.append(ToolOutput(str(item.get("error") or "tool call failed"), {}, False))
        return results


class _PtcTools:
    """The tools object: tools.<name>(**kwargs) -> observation string."""

    def __init__(self, state):
        self._state = state

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def invoke(**kwargs):
            justification = kwargs.pop("_justification", None)
            return self._state.call(name, kwargs, justification)

        return invoke

    def parallel(self, calls):
        """Run several tools at once: [(name, kwargs), ...] -> [ToolOutput, ...]."""
        normalized = []
        for item in calls:
            name, kwargs = item
            normalized.append({"tool": name, "arguments": dict(kwargs)})
        return self._state.parallel(normalized)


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
        on_approval: Asked when the effect policy answers ASK. Returning True
            grants this exact call and the sandbox keeps running with its
            namespace intact; returning False refuses it. When the hook is
            absent the bridge refuses with the legacy message (the model is
            told to call the tool directly and retry run_python), because a
            pause nobody can answer would wedge the sandbox until its
            timeout.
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
        on_approval: (
            Callable[[str, Mapping[str, Any], str | None, PolicyDecision], bool] | None
        ) = None,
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
        self._on_approval = on_approval
        self._max_calls = max_calls
        self._exclude = exclude
        self._calls = 0
        self._calls_lock = threading.Lock()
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

    def call(
        self, tool: str, arguments: Mapping[str, Any], justification: str | None = None
    ) -> str:
        """Dispatch one sandbox call; returns the observation string."""
        return self.call_result(tool, arguments, justification).observation

    def call_result(
        self, tool: str, arguments: Mapping[str, Any], justification: str | None = None
    ) -> ToolResult:
        """Dispatch one sandbox call and keep the structured result.

        Raises :class:`PTCCallError` for a refusal (unknown tool, invalid
        arguments, policy deny/ask, budget exceeded) or a failed tool.
        """
        count = self._take_call()
        try:
            result = self._invoke(tool, arguments, justification=justification, count=count)
        except PTCCallError as exc:
            self._notify(tool, arguments, str(exc), ok=False)
            raise
        self._notify(tool, arguments, result.observation, ok=True)
        return result

    def _take_call(self) -> int:
        """Count one call against the per-run budget; return the count.

        The returned value is the budget decision: comparing it (instead of
        re-reading the shared counter) keeps a parallel batch deterministic.
        """
        with self._calls_lock:
            self._calls += 1
            return self._calls

    def _invoke(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        justification: str | None = None,
        *,
        count: int,
    ) -> ToolResult:
        if count > self._max_calls:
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
                # The hook is how an approval gate pauses the sandbox instead of
                # killing it: the worker keeps its namespace while the host waits
                # for the operator, so a granted call resumes the same script.
                if self._on_approval is not None:
                    # The hook runs on the bridge thread, which has no
                    # exception handler above it: an exception would kill the
                    # service thread and leave the sandbox waiting for a reply
                    # until its timeout. A broken hook is a refusal, not a
                    # wedge.
                    try:
                        granted = self._on_approval(tool, arguments, justification, verdict)
                    except Exception as exc:
                        logger.warning("PTC approval hook failed for %s: %s", tool, exc)
                        raise PTCCallError(f"{tool}: approval failed: {exc}") from None
                    if not granted:
                        raise PTCCallError(f"{tool}: the operator denied this call")
                    if self._stop.is_set():
                        # The sandbox that asked is gone (it timed out or the
                        # bridge closed while the human was deciding): running
                        # the tool now would perform an effect nobody waits
                        # for, and the model has already been told it failed.
                        raise PTCCallError(f"{tool}: the sandbox is gone; the approval is void")
                else:
                    hint = f" (justification: {justification})" if justification else ""
                    raise PTCCallError(
                        f"{tool}: requires approval: "
                        f"{'; '.join(verdict.findings) or verdict.provenance}{hint}; "
                        f"call {tool} directly in the transcript (choose «На сессию» to grant "
                        "this exact call), then retry run_python"
                    )
        try:
            result = self._dispatcher.run(spec, arguments)
        except Exception as exc:  # a tool bug is an error for the caller code
            raise PTCCallError(f"{tool} failed: {exc}") from None
        if not result.ok:
            raise PTCCallError(f"{tool}: {result.error or result.observation or 'tool failed'}")
        return result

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
        parallel = message.get("parallel")
        if isinstance(parallel, list):
            return self._reply_parallel(request_id, parallel)
        tool = message.get("tool")
        arguments = message.get("arguments")
        if not isinstance(tool, str) or not isinstance(arguments, dict):
            return {"id": request_id, "ok": False, "error": "malformed tool request"}
        justification = message.get("justification")
        try:
            result = self.call_result(
                tool, arguments, str(justification) if justification else None
            )
        except PTCCallError as exc:
            return {"id": request_id, "ok": False, "error": str(exc)}
        return {
            "id": request_id,
            "ok": True,
            "observation": result.observation,
            "data": dict(result.data),
        }

    def _reply_parallel(self, request_id: Any, calls: list[Any]) -> dict[str, Any]:
        """Run several tools at once; one failure never sinks its neighbours."""

        def run_one(item: Any) -> dict[str, Any]:
            if not isinstance(item, dict):
                return {"ok": False, "error": "malformed parallel item"}
            tool = item.get("tool")
            arguments = item.get("arguments")
            if not isinstance(tool, str) or not isinstance(arguments, dict):
                return {"ok": False, "error": "malformed parallel item"}
            try:
                result = self.call_result(tool, arguments)
            except PTCCallError as exc:
                return {"ok": False, "error": str(exc)}
            return {
                "ok": True,
                "observation": result.observation,
                "data": dict(result.data),
            }

        def is_safe(item: Any) -> bool:
            if not isinstance(item, dict):
                return False
            tool = item.get("tool")
            if not isinstance(tool, str):
                return False
            try:
                return bool(self._registry.get(tool).parallel_safe)
            except KeyError:
                return False

        # The registry declares the exclusive-barrier contract: only
        # parallel_safe calls share a batch; the rest run alone, in order.
        results: list[dict[str, Any] | None] = [None] * len(calls)
        batch: list[int] = []

        def flush() -> None:
            if not batch:
                return
            with ThreadPoolExecutor(max_workers=MAX_PARALLEL_CALLS) as pool:
                outcome = list(pool.map(run_one, [calls[index] for index in batch]))
            for index, item in zip(batch, outcome, strict=True):
                results[index] = item
            batch.clear()

        for index, item in enumerate(calls):
            if is_safe(item):
                batch.append(index)
            else:
                flush()
                results[index] = run_one(item)
        flush()
        return {"id": request_id, "ok": True, "results": results}
