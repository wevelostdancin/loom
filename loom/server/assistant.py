"""On-demand assistant HTTP surface: experiment design and biology.

Both endpoints are bounded LLM calls with strict JSON output. Results are
stored (and attached to the session as artifacts) so they survive a reload,
appear in the audit trail and can be exported.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Mapping
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from loom.assistant import AssistantError, design_experiment, interpret_biology
from loom.core.config import LoomConfig
from loom.pilot import validate_data_dir
from loom.provenance.artifacts import LocalStore
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec
from loom.server.store import SessionStore

__all__ = ["build_assistant_router"]

ASSISTANT_KINDS = {"design", "biology"}


class AssistantRequest(BaseModel):
    """Optional inputs for a design or biological interpretation request."""

    model_config = ConfigDict(extra="forbid")

    task_text: str | None = None
    analysis_yaml: str | None = None
    data_dir: str | None = None
    question: str | None = Field(default=None, max_length=8000)


def _decode(raw: Any) -> Any:
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _parse_analysis(text: str) -> AnalysisSpec:
    try:
        return AnalysisSpec.model_validate(yaml.safe_load(text))
    except (yaml.YAMLError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=f"invalid analysis_yaml: {exc}") from exc


def _data_dir(config: LoomConfig, value: str | None) -> str | None:
    try:
        return validate_data_dir(config, value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _pipeline_for(analysis: AnalysisSpec | None, config: LoomConfig) -> Any:
    if analysis is None or not analysis.pipeline:
        return None
    try:
        return RegistryIndex(config.registry_path).get(analysis.pipeline)
    except KeyError:
        return None


def _llm(app: Any) -> Any:
    llm = getattr(app.state, "assistant_llm", None)
    if llm is not None:
        return llm
    try:
        from loom.llm.factory import get_llm

        llm = get_llm(config=app.state.config)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"assistant is unavailable: no LLM configured ({exc})",
        ) from exc
    app.state.assistant_llm = llm
    return llm


def _report_text(store: SessionStore, artifacts: LocalStore, session_id: str) -> str | None:
    for row in store.get_artifacts(session_id):
        if row["kind"] != "report":
            continue
        try:
            return artifacts.read_bytes(str(row["minio_key"])).decode("utf-8", errors="replace")
        except (FileNotFoundError, ValueError, OSError):
            return None
    return None


def _persist(
    app: Any,
    *,
    session_id: str | None,
    kind: str,
    content: Mapping[str, Any],
    actor: str,
) -> dict[str, Any]:
    output_id = uuid.uuid4().hex
    payload = json.dumps(dict(content), ensure_ascii=False)
    store: SessionStore = app.state.store
    store.add_assistant_output(output_id, kind, payload, actor, session_id)
    if session_id is not None:
        artifacts: LocalStore = app.state.artifacts
        key = artifacts.put_bytes(session_id, f"assistant-{kind}.json", payload.encode("utf-8"))
        store.add_artifact(session_id, kind, key)
        service = getattr(app.state, "service", None)
        if service is not None:
            with contextlib.suppress(Exception):
                service.events.publish(
                    session_id,
                    "assistant",
                    {"kind": kind, "output_id": output_id},
                )
    store.add_audit(actor, f"assistant.{kind}", session_id, f"output_id={output_id}")
    row = store.get_assistant_output(output_id) or {}
    return {
        "id": output_id,
        "session_id": session_id,
        "kind": kind,
        "content": dict(content),
        "created_at": row.get("created_at"),
    }


def _design(
    app: Any, config: LoomConfig, session: dict | None, body: AssistantRequest
) -> dict[str, Any]:
    analysis_text = body.analysis_yaml or (session or {}).get("analysis_yaml")
    analysis = _parse_analysis(analysis_text) if analysis_text else None
    task = body.task_text or (session or {}).get("task_text") or ""
    data_dir = _data_dir(config, body.data_dir) or (session or {}).get("data_dir")
    if not task and analysis is None:
        raise HTTPException(status_code=422, detail="task_text or analysis_yaml is required")
    pipeline = _pipeline_for(analysis, config)
    try:
        return design_experiment(
            _llm(app),
            task=task,
            pipeline=pipeline,
            analysis=analysis,
            data_dir=data_dir,
            question=body.question,
        )
    except AssistantError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def build_assistant_router(
    config: LoomConfig,
    store: SessionStore,
    artifacts: LocalStore,
    verify: Any,
) -> APIRouter:
    """Private assistant routes (mounted behind the shared auth dependency)."""
    router = APIRouter(tags=["assistant"], dependencies=[Depends(verify)])

    def _session(session_id: str) -> dict:
        session = store.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"unknown session: {session_id}")
        return session

    def _output(row: dict) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "kind": row["kind"],
            "content": _decode(row["content"]),
            "created_at": row["created_at"],
        }

    @router.post("/assistant/design", status_code=201)
    def standalone_design(payload: AssistantRequest, request: Request) -> dict[str, Any]:
        """Design an experiment without creating a session (Welcome button)."""
        content = _design(request.app, config, None, payload)
        return _persist(
            request.app,
            session_id=None,
            kind="design",
            content=content,
            actor=config.actor,
        )

    @router.post("/sessions/{session_id}/assistant/design", status_code=201)
    def session_design(
        session_id: str, payload: AssistantRequest, request: Request
    ) -> dict[str, Any]:
        """Design (or refine) the experiment of an existing session."""
        session = _session(session_id)
        content = _design(request.app, config, session, payload)
        return _persist(
            request.app,
            session_id=session_id,
            kind="design",
            content=content,
            actor=config.actor,
        )

    @router.post("/sessions/{session_id}/assistant/biology", status_code=201)
    def session_biology(
        session_id: str, payload: AssistantRequest, request: Request
    ) -> dict[str, Any]:
        """Interpret the biological meaning of a completed run."""
        session = _session(session_id)
        report = _report_text(store, artifacts, session_id)
        if report is None:
            raise HTTPException(
                status_code=409,
                detail="the run has no report yet; biology interpretation needs completed results",
            )
        verdict = store.get_latest_verdict(session_id)
        analysis_text = session.get("analysis_yaml")
        analysis = _parse_analysis(analysis_text) if analysis_text else None
        pipeline_name = session.get("pipeline_name") or (
            analysis.pipeline if analysis is not None else None
        )
        task = payload.task_text or session.get("task_text") or ""
        try:
            content = interpret_biology(
                _llm(request.app),
                task=task,
                pipeline_name=pipeline_name,
                verdict=verdict,
                results_context=report,
                question=payload.question,
            )
        except AssistantError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return _persist(
            request.app,
            session_id=session_id,
            kind="biology",
            content=content,
            actor=config.actor,
        )

    @router.get("/sessions/{session_id}/assistant")
    def list_outputs(session_id: str, request: Request) -> dict[str, Any]:
        """Assistant results of a session, newest first."""
        _session(session_id)
        return {
            "items": [
                _output(row)
                for row in store.list_assistant_outputs(session_id=session_id)
            ]
        }

    @router.get("/sessions/{session_id}/assistant/{kind}")
    def latest_output(session_id: str, kind: str, request: Request) -> dict[str, Any]:
        """Latest result of one kind for a session."""
        _session(session_id)
        if kind not in ASSISTANT_KINDS:
            raise HTTPException(status_code=404, detail=f"unknown assistant kind: {kind}")
        rows = store.list_assistant_outputs(session_id=session_id, kind=kind, limit=1)
        if not rows:
            raise HTTPException(status_code=404, detail="assistant output is not generated yet")
        return _output(rows[0])

    @router.get("/assistant/{output_id}")
    def output_by_id(output_id: str, request: Request) -> dict[str, Any]:
        """Retrieve a standalone design draft (or any saved result)."""
        row = store.get_assistant_output(output_id)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown assistant output")
        return _output(row)

    return router
