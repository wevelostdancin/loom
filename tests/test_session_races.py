"""#plan-28 — регрессии P0-гонок жизненного цикла сессий (B1-B7).

Каждый тест описывает РЕЗУЛЬТАТ, который должен быть после исправления:
терминальный статус липкий, отмена из другого процесса не перезаписывается
финишем, а два approve на один gate дают ровно один драйв.

Два сервиса на одном SQLite-файле имитируют split api/worker (два процесса с
общей БД): у каждого свой connection, свой process-local ``_cancelled``.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any

import pytest

from loom.core.config import LoomConfig
from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore
from loom.store.store import TERMINAL_STATUSES


@pytest.fixture
def services(tmp_path):
    """Фабрика: каждый вызов — отдельный сервис/connection на одной БД."""
    db = str(tmp_path / "loom.db")
    made: list[SessionRunnerService] = []

    def make():
        config = LoomConfig(db_path=db)
        store = SessionStore(config.db_path)
        service = SessionRunnerService(store, config)
        made.append(service)
        return config, store, service

    yield make
    for service in made:
        service.shutdown(wait=False)


def _seed(store: SessionStore, sid: str = "s1", status: str = "running") -> None:
    store.create_session(sid, source="probe", task_text="races", mode="explore", runtime="agent")
    if status != "pending":
        store.update_status(sid, status)


def _quiet_finish(
    monkeypatch: pytest.MonkeyPatch,
    service: SessionRunnerService,
    *,
    on_finalize: Callable[[], None] | None = None,
) -> None:
    """Довести ``_finish`` до терминальной записи без диска/артефактов."""
    facts = SimpleNamespace(missing_evidence=lambda: [], done_blocker=lambda: None)

    def finalize(*_args: Any, **_kwargs: Any):
        if on_finalize is not None:
            on_finalize()
        return SimpleNamespace(facts=facts)

    monkeypatch.setattr(service, "_finalize_provenance", finalize)
    monkeypatch.setattr(service, "_provenance_artifacts", lambda *_a, **_k: True)
    monkeypatch.setattr(service, "_publish_accept_warnings", lambda *_a, **_k: None)


# -- B1/B6: таблица переходов и липкие терминальные статусы -------------------


@pytest.mark.parametrize("terminal", sorted(TERMINAL_STATUSES))
def test_update_status_never_overwrites_a_terminal_status(services, terminal: str) -> None:
    """done/failed/cancelled/refused не уходят ни в running, ни в done."""
    _config, store, _service = services()
    _seed(store, status="pending")
    store.update_status("s1", terminal)

    store.update_status("s1", "running")
    store.update_status("s1", "done")

    assert store.get_session("s1")["status"] == terminal


def test_update_status_rejects_an_illegal_live_transition(services) -> None:
    """running → pending — шаг назад по живому жизненному циклу."""
    _config, store, _service = services()
    _seed(store, status="running")

    store.update_status("s1", "pending")

    assert store.get_session("s1")["status"] == "running"


# -- B2/B6: финиш/фэйл другого процесса не перезаписывают cancel --------------


def test_finish_on_other_process_keeps_the_cancel(services, monkeypatch) -> None:
    """A отменил, B финиширует: cancelled должен устоять (S05)."""
    _, store_a, svc_a = services()
    _, store_b, svc_b = services()
    _seed(store_a, status="running")

    assert svc_a.cancel_session("s1") == "cancelled"
    _quiet_finish(monkeypatch, svc_b)
    svc_b._finish("s1", {}, (None, None, None))

    assert store_b.get_session("s1")["status"] == "cancelled"


def test_fail_on_other_process_keeps_the_cancel(services) -> None:
    """Тот же гон на error-ветке: cancel не становится failed (S06)."""
    _, store_a, svc_a = services()
    _, store_b, svc_b = services()
    _seed(store_a, status="running")

    assert svc_a.cancel_session("s1") == "cancelled"
    svc_b._fail_session("s1", RuntimeError("boom"))

    assert store_b.get_session("s1")["status"] == "cancelled"


# -- B3/B7: отмена в окне финализации не теряется -----------------------------


def test_cancel_during_finalization_is_not_lost(services, monkeypatch) -> None:
    """Отмена между cleanup и терминальной записью должна победить (S04)."""
    _, store, svc = services()
    _seed(store, status="running")
    svc._futures["s1"] = Future()  # локальный драйв ещё в полёте
    observed: dict[str, Any] = {}

    def on_finalize() -> None:
        # _finish НЕ должен был выбросить future до конца финализации,
        # иначе cancel_session не увидит драйв и не пометит отмену.
        observed["future_present"] = "s1" in svc._futures
        assert svc.cancel_session("s1") == "cancelled"

    _quiet_finish(monkeypatch, svc, on_finalize=on_finalize)
    svc._finish("s1", {}, (None, None, None))

    assert observed["future_present"] is True
    assert store.get_session("s1")["status"] == "cancelled"
    assert "s1" not in svc._futures  # финализация всё равно убирает ресурсы


# -- B4/B5: durable claim HITL gate -------------------------------------------


def test_two_approves_on_one_gate_drive_once(services, monkeypatch) -> None:
    """Два сервера принимают один gate: один 200 и один 409, один драйв (S08)."""
    _, store_a, svc_a = services()
    _, store_b, svc_b = services()
    _seed(store_a, status="waiting_hitl")
    store_a.set_pending("s1", "effect_approval", json.dumps({"tool": "bash"}))
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    submits: list[str] = []

    for store, service, tag in ((store_a, svc_a, "A"), (store_b, svc_b, "B")):
        original = store.get_pending
        fired = {"n": 0}

        def hooked(sid: str, _orig=original, _fired=fired) -> dict | None:
            if sid == "s1" and not _fired["n"]:
                _fired["n"] += 1
                barrier.wait(timeout=5)
            return _orig(sid)

        monkeypatch.setattr(store, "get_pending", hooked)
        monkeypatch.setattr(
            service,
            "_submit",
            lambda sid, mode, _tag=tag, **_kw: submits.append(f"{_tag}:{mode}"),
        )

    def approve(service: SessionRunnerService) -> None:
        try:
            service.approve("s1", "effect_approval")
            outcomes.append("200")
        except ValueError:
            outcomes.append("409")

    threads = [threading.Thread(target=approve, args=(svc,)) for svc in (svc_a, svc_b)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not any(thread.is_alive() for thread in threads)
    assert sorted(outcomes) == ["200", "409"]
    assert len(submits) == 1


def test_approve_after_cancel_does_not_revive_the_session(services, monkeypatch) -> None:
    """Cancel между чтением gate и approve не оживляет сессию (S07)."""
    _, store_a, svc_a = services()
    _, _store_b, svc_b = services()
    _seed(store_a, status="waiting_hitl")
    store_a.set_pending("s1", "effect_approval", json.dumps({"tool": "bash"}))
    submitted: list[Any] = []
    monkeypatch.setattr(svc_a, "_submit", lambda *a, **k: submitted.append(a))

    original = store_a.get_pending
    fired = {"n": 0}

    def hooked(sid: str) -> dict | None:
        row = original(sid)
        if sid == "s1" and not fired["n"]:
            fired["n"] += 1
            assert svc_b.cancel_session("s1") == "cancelled"
        return row  # approve видит gate до отмены

    monkeypatch.setattr(store_a, "get_pending", hooked)

    with pytest.raises(ValueError):
        svc_a.approve("s1", "effect_approval")

    assert store_a.get_session("s1")["status"] == "cancelled"
    assert submitted == []


@pytest.mark.parametrize("gate_type", ["effect_approval", "agent_question", "manual_review"])
def test_reject_after_cancel_does_not_submit_a_drive(services, monkeypatch, gate_type: str) -> None:
    """Отмена между _resolve_gate и CAS не ставит лишний драйв (ревью B4/B5)."""
    _, store_a, svc_a = services()
    _, _store_b, svc_b = services()
    _seed(store_a, status="waiting_hitl")
    store_a.set_pending("s1", gate_type, json.dumps({"tool": "bash"}))
    submitted: list[Any] = []
    monkeypatch.setattr(svc_a, "_submit", lambda *a, **k: submitted.append(a))

    original_resolve = svc_a._resolve_gate

    def resolve_then_cancel(session_id: str, decision: str) -> None:
        original_resolve(session_id, decision)
        # Другой процесс отменяет сессию после снятия gate, но до CAS.
        assert svc_b.cancel_session("s1") == "cancelled"

    monkeypatch.setattr(svc_a, "_resolve_gate", resolve_then_cancel)

    svc_a.reject("s1", gate_type, "нет")

    assert store_a.get_session("s1")["status"] == "cancelled"
    assert submitted == []


# -- сохранение нормальных сценариев -----------------------------------------


def test_continue_after_done_still_starts_a_new_turn(services, monkeypatch) -> None:
    """Явный follow-up — легальный рестарт, в отличие от approve."""
    _, store, svc = services()
    _seed(store, status="done")
    submitted: list[Any] = []
    monkeypatch.setattr(svc, "_submit", lambda *a, **k: submitted.append(a))

    svc.continue_session("s1", "ещё один вопрос")

    assert store.get_session("s1")["status"] == "running"
    assert len(submitted) == 1
