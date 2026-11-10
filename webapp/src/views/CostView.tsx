import type { CostSummary, ProviderCost } from "../api/types";
import { Icon } from "../components/Icons";
import { formatDuration, formatTokens } from "../lib/format";
import { DataTable, type DataTableColumn } from "../ui/DataTable";
import { EmptyState } from "../ui/EmptyState";
import { PageHeader } from "../ui/PageHeader";

import "./CostView.css";

const COLUMNS: readonly DataTableColumn<ProviderCost>[] = [
  {
    id: "provider",
    header: "Провайдер",
    rowHeader: true,
    className: "cost-provider",
    cell: (provider) => provider.llm_provider || "не указан",
    sortValue: (provider) => provider.llm_provider || "не указан",
  },
  {
    id: "input",
    header: "Вход",
    numeric: true,
    cell: (provider) => formatTokens(provider.input_tokens),
    sortValue: (provider) => provider.input_tokens,
  },
  {
    id: "output",
    header: "Выход",
    numeric: true,
    cell: (provider) => formatTokens(provider.output_tokens),
    sortValue: (provider) => provider.output_tokens,
  },
  {
    id: "calls",
    header: "Вызовы",
    numeric: true,
    cell: (provider) => formatTokens(provider.calls),
    sortValue: (provider) => provider.calls,
  },
];

export function CostView({ cost }: { cost: CostSummary | null }) {
  const providers = cost?.by_provider ?? [];

  if (!cost || providers.length === 0) {
    return (
      <section className="cost-view">
        <PageHeader
          title="Расход токенов"
          description="Вызовы LLM и время вычислений за текущий анализ"
        />
        <div className="panel">
          <EmptyState
            icon={<Icon name="cost" size={20} />}
            title="Данных о токенах пока нет"
            description="Статистика появится после первых вызовов моделей."
          />
        </div>
      </section>
    );
  }

  const totalInput = providers.reduce((sum, provider) => sum + provider.input_tokens, 0);
  const totalOutput = providers.reduce((sum, provider) => sum + provider.output_tokens, 0);
  const totalTokens = totalInput + totalOutput;
  const totalCalls = providers.reduce((sum, provider) => sum + provider.calls, 0);

  return (
    <section className="cost-view" aria-labelledby="cost-title">
      <PageHeader
        id="cost-title"
        title="Расход токенов"
        description="Вызовы LLM и время вычислений за текущий анализ"
      />

      <dl className="cost-kpis">
        <div className="cost-kpi">
          <dt className="cost-kpi-label">
            {/* Tokens are compute, not money: the page states that no USD is
                calculated, so the card must not carry a currency glyph. */}
            <Icon name="cpu" size={14} />
            Всего токенов
          </dt>
          <dd className="cost-kpi-value">
            {formatTokens(totalTokens)}
            <span className="cost-kpi-hint">
              {formatTokens(totalInput)} вход · {formatTokens(totalOutput)} выход
            </span>
          </dd>
        </div>
        <div className="cost-kpi">
          <dt className="cost-kpi-label">
            <Icon name="terminal" size={14} />
            Вызовы моделей
          </dt>
          <dd className="cost-kpi-value">
            {formatTokens(totalCalls)}
            <span className="cost-kpi-hint">обращений к провайдерам</span>
          </dd>
        </div>
        <div className="cost-kpi">
          <dt className="cost-kpi-label">
            <Icon name="clock" size={14} />
            Время вычислений
          </dt>
          <dd className="cost-kpi-value">
            {formatDuration(cost.total_compute_seconds)}
            <span className="cost-kpi-hint">суммарно по процессам</span>
          </dd>
        </div>
      </dl>

      <DataTable
        label="Токены и вызовы по провайдерам"
        columns={COLUMNS}
        rows={providers}
        rowKey={(provider, index) => `${provider.llm_provider}-${index}`}
        containerClassName="cost-table"
        footerRow={
          <tr>
            <th scope="row">Итого</th>
            <td data-numeric="true">{formatTokens(totalInput)}</td>
            <td data-numeric="true">{formatTokens(totalOutput)}</td>
            <td data-numeric="true">{formatTokens(totalCalls)}</td>
          </tr>
        }
      />

      <p className="cost-note">
        Loom учитывает только токены и время вычислений — денежная оценка в USD не рассчитывается.
      </p>
    </section>
  );
}
