import { artifactPath } from "../api/client";
import type { ArtifactItem } from "../api/types";
import { Icon } from "../components/Icons";
import { formatBytes } from "../lib/format";
import { Badge } from "../ui/Badge";
import { buttonClassName } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";

import "./ArtifactsPanel.css";

const ARTIFACT_LABELS: Record<string, string> = {
  report: "Отчёт",
  trace: "Nextflow trace",
  nextflow_trace: "Nextflow trace",
  ro_crate: "RO-Crate",
  log: "Лог",
};

function artifactLabel(kind: string): string {
  return ARTIFACT_LABELS[kind] ?? kind;
}

export function ArtifactsPanel({
  sessionId,
  artifacts,
}: {
  sessionId: string | null;
  artifacts: ArtifactItem[];
}) {
  return (
    <aside className="panel artifacts-panel" aria-labelledby="artifacts-title">
      <div className="panel-head artifacts-head">
        <h2 className="artifacts-title" id="artifacts-title">
          Артефакты
        </h2>
        {sessionId && artifacts.length > 0 ? (
          <Badge className="artifacts-count">{artifacts.length}</Badge>
        ) : null}
      </div>

      {!sessionId || artifacts.length === 0 ? (
        <EmptyState
          compact
          className="artifacts-empty"
          title="Артефактов пока нет"
          description={
            sessionId
              ? "Файлы появятся после запуска процессов."
              : "Откройте анализ, чтобы увидеть его файлы."
          }
        />
      ) : (
        <ul className="artifact-list">
          {artifacts.map((artifact) => {
            const label = artifactLabel(artifact.kind);
            return (
              <li className="artifact-item" key={`${artifact.kind}-${artifact.key}`}>
                <div className="artifact-text">
                  <span className="artifact-label">{label}</span>
                  <span className="artifact-key mono" title={artifact.key}>
                    {artifact.key}
                  </span>
                </div>
                <div className="artifact-side">
                  <span className="artifact-size mono">{formatBytes(artifact.size)}</span>
                  {artifact.exists ? (
                    <a
                      className={buttonClassName({ variant: "ghost", size: "sm" })}
                      href={artifactPath(sessionId, artifact.key)}
                      download={artifact.key.split("/").pop() ?? "artifact"}
                    >
                      <Icon name="download" size={14} />
                      Скачать
                    </a>
                  ) : (
                    <Badge tone="idle">нет на диске</Badge>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </aside>
  );
}
