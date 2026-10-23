import type { CostSummary } from "../api/types";
import { Icon } from "../components/Icons";
import { formatDuration, formatTokens } from "../lib/format";
import "./CostView.css";

export function CostView({ cost }: { cost: CostSummary | null }) {
  const providers = cost?.by_provider ?? [];

  if (!cost || providers.length === 0) {
    return (
      <div className="empty">
        <div>
          <div className="empty-title">Расход токенов</div>
          Данных о токенах пока нет. Статистика появится после первых вызовов моделей.
        </div>
      </div>
    );
  }

  const totalInput = providers.reduce((sum, provider) => sum + provider.input_tokens, 0);
  const totalOutput = providers.reduce((sum, provider) => sum + provider.output_tokens, 0);
  const totalTokens = totalInput + totalOutput;
  const totalCalls = providers.reduce((sum, provider) => sum + provider.calls, 0);

  return (
    <section className="cost-view" aria-labelledby="cost-title">
      <header className="cost-head">
        <h2 className="cost-title" id="cost-title">
          Расход токенов
        </h2>
        <p className="cost-meta">Вызовы LLM и время вычислений за текущую сессию</p>
      </header>

      <dl className="cost-kpis">
        <div className="cost-kpi">
          <dt className="cost-kpi-label">
            <Icon name="cost" size={14} />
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

      <div className="cost-table-wrap">
        <table className="cost-table" aria-label="Токены и вызовы по провайдерам">
          <thead>
            <tr>
              <th scope="col">Провайдер</th>
              <th scope="col" className="cost-num">
                Вход
              </th>
              <th scope="col" className="cost-num">
                Выход
              </th>
              <th scope="col" className="cost-num">
                Вызовы
              </th>
            </tr>
          </thead>
          <tbody>
            {providers.map((provider, index) => (
              <tr key={`${provider.llm_provider}-${index}`}>
                <th scope="row" className="cost-provider">
                  {provider.llm_provider || "не указан"}
                </th>
                <td className="cost-num">{formatTokens(provider.input_tokens)}</td>
                <td className="cost-num">{formatTokens(provider.output_tokens)}</td>
                <td className="cost-num">{formatTokens(provider.calls)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <th scope="row">Итого</th>
              <td className="cost-num">{formatTokens(totalInput)}</td>
              <td className="cost-num">{formatTokens(totalOutput)}</td>
              <td className="cost-num">{formatTokens(totalCalls)}</td>
            </tr>
          </tfoot>
        </table>
      </div>

      <p className="cost-note">
        Loom учитывает только токены и время вычислений — денежная оценка в USD не рассчитывается.
      </p>
    </section>
  );
}
