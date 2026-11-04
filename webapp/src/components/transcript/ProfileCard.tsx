import { memo } from "react";

import type { ProfileItem } from "../../lib/transcript/group";

const KIND_LABEL: Record<string, string> = {
  wgs: "WGS",
  rnaseq: "RNA-seq",
  amplicon_16s: "16S",
  unknown: "тип не определён",
};

const LAYOUT_LABEL: Record<string, string> = {
  paired: "парные чтения",
  single: "одиночные чтения",
  mixed: "смешанные",
  unknown: "layout неизвестен",
};

const LEVEL_LABEL: Record<string, string> = {
  blocking: "блокирует",
  warning: "внимание",
  info: "сведения",
};

const LEVEL_TONE: Record<string, string> = {
  blocking: "err",
  warning: "warn",
  info: "info",
};

const MODE_LABEL: Record<string, string> = {
  auto: "Автономно",
  manual: "По шагам",
};

/** The profile report as the human sees it before any compute (spec §3.2). */
export const ProfileCard = memo(function ProfileCard({ item }: { item: ProfileItem }) {
  return (
    <section className="tx-profile" aria-label="Профиль данных">
      <header className="tx-profile-head">
        <span className="tx-profile-title">Профиль данных</span>
        <span className="tx-profile-meta">
          {KIND_LABEL[item.kind] ?? item.kind} · {LAYOUT_LABEL[item.layout] ?? item.layout} ·
          образцов: {item.nSamples}
        </span>
        {item.clock ? <time className="tx-profile-meta">{item.clock}</time> : null}
      </header>

      {item.summary.length ? (
        <ul className="tx-profile-summary">
          {item.summary.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      ) : null}

      {item.risks.length ? (
        <ul className="tx-profile-risks">
          {item.risks.map((risk) => (
            <li
              key={`${risk.code}-${risk.message}`}
              className="tx-profile-risk"
              data-tone={LEVEL_TONE[risk.level] ?? "info"}
            >
              <span className="tx-profile-level">{LEVEL_LABEL[risk.level] ?? risk.level}</span>
              <span>{risk.message}</span>
            </li>
          ))}
        </ul>
      ) : null}

      {item.options.length ? (
        <div className="tx-profile-options">
          {item.options.map((option) => (
            <span key={option.mode} className="tx-profile-option" title={option.description}>
              {MODE_LABEL[option.mode] ?? option.mode}
            </span>
          ))}
        </div>
      ) : null}
    </section>
  );
});
