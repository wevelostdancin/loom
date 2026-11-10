import { useEffect, useState } from "react";

import { api } from "../api/client";
import type { SessionSkillView } from "../api/types";
import { actions } from "../store/appStore";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";

import "./SessionSkillsPanel.css";

export type SessionSkillsStatus = "loading" | "ready" | "error";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * The value a reset returns the row to.
 *
 * A pinned skill is the team default and a required one is enforced: both are
 * on unless the session says otherwise, so "по умолчанию" means "on" for them
 * and the global flag for everyone else.
 */
export function sessionDefaultEnabled(skill: SessionSkillView): boolean {
  return skill.required || skill.pinned || skill.enabled;
}

/** The effective value one switch click asks for. */
export function sessionToggleEnabled(skill: SessionSkillView): boolean {
  return !skill.effective_enabled;
}

/** Fold one updated row back into the list without re-fetching everything. */
export function replaceSessionSkill(
  skills: readonly SessionSkillView[],
  updated: SessionSkillView,
): SessionSkillView[] {
  return skills.map((skill) => (skill.name === updated.name ? updated : skill));
}

/**
 * Toggle one skill inside one session. A required skill is enforced: the
 * server answers 409, so the panel never sends the request.
 */
export async function applySessionSkillToggle(
  sessionId: string,
  skill: SessionSkillView,
  call: (
    sessionId: string,
    name: string,
    enabled: boolean,
  ) => Promise<SessionSkillView> = api.setSessionSkill,
): Promise<SessionSkillView | null> {
  if (skill.required) return null;
  return call(sessionId, skill.name, sessionToggleEnabled(skill));
}

/** Return one session row to the deployment default. */
export async function applySessionSkillReset(
  sessionId: string,
  skill: SessionSkillView,
  call: (
    sessionId: string,
    name: string,
    enabled: boolean,
  ) => Promise<SessionSkillView> = api.setSessionSkill,
): Promise<SessionSkillView> {
  return call(sessionId, skill.name, sessionDefaultEnabled(skill));
}

function SessionSkillRow({
  skill,
  busy,
  onToggle,
  onReset,
}: {
  skill: SessionSkillView;
  busy: string | null;
  onToggle: (skill: SessionSkillView) => void;
  onReset: (skill: SessionSkillView) => void;
}) {
  const inherited = skill.session_override === null;
  const differs = skill.effective_enabled !== skill.enabled;
  const switchLabel = skill.required
    ? `Скилл ${skill.name}: обязательный, в сессии выключить нельзя`
    : `Скилл ${skill.name} в этой сессии ${skill.effective_enabled ? "включён" : "выключен"}`;

  return (
    <li
      className="ssp-row"
      data-required={skill.required}
      data-on={skill.effective_enabled}
      data-busy={busy === skill.name}
    >
      <div className="ssp-row-main">
        <span className="ssp-row-title">
          <span className="mono ssp-name">{skill.name}</span>
          {skill.required ? <Badge tone="wait">обязательный</Badge> : null}
          {skill.pinned && !skill.required ? <Badge tone="idle">закреплён</Badge> : null}
          {differs ? (
            <Badge
              tone="neutral"
              title={
                skill.effective_enabled
                  ? "В сессии включён, хотя глобально выключен"
                  : "В сессии выключен, хотя глобально включён"
              }
            >
              {skill.effective_enabled ? "глобально выключен" : "глобально включён"}
            </Badge>
          ) : null}
        </span>
        <span className="ssp-row-meta">{skill.description || "без описания"}</span>
        <span className="ssp-row-foot">
          {inherited ? (
            <span className="ssp-default">по умолчанию</span>
          ) : (
            <button
              type="button"
              className="ssp-reset"
              aria-label={`Сбросить скилл ${skill.name} к значению по умолчанию`}
              title="Вернуть значение по умолчанию"
              disabled={busy === skill.name}
              onClick={() => onReset(skill)}
            >
              по умолчанию
            </button>
          )}
        </span>
      </div>
      <button
        type="button"
        className="ssp-switch"
        role="switch"
        aria-checked={skill.effective_enabled}
        aria-label={switchLabel}
        title={
          skill.required
            ? "Обязательный скилл: его нельзя выключить в сессии"
            : "Включить или выключить скилл в этой сессии"
        }
        data-on={skill.effective_enabled}
        data-busy={busy === skill.name}
        disabled={skill.required || busy === skill.name}
        onClick={() => onToggle(skill)}
      >
        <span className="ssp-switch-knob" />
      </button>
    </li>
  );
}

export interface SessionSkillsBodyProps {
  status: SessionSkillsStatus;
  skills: readonly SessionSkillView[];
  error: string | null;
  busy: string | null;
  onToggle: (skill: SessionSkillView) => void;
  onReset: (skill: SessionSkillView) => void;
  onRetry: () => void;
}

/** The panel body: loading, empty, error and the rows. */
export function SessionSkillsBody({
  status,
  skills,
  error,
  busy,
  onToggle,
  onReset,
  onRetry,
}: SessionSkillsBodyProps) {
  return (
    <div className="ssp">
      <p className="ssp-hint">
        Настройки этой сессии. Выключенный скилл остаётся в файлах, но агент его не видит.
      </p>
      {status === "error" ? (
        <EmptyState
          compact
          tone="error"
          title="Не удалось загрузить скиллы сессии"
          description={error ?? undefined}
          action={
            <Button variant="secondary" size="sm" onClick={onRetry}>
              Повторить
            </Button>
          }
        />
      ) : status === "loading" ? (
        <div className="ssp-skeletons" aria-hidden="true">
          {[0, 1, 2].map((index) => (
            <div className="skeleton ssp-skeleton" key={index} />
          ))}
        </div>
      ) : skills.length === 0 ? (
        <p className="ssp-empty">Скиллов пока нет.</p>
      ) : (
        <ul className="ssp-list" aria-label="Скиллы сессии">
          {skills.map((skill) => (
            <SessionSkillRow
              key={skill.name}
              skill={skill}
              busy={busy}
              onToggle={onToggle}
              onReset={onReset}
            />
          ))}
        </ul>
      )}
    </div>
  );
}

/**
 * Per-session skills (spec §A): the deployment policy on the left, the
 * project's own overrides here. Rendered only when a session is open.
 */
export function SessionSkillsPanel({ sessionId }: { sessionId: string }) {
  const [status, setStatus] = useState<SessionSkillsStatus>("loading");
  const [skills, setSkills] = useState<SessionSkillView[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    if (!sessionId) {
      setSkills([]);
      setStatus("ready");
      return;
    }
    let active = true;
    setStatus("loading");
    setError(null);
    void api
      .sessionSkills(sessionId)
      .then((response) => {
        if (!active) return;
        setSkills(response.skills);
        setStatus("ready");
      })
      .catch((cause) => {
        if (!active) return;
        setError(errorMessage(cause));
        setStatus("error");
      });
    return () => {
      active = false;
    };
  }, [sessionId, reloadKey]);

  if (!sessionId) return null;

  const toggle = async (skill: SessionSkillView) => {
    setBusy(skill.name);
    try {
      const updated = await applySessionSkillToggle(sessionId, skill);
      if (updated) setSkills((previous) => replaceSessionSkill(previous, updated));
    } catch (cause) {
      actions.toast(errorMessage(cause), "error");
    } finally {
      setBusy(null);
    }
  };

  const reset = async (skill: SessionSkillView) => {
    setBusy(skill.name);
    try {
      const updated = await applySessionSkillReset(sessionId, skill);
      setSkills((previous) => replaceSessionSkill(previous, updated));
    } catch (cause) {
      actions.toast(errorMessage(cause), "error");
    } finally {
      setBusy(null);
    }
  };

  return (
    <SessionSkillsBody
      status={status}
      skills={skills}
      error={error}
      busy={busy}
      onToggle={(skill) => void toggle(skill)}
      onReset={(skill) => void reset(skill)}
      onRetry={() => setReloadKey((key) => key + 1)}
    />
  );
}
