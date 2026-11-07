import { useEffect, useMemo, useState } from "react";

import { api } from "../api/client";
import type { SkillDetail, SkillItem } from "../api/types";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { Icon } from "../components/Icons";
import { actions } from "../store/appStore";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { PageHeader } from "../ui/PageHeader";
import { Toolbar } from "../ui/Toolbar";

import "./SkillsView.css";

type SourceFilter = "all" | "bundled" | "user";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function sourceLabel(skill: SkillItem): string {
  return skill.source === "user" ? "мой" : "встроенный";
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
    <div className="sv-modal-scrim" role="presentation" onClick={onClose}>
      <div
        className="sv-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="skill-editor-title"
        onClick={(event) => event.stopPropagation()}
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

export function SkillsView() {
  const [skills, setSkills] = useState<SkillItem[]>([]);
  const [roots, setRoots] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [source, setSource] = useState<SourceFilter>("all");
  const [selected, setSelected] = useState<string | null>(null);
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
        if (!selected && response.skills[0]) setSelected(response.skills[0].name);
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
    // selected is intentionally not a dependency: the first load picks one.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reloadKey]);

  useEffect(() => {
    if (!selected) {
      setDetail(null);
      return;
    }
    let active = true;
    setDetailLoading(true);
    void api
      .skill(selected)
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
  }, [selected]);

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return skills.filter((skill) => {
      if (source !== "all" && skill.source !== source) return false;
      if (!needle) return true;
      return [skill.name, skill.description, skill.when, ...skill.pipelines].some((field) =>
        field.toLowerCase().includes(needle),
      );
    });
  }, [skills, query, source]);

  const toggle = async (skill: SkillItem) => {
    setBusy(skill.name);
    try {
      const updated = await api.toggleSkill(skill.name, !skill.enabled);
      setSkills((previous) =>
        previous.map((item) => (item.name === updated.name ? updated : item)),
      );
      if (detail?.name === updated.name) setDetail(updated);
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
      if (selected === skill.name) setSelected(null);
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
    setSelected(value.name);
    setDetail(value);
    setSkills((previous) => {
      const exists = previous.some((item) => item.name === value.name);
      return exists
        ? previous.map((item) => (item.name === value.name ? value : item))
        : [...previous, value].sort((a, b) => a.name.localeCompare(b.name));
    });
    setReloadKey((key) => key + 1);
    actions.toast(`Скилл ${value.name} сохранён`, "success");
  };

  const enabledCount = skills.filter((skill) => skill.enabled).length;

  return (
    <div className="content-wide sv">
      <PageHeader
        title="Скиллы"
        description="Знания, которые агент загружает по требованию: когда применять, какой пайплайн, параметры и ловушки. Выключенный скилл остаётся в файлах, но не попадает в контекст."
        actions={
          <Button variant="primary" onClick={() => setEditor({})}>
            <Icon name="plus" size={14} /> Новый скилл
          </Button>
        }
      />
      <Toolbar
        end={
          <span className="sv-count">
            {loading
              ? "Загружаю…"
              : `${filtered.length} из ${skills.length} · включено ${enabledCount}`}
          </span>
        }
      >
        <label className="sv-search">
          <Icon name="search" size={14} />
          <input
            value={query}
            placeholder="Поиск по имени, описанию, пайплайну…"
            aria-label="Поиск скиллов"
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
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
              data-active={source === value}
              aria-pressed={source === value}
              onClick={() => setSource(value)}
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
            <Button variant="secondary" onClick={() => setReloadKey((key) => key + 1)}>
              Повторить
            </Button>
          }
        />
      ) : loading ? (
        <div className="sv-skeletons" aria-hidden="true">
          {[0, 1, 2].map((index) => (
            <div className="skeleton sv-skeleton" key={index} />
          ))}
        </div>
      ) : filtered.length === 0 ? (
        <EmptyState
          title={skills.length === 0 ? "Скиллов пока нет" : "Ничего не найдено"}
          description={
            skills.length === 0
              ? "Создайте первый скилл: агент увидит его в каталоге и загрузит по требованию."
              : "Измените запрос или фильтр источника."
          }
          action={
            skills.length === 0 ? (
              <Button variant="primary" onClick={() => setEditor({})}>
                Новый скилл
              </Button>
            ) : (
              <Button
                variant="ghost"
                onClick={() => {
                  setQuery("");
                  setSource("all");
                }}
              >
                Сбросить фильтры
              </Button>
            )
          }
        />
      ) : (
        <div className="sv-layout">
          <ul className="sv-list" aria-label="Список скиллов">
            {filtered.map((skill) => (
              <li key={skill.name} className="sv-row" data-active={selected === skill.name}>
                <button
                  type="button"
                  className="sv-row-select"
                  onClick={() => setSelected(skill.name)}
                >
                  <span className="sv-row-main">
                    <span className="sv-row-title">
                      <span className="mono">{skill.name}</span>
                      <Badge tone={skill.source === "user" ? "run" : "neutral"}>
                        {sourceLabel(skill)}
                      </Badge>
                      {skill.unknown_pipelines.length > 0 ? (
                        <Badge tone="wait" title="Пайплайны отсутствуют в этой сборке">
                          нет пайплайна
                        </Badge>
                      ) : null}
                    </span>
                    <span className="sv-row-desc">{skill.description || "без описания"}</span>
                    {skill.pipelines.length > 0 ? (
                      <span className="sv-row-pipes">
                        {skill.pipelines.map((pipeline) => (
                          <span className="sv-pipe mono" key={pipeline}>
                            {pipeline}
                          </span>
                        ))}
                      </span>
                    ) : null}
                  </span>
                </button>
                <button
                  type="button"
                  className="sv-switch"
                  role="switch"
                  aria-checked={skill.enabled}
                  aria-label={`Скилл ${skill.name} ${skill.enabled ? "включён" : "выключен"}`}
                  data-on={skill.enabled}
                  data-busy={busy === skill.name}
                  onClick={() => void toggle(skill)}
                >
                  <span className="sv-switch-knob" />
                </button>
              </li>
            ))}
          </ul>

          <section className="sv-detail" aria-live="polite">
            {detailLoading ? (
              <div className="skeleton sv-detail-skeleton" />
            ) : detail ? (
              <>
                <header className="sv-detail-head">
                  <div>
                    <h2 className="mono">{detail.name}</h2>
                    <p className="sv-detail-desc">{detail.description}</p>
                  </div>
                  <div className="sv-detail-actions">
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => setEditor({ skill: detail })}
                      disabled={detail.source !== "user"}
                      title={
                        detail.source === "user"
                          ? "Редактировать скилл"
                          : "Встроенный скилл только для чтения"
                      }
                    >
                      Редактировать
                    </Button>
                    <Button
                      variant="danger"
                      size="sm"
                      disabled={detail.source !== "user" || busy === detail.name}
                      onClick={() => setConfirmDelete(detail)}
                    >
                      Удалить
                    </Button>
                  </div>
                </header>
                <dl className="sv-meta">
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
                    Скилл ссылается на отсутствующие пайплайны:{" "}
                    {detail.unknown_pipelines.join(", ")}. В каталог агента он не попадёт.
                  </p>
                ) : null}
                <pre className="sv-body">{detail.body}</pre>
              </>
            ) : (
              <EmptyState
                compact
                title="Выберите скилл"
                description="Слева — каталог, здесь появится текст и параметры."
              />
            )}
          </section>
        </div>
      )}
      <p className="sv-roots">
        Встроенные: <span className="mono">{roots.bundled ?? "—"}</span> · Мои:{" "}
        <span className="mono">{roots.user ?? "—"}</span>
      </p>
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
