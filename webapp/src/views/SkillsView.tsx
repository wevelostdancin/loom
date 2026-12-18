import { useEffect, useMemo, useState } from "react";

import { api } from "../api/client";
import type { SkillDetail, SkillItem, SkillPolicyInput } from "../api/types";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { Icon } from "../components/Icons";
import { actions } from "../store/appStore";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { PageHeader } from "../ui/PageHeader";
import { Toolbar } from "../ui/Toolbar";

import "./SkillsView.css";

export type SourceFilter = "all" | "bundled" | "user";

/** One global policy change the catalog can send. */
export type SkillPolicyAction = "pin" | "require";

/** The category chip that keeps every skill visible. */
export const ALL_CATEGORIES = "all";

export interface SkillFilters {
  query: string;
  category: string;
  source: SourceFilter;
}

export const DEFAULT_FILTERS: SkillFilters = {
  query: "",
  category: ALL_CATEGORIES,
  source: "all",
};

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

export function sourceLabel(skill: SkillItem): string {
  return skill.source === "user" ? "мой" : "встроенный";
}

/**
 * Narrow the catalog. The search box covers what the agent matches on — the
 * name, the description and the "when" hint — not the pipelines (a pipeline
 * filter would hide a skill whose pipeline is missing from this build).
 */
export function filterSkills(skills: readonly SkillItem[], filters: SkillFilters): SkillItem[] {
  const needle = filters.query.trim().toLowerCase();
  return skills.filter((skill) => {
    if (filters.source !== "all" && skill.source !== filters.source) return false;
    if (filters.category !== ALL_CATEGORIES && skill.category !== filters.category) return false;
    if (!needle) return true;
    return [skill.name, skill.description, skill.when].some((field) =>
      field.toLowerCase().includes(needle),
    );
  });
}

/** Category chips: one per distinct slug, alphabetical. */
export function skillCategories(skills: readonly SkillItem[]): string[] {
  return Array.from(new Set(skills.map((skill) => skill.category || "general"))).sort((a, b) =>
    a.localeCompare(b),
  );
}

/**
 * The policy patch one click sends.
 *
 * Pinning a disabled skill enables it (pinned is the team default); required
 * is the strong flag and the server derives enabled+pinned from it.
 */
export function skillPolicyPatch(skill: SkillItem, action: SkillPolicyAction): SkillPolicyInput {
  if (action === "pin") {
    return skill.pinned ? { pinned: false } : { pinned: true, enabled: true };
  }
  return { required: !skill.required };
}

/** Apply one global policy change; `call` is injectable for tests. */
export async function applySkillPolicy(
  skill: SkillItem,
  action: SkillPolicyAction,
  call: (name: string, body: SkillPolicyInput) => Promise<SkillDetail> = api.setSkillPolicy,
): Promise<SkillDetail> {
  return call(skill.name, skillPolicyPatch(skill, action));
}

function SkillEditor({
  skill,
  onClose,
  onSaved,
}: {
  skill?: SkillDetail;
  onClose: () => void;
  onSaved: (saved: SkillDetail) => void;
}) {
  const [name, setName] = useState(skill?.name ?? "");
  const [description, setDescription] = useState(skill?.description ?? "");
  const [when, setWhen] = useState(skill?.when ?? "");
  const [pipelines, setPipelines] = useState((skill?.pipelines ?? []).join(", "));
  const [version, setVersion] = useState(skill?.version ?? "1");
  const [body, setBody] = useState(
    skill?.body ?? "# Когда применять\n\n# Что запускать\n\n# Ловушки\n",
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    if (!name.trim() || !description.trim() || !body.trim()) {
      setError("Имя, описание и текст скилла обязательны.");
      return;
    }
    setBusy(true);
    setError(null);
    const parsed = pipelines
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
    try {
      const saved = skill
        ? await api.updateSkill(skill.name, {
            description: description.trim(),
            when: when.trim(),
            pipelines: parsed,
            version: version.trim() || "1",
            body,
          })
        : await api.createSkill({
            name: name.trim(),
            description: description.trim(),
            when: when.trim(),
            pipelines: parsed,
            version: version.trim() || "1",
            body,
          });
      onSaved(saved);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  };

  return (
    // Pointer-only dismissal, as in the command palette: the modal handles
    // Escape and a presentation scrim must not take focus.
    <div
      className="sv-modal-scrim"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className="sv-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="skill-editor-title"
      >
        <header className="sv-modal-head">
          <h2 id="skill-editor-title">{skill ? "Редактировать скилл" : "Новый скилл"}</h2>
          <button type="button" className="icon-btn" aria-label="Закрыть" onClick={onClose}>
            <Icon name="close" size={14} />
          </button>
        </header>
        <div className="sv-form">
          <label className="sv-field">
            <span>Имя (латиница, дефисы)</span>
            <input
              value={name}
              disabled={Boolean(skill)}
              placeholder="my-qc-recipe"
              onChange={(event) => setName(event.target.value)}
            />
          </label>
          <label className="sv-field">
            <span>Описание</span>
            <input
              value={description}
              placeholder="Что делает скилл, одной фразой"
              onChange={(event) => setDescription(event.target.value)}
            />
          </label>
          <label className="sv-field">
            <span>Когда применять</span>
            <input
              value={when}
              placeholder="FASTQ, короткие риды, перед сборкой"
              onChange={(event) => setWhen(event.target.value)}
            />
          </label>
          <div className="sv-form-row">
            <label className="sv-field">
              <span>Пайплайны (через запятую)</span>
              <input
                value={pipelines}
                placeholder="fastq-qc-local, bacass"
                onChange={(event) => setPipelines(event.target.value)}
              />
            </label>
            <label className="sv-field sv-field-version">
              <span>Версия</span>
              <input value={version} onChange={(event) => setVersion(event.target.value)} />
            </label>
          </div>
          <label className="sv-field">
            <span>Текст скилла (Markdown)</span>
            <textarea
              className="sv-body-input"
              value={body}
              rows={12}
              onChange={(event) => setBody(event.target.value)}
            />
          </label>
          {error ? <p className="sv-error">{error}</p> : null}
        </div>
        <footer className="sv-modal-actions">
          <Button variant="ghost" onClick={onClose} disabled={busy}>
            Отмена
          </Button>
          <Button variant="primary" onClick={() => void submit()} disabled={busy}>
            {busy ? "Сохраняю…" : skill ? "Сохранить" : "Создать"}
          </Button>
        </footer>
      </div>
    </div>
  );
}

/** The markdown body of one skill, opened from a card. */
export function SkillPreviewDialog({
  name,
  detail,
  loading,
  busy,
  onClose,
  onEdit,
  onDelete,
}: {
  name: string;
  detail: SkillDetail | null;
  loading: boolean;
  busy: string | null;
  onClose: () => void;
  onEdit: (skill: SkillDetail) => void;
  onDelete: (skill: SkillDetail) => void;
}) {
  return (
    // Pointer-only dismissal, as in the command palette: the modal handles
    // Escape and a presentation scrim must not take focus.
    <div
      className="sv-modal-scrim"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className="sv-modal sv-preview"
        role="dialog"
        aria-modal="true"
        aria-labelledby="skill-preview-title"
      >
        <header className="sv-modal-head">
          <h2 id="skill-preview-title" className="mono">
            {name}
          </h2>
          <button
            type="button"
            className="icon-btn"
            aria-label="Закрыть"
            onClick={onClose}
            autoFocus
          >
            <Icon name="close" size={14} />
          </button>
        </header>
        <div className="sv-preview-body">
          {loading ? (
            <div className="skeleton sv-preview-skeleton" />
          ) : detail ? (
            <>
              <p className="sv-preview-desc">{detail.description || "без описания"}</p>
              <dl className="sv-meta">
                <div>
                  <dt>Категория</dt>
                  <dd className="mono">{detail.category || "general"}</dd>
                </div>
                <div>
                  <dt>Источник</dt>
                  <dd>{sourceLabel(detail)}</dd>
                </div>
                <div>
                  <dt>Когда</dt>
                  <dd>{detail.when || "—"}</dd>
                </div>
                <div>
                  <dt>Версия</dt>
                  <dd>{detail.version || "—"}</dd>
                </div>
                <div>
                  <dt>Пайплайны</dt>
                  <dd>{detail.pipelines.join(", ") || "—"}</dd>
                </div>
                <div>
                  <dt>Путь</dt>
                  <dd className="mono sv-path">{detail.path}</dd>
                </div>
              </dl>
              {detail.unknown_pipelines.length > 0 ? (
                <p className="sv-warning">
                  Скилл ссылается на отсутствующие пайплайны: {detail.unknown_pipelines.join(", ")}.
                  В каталог агента он не попадёт.
                </p>
              ) : null}
              <pre className="sv-body">{detail.body}</pre>
            </>
          ) : (
            <p className="sv-empty">Не удалось загрузить текст скилла.</p>
          )}
        </div>
        <footer className="sv-modal-actions">
          {detail && detail.source === "user" ? (
            <>
              <Button
                variant="danger"
                size="sm"
                disabled={busy === detail.name}
                onClick={() => onDelete(detail)}
              >
                Удалить
              </Button>
              <Button variant="secondary" size="sm" onClick={() => onEdit(detail)}>
                Редактировать
              </Button>
            </>
          ) : detail ? (
            <p className="sv-readonly">Встроенный скилл только для чтения.</p>
          ) : null}
          <Button variant="ghost" onClick={onClose}>
            Закрыть
          </Button>
        </footer>
      </div>
    </div>
  );
}

function SkillCard({
  skill,
  busy,
  onPreview,
  onToggle,
  onPolicy,
}: {
  skill: SkillItem;
  busy: string | null;
  onPreview: (name: string) => void;
  onToggle: (skill: SkillItem) => void;
  onPolicy: (skill: SkillItem, action: SkillPolicyAction) => void;
}) {
  const pinLabel = skill.pinned ? `Открепить скилл ${skill.name}` : `Закрепить скилл ${skill.name}`;
  const pinTitle = skill.required
    ? "Обязательный скилл всегда закреплён — сначала снимите обязательность"
    : skill.pinned
      ? "Открепить: скилл перестанет включаться по умолчанию"
      : "Закрепить: скилл включается по умолчанию во всех сессиях";
  const requireLabel = skill.required
    ? `Обязательный: скилл ${skill.name}, снять обязательность`
    : `Обязательный: сделать скилл ${skill.name} обязательным`;
  const requireTitle = skill.required
    ? "Нажмите, чтобы снять обязательность"
    : "Обязательный скилл всегда включён и не выключается ни глобально, ни в сессии";
  const switchLabel = skill.required
    ? `Скилл ${skill.name}: обязательный, выключить нельзя`
    : `Скилл ${skill.name} ${skill.enabled ? "включён" : "выключен"}`;
  const switchTitle = skill.required
    ? "Обязательный скилл нельзя выключить — сначала снимите обязательность"
    : undefined;

  return (
    <li className="sv-card" data-enabled={skill.enabled}>
      {/* The whole card is the button, so its accessible name is its visible
          text: a labelledby pointing at the name alone would hide the when and
          the badges from assistive tech (axe label-content-name-mismatch). */}
      <button type="button" className="sv-card-open" onClick={() => onPreview(skill.name)}>
        <span className="sv-card-head">
          <span className="mono sv-card-name">{skill.name}</span>
        </span>
        <span className="sv-card-desc">{skill.description || "без описания"}</span>
        {skill.when ? <span className="sv-card-when">{skill.when}</span> : null}
        <span className="sv-card-badges">
          <Badge tone="neutral" className="mono">
            {skill.category || "general"}
          </Badge>
          <Badge tone={skill.source === "user" ? "run" : "neutral"}>{sourceLabel(skill)}</Badge>
          <Badge tone="neutral" className="mono">
            v{skill.version || "—"}
          </Badge>
          {skill.required ? <Badge tone="wait">обязательный</Badge> : null}
          {skill.pinned && !skill.required ? <Badge tone="idle">закреплён</Badge> : null}
          {skill.unknown_pipelines.length > 0 ? (
            <Badge tone="wait" title="Пайплайны отсутствуют в этой сборке">
              нет пайплайна
            </Badge>
          ) : null}
        </span>
        {skill.pipelines.length > 0 ? (
          <span className="sv-card-pipes">
            {skill.pipelines.map((pipeline) => (
              <span className="sv-pipe mono" key={pipeline}>
                {pipeline}
              </span>
            ))}
          </span>
        ) : null}
      </button>
      {skill.required ? (
        <p className="sv-card-note">
          Обязательный скилл всегда включён. Снимите обязательность, чтобы выключить.
        </p>
      ) : null}
      <footer className="sv-card-actions">
        <button
          type="button"
          className="sv-pin"
          aria-pressed={skill.pinned}
          aria-label={pinLabel}
          title={pinTitle}
          data-on={skill.pinned}
          disabled={skill.required}
          onClick={() => onPolicy(skill, "pin")}
        >
          <Icon name="pin" size={14} />
        </button>
        <button
          type="button"
          className="sv-required-toggle"
          aria-pressed={skill.required}
          aria-label={requireLabel}
          title={requireTitle}
          data-on={skill.required}
          onClick={() => onPolicy(skill, "require")}
        >
          Обязательный
        </button>
        <span className="sv-card-state">{skill.enabled ? "включён" : "выключен"}</span>
        <button
          type="button"
          className="sv-switch"
          role="switch"
          aria-checked={skill.enabled}
          aria-label={switchLabel}
          title={switchTitle}
          data-on={skill.enabled}
          data-busy={busy === skill.name}
          disabled={skill.required || busy === skill.name}
          onClick={() => onToggle(skill)}
        >
          <span className="sv-switch-knob" />
        </button>
      </footer>
    </li>
  );
}

export interface SkillsCatalogProps {
  skills: readonly SkillItem[];
  visible: readonly SkillItem[];
  categories: readonly string[];
  filters: SkillFilters;
  loading: boolean;
  error: string | null;
  busy: string | null;
  onFilters: (next: SkillFilters) => void;
  onPreview: (name: string) => void;
  onToggle: (skill: SkillItem) => void;
  onPolicy: (skill: SkillItem, action: SkillPolicyAction) => void;
  onRetry: () => void;
  onCreate: () => void;
}

/** The catalog region: filters, result count and the card grid. */
export function SkillsCatalog({
  skills,
  visible,
  categories,
  filters,
  loading,
  error,
  busy,
  onFilters,
  onPreview,
  onToggle,
  onPolicy,
  onRetry,
  onCreate,
}: SkillsCatalogProps) {
  const enabledCount = skills.filter((skill) => skill.enabled).length;
  const count = loading
    ? "Загружаю…"
    : `${visible.length} из ${skills.length} · включено ${enabledCount}`;

  return (
    <>
      <Toolbar
        end={
          <span className="sv-count" aria-live="polite">
            {count}
          </span>
        }
      >
        <label className="sv-search">
          <Icon name="search" size={14} />
          <input
            value={filters.query}
            placeholder="Поиск по имени, описанию, когда…"
            aria-label="Поиск скиллов"
            onChange={(event) => onFilters({ ...filters, query: event.target.value })}
          />
        </label>
        <div className="sv-filters" role="group" aria-label="Категории скиллов">
          {[ALL_CATEGORIES, ...categories].map((value) => (
            <button
              key={value}
              type="button"
              className="filter-chip"
              data-active={filters.category === value}
              aria-pressed={filters.category === value}
              onClick={() => onFilters({ ...filters, category: value })}
            >
              {value === ALL_CATEGORIES ? "все" : value}
            </button>
          ))}
        </div>
        <div className="sv-filters" role="group" aria-label="Источник скиллов">
          {(
            [
              ["all", "Все"],
              ["bundled", "Встроенные"],
              ["user", "Мои"],
            ] as const
          ).map(([value, label]) => (
            <button
              key={value}
              type="button"
              className="filter-chip"
              data-active={filters.source === value}
              aria-pressed={filters.source === value}
              onClick={() => onFilters({ ...filters, source: value })}
            >
              {label}
            </button>
          ))}
        </div>
      </Toolbar>

      {error ? (
        <EmptyState
          title="Не удалось загрузить скиллы"
          description={error}
          tone="error"
          action={
            <Button variant="secondary" onClick={onRetry}>
              Повторить
            </Button>
          }
        />
      ) : loading ? (
        <div className="sv-skeletons" aria-hidden="true">
          {[0, 1, 2, 3].map((index) => (
            <div className="skeleton sv-skeleton" key={index} />
          ))}
        </div>
      ) : visible.length === 0 ? (
        <EmptyState
          title={skills.length === 0 ? "Скиллов пока нет" : "Ничего не найдено"}
          description={
            skills.length === 0
              ? "Создайте первый скилл: агент увидит его в каталоге и загрузит по требованию."
              : "Измените запрос или фильтры категории и источника."
          }
          action={
            skills.length === 0 ? (
              <Button variant="primary" onClick={onCreate}>
                Новый скилл
              </Button>
            ) : (
              <Button variant="ghost" onClick={() => onFilters(DEFAULT_FILTERS)}>
                Сбросить фильтры
              </Button>
            )
          }
        />
      ) : (
        <ul className="sv-grid" aria-label="Каталог скиллов">
          {visible.map((skill) => (
            <SkillCard
              key={skill.name}
              skill={skill}
              busy={busy}
              onPreview={onPreview}
              onToggle={onToggle}
              onPolicy={onPolicy}
            />
          ))}
        </ul>
      )}
    </>
  );
}

export function SkillsView() {
  const [skills, setSkills] = useState<SkillItem[]>([]);
  const [roots, setRoots] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [filters, setFilters] = useState<SkillFilters>(DEFAULT_FILTERS);
  const [previewName, setPreviewName] = useState<string | null>(null);
  const [detail, setDetail] = useState<SkillDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [editor, setEditor] = useState<{ skill?: SkillDetail } | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<SkillDetail | null>(null);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    void api
      .skills()
      .then((response) => {
        if (!active) return;
        setSkills(response.skills);
        setRoots(response.roots);
      })
      .catch((cause) => {
        if (active) setError(errorMessage(cause));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [reloadKey]);

  useEffect(() => {
    if (!previewName) {
      setDetail(null);
      return;
    }
    let active = true;
    setDetailLoading(true);
    void api
      .skill(previewName)
      .then((value) => {
        if (active) setDetail(value);
      })
      .catch((cause) => {
        if (active) actions.toast(errorMessage(cause), "error");
      })
      .finally(() => {
        if (active) setDetailLoading(false);
      });
    return () => {
      active = false;
    };
  }, [previewName]);

  // Escape closes the topmost dialog; a modal that traps the keyboard needs
  // a way out that does not depend on finding the close button.
  useEffect(() => {
    if (!previewName && !editor) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.stopPropagation();
      if (editor) setEditor(null);
      else setPreviewName(null);
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [previewName, editor]);

  const visible = useMemo(() => filterSkills(skills, filters), [skills, filters]);
  const categories = useMemo(() => skillCategories(skills), [skills]);

  const merge = (updated: SkillItem) => {
    setSkills((previous) => previous.map((item) => (item.name === updated.name ? updated : item)));
    setDetail((previous) =>
      previous && previous.name === updated.name ? { ...previous, ...updated } : previous,
    );
  };

  const toggle = async (skill: SkillItem) => {
    setBusy(skill.name);
    try {
      merge(await api.toggleSkill(skill.name, !skill.enabled));
    } catch (cause) {
      actions.toast(errorMessage(cause), "error");
    } finally {
      setBusy(null);
    }
  };

  const policy = async (skill: SkillItem, action: SkillPolicyAction) => {
    // The controls are disabled for a required skill; the guard keeps a stale
    // render from sending the 409 the server would reject anyway.
    if (skill.required && action === "pin") return;
    setBusy(skill.name);
    try {
      merge(await applySkillPolicy(skill, action));
      actions.toast(
        action === "pin"
          ? skill.pinned
            ? `Скилл ${skill.name} откреплён`
            : `Скилл ${skill.name} закреплён`
          : skill.required
            ? `Скилл ${skill.name} больше не обязательный`
            : `Скилл ${skill.name} обязательный`,
        "success",
      );
    } catch (cause) {
      actions.toast(errorMessage(cause), "error");
    } finally {
      setBusy(null);
    }
  };

  const remove = async (skill: SkillDetail) => {
    setBusy(skill.name);
    try {
      await api.deleteSkill(skill.name);
      setSkills((previous) => previous.filter((item) => item.name !== skill.name));
      if (previewName === skill.name) {
        setPreviewName(null);
        setDetail(null);
      }
      actions.toast(`Скилл ${skill.name} перемещён в корзину`, "success");
    } catch (cause) {
      actions.toast(errorMessage(cause), "error");
    } finally {
      setBusy(null);
      setConfirmDelete(null);
    }
  };

  const saved = (value: SkillDetail) => {
    setEditor(null);
    setPreviewName(value.name);
    setDetail(value);
    setSkills((previous) => {
      const exists = previous.some((item) => item.name === value.name);
      return exists
        ? previous.map((item) => (item.name === value.name ? value : item))
        : [...previous, value].sort((a, b) => a.name.localeCompare(b.name));
    });
    actions.toast(`Скилл ${value.name} сохранён`, "success");
  };

  return (
    <div className="content-wide sv">
      <PageHeader
        title="Скиллы"
        description="Знания, которые агент загружает по требованию. Закреплённый скилл включён по умолчанию, обязательный — всегда. Выключенный остаётся в файлах, но не попадает в контекст."
        actions={
          <Button variant="primary" onClick={() => setEditor({})}>
            <Icon name="plus" size={14} /> Новый скилл
          </Button>
        }
      />
      <SkillsCatalog
        skills={skills}
        visible={visible}
        categories={categories}
        filters={filters}
        loading={loading}
        error={error}
        busy={busy}
        onFilters={setFilters}
        onPreview={setPreviewName}
        onToggle={(skill) => void toggle(skill)}
        onPolicy={(skill, action) => void policy(skill, action)}
        onRetry={() => setReloadKey((key) => key + 1)}
        onCreate={() => setEditor({})}
      />
      <p className="sv-roots">
        Встроенные: <span className="mono">{roots.bundled ?? "—"}</span> · Мои:{" "}
        <span className="mono">{roots.user ?? "—"}</span>
      </p>
      {previewName ? (
        <SkillPreviewDialog
          name={previewName}
          detail={detail?.name === previewName ? detail : null}
          loading={detailLoading}
          busy={busy}
          onClose={() => setPreviewName(null)}
          onEdit={(skill) => setEditor({ skill })}
          onDelete={(skill) => setConfirmDelete(skill)}
        />
      ) : null}
      {editor ? (
        <SkillEditor skill={editor.skill} onClose={() => setEditor(null)} onSaved={saved} />
      ) : null}
      {confirmDelete ? (
        <ConfirmDialog
          title="Удалить скилл?"
          body={`Скилл ${confirmDelete.name} будет перемещён в корзину (${confirmDelete.path}). Агент перестанет его видеть.`}
          confirmLabel="Удалить"
          danger
          onCancel={() => setConfirmDelete(null)}
          onConfirm={() => void remove(confirmDelete)}
        />
      ) : null}
    </div>
  );
}
