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
  blocking: "Блокирует",
  warning: "Внимание",
  info: "Сведения",
};

const MODE_LABEL: Record<string, string> = {
  auto: "Автономно",
  manual: "По шагам",
};

function metric(value: number | null, digits = 2): string {
  return value == null ? "—" : value.toFixed(digits);
}

/**
 * The profile report as the human sees it before any compute (spec §3.2).
 * It reads as a figure block, not a card: one accent rule, four numbers,
 * then the risks as sentences.
 */
export const ProfileCard = memo(function ProfileCard({ item }: { item: ProfileItem }) {
  const figures = [
    { value: String(item.nSamples), label: "образцов" },
    { value: item.readLength == null ? "—" : String(item.readLength), label: "длина чтения" },
    { value: metric(item.q30), label: "Q30" },
    { value: metric(item.gc), label: "GC" },
  ];

  return (
    <section className="tx-profile" aria-label="Профиль данных">
      <div className="tx-profile-label">Профиль · до запуска</div>
      <div className="tx-profile-kind">
        {KIND_LABEL[item.kind] ?? item.kind}
        <span className="tx-profile-sep">·</span>
        {LAYOUT_LABEL[item.layout] ?? item.layout}
        {item.clock ? (
          <>
            <span className="tx-profile-sep">·</span>
            <time>{item.clock}</time>
          </>
        ) : null}
      </div>

      <div className="tx-profile-figures">
        {figures.map((figure) => (
          <div key={figure.label} className="tx-profile-figure">
            <b>{figure.value}</b>
            <span>{figure.label}</span>
          </div>
        ))}
      </div>

      {item.risks.length ? (
        <ul className="tx-profile-risks">
          {item.risks.map((risk) => (
            <li key={`${risk.code}-${risk.message}`} className="tx-profile-risk">
              <span className="tx-profile-level" data-level={risk.level}>
                {LEVEL_LABEL[risk.level] ?? risk.level}
              </span>
              <span>{risk.message}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="tx-profile-clear">Блокирующих рисков нет.</p>
      )}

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
