# Loom Agent Foundation: единый durable execution core (дизайн)

> Статус: proposed после независимых архитектурного, verification и
> adversarial ревью. Реализация начинается только после ревью этого spec и
> плана.
>
> Продуктовый контекст: docs/agent-auto.md. Итоги аудита:
> docs/agent-review-backlog.md.
>
> Supersedes: docs/superpowers/specs/2026-11-04-planned-execution-design.md
> в части executor/progress/provenance. Незавершённые пункты S3/S5 входят в
> план Tasks 4/5/8. Старые S1–S5 планы остаются историей, но не источником
> истины для execution core.

## 1. Цель

Довести Loom до состояния, в котором **любой поддерживаемый анализ исполняется
через один типизированный план и один durable-исполнитель**, а автономность
агента ограничена проверяемыми политиками, восстановлением после сбоя и
provenance, собранным из машинных фактов.

Критерий: после завершения сессии человек может доказать, что именно было
запущено, на каких входах, с какими параметрами и какие выходы получены, даже
если сервер падал посреди работы.

## 2. P0, который закрываем

1. **Один execution path.** Свободный tool-loop, явный chain, single-pipeline
   graph, QC preflight, healing и reproduce не должны иметь собственные вызовы
   Nextflow. Всё аналитическое исполнение идёт через ExecutionPlan и
   PlanExecutor.
2. **Durable recovery.** План, transcript и RunRecord переживают restart;
   manual-resume отправляет провайдеру валидную историю; live-процесс не
   дублируется.
3. **Truthful provenance.** RO-Crate собирается из плана, запусков, входов,
   параметров, выходов, traces и окружения, а не из текста LLM.
4. **No false success.** Exit code 0 без обязательных outputs не может дать
   успешный шаг, успешную сессию или done.
5. **Orphan control.** Cancel и shutdown умеют остановить процесс, запущенный до
   restart, по durable work_dir/pid, а не только по in-memory handle.

P1 после P0 gate: hard USD budget, context compaction, effect-policy approvals,
per-node HITL, честное профилирование, evaluation suite.

## 3. Границы

### P0: входит в фундамент

- ExecutionPlan, PlanProposal, PlanStore, компиляторы chain/proposal/single;
- PlanExecutor, OutputVerifier, NextflowStepRunner;
- write-ahead RunRecord и attempt-aware recovery;
- durable transcript, manual-resume и reconciliation transcript ↔ ledger;
- provenance из machine facts и deterministic report;
- cancel/shutdown, включая процессы, пережившие restart;
- runtime-валидация аргументов инструментов и structured ToolResult;
- guard test, запрещающий direct runner calls вне execution layer;
- integration tests для crash windows, false success и cross-session leakage.

### P1: после P0 gate

- hard cost budget и reservations до model call;
- deterministic context compaction;
- effect-policy/approvals, network egress policy;
- per-node HITL для manual-планов;
- profiling coverage, Phred detection, per-sample metrics;
- task-level scientific evaluation;
- новые пайплайны, скиллы, bio-tools и форматы.

### Не входит

- multi-agent, marketplace, multi-tenant, RBAC, Postgres, Kubernetes;
- собственный workflow engine вместо Nextflow;
- HA с несколькими execution writers;
- обещание поддержки всех организмов и форматов;
- promotion кода из explore в реестр.

## 4. Архитектура

~~~text
Session service
  -> AgentRuntime (transcript; model decisions)
       -> ToolDispatcher (typed args; structured result)
            -> run_plan(PlanProposal)
  -> PlanService
       -> PlanStore (immutable plan revision)
       -> PlanExecutor (DAG, resources, cancellation)
            -> RunLedger (write-ahead RunRecord)
            -> NextflowStepRunner
                 -> existing Nextflow run/wait/resume/cancel
            -> OutputVerifier (required files, sizes, hashes)
       -> ResultsDigest
  -> ProvenanceBuilder (plans + runs + artifacts + environment)
  -> Report (facts first, interpretation last)
~~~

Planning не исполняет side effects. Execution не сочиняет план. LLM может
предложить PlanProposal, но исполняется только сохранённая и проверенная
ревизия ExecutionPlan.

### 4.1. ExecutionPlan

Контракты в loom/execution/models.py:

- ExecutionPlan: plan_id, session_id, revision, goal, steps, created_by,
  plan_hash, limits.
- PlanProposal: goal и steps от модели; не содержит session_id, plan_id,
  revision, limits или policy.
- PlanStep: id, kind=pipeline|repair, pipeline, needs, inputs, params, outputs,
  optional, resources, retry_policy, parent_run_id (для healing revision).
- OutputContract: name, glob, kind=file|dir, min_bytes (default 1 for file).
- ResourceRequest: memory_gb, measured.
- PlanLimits: max_parallel, memory_budget_gb.
- PlanRun, PlanStatus, StepStatus: planned, running, succeeded, failed,
  failed_optional, skipped, cancelled, interrupted, succeeded_with_warnings.
- RunRecord и RunState: prelaunch, running, succeeded, failed, cancelled,
  interrupted, verified_without_exit_code, accepted_without_exit_code.
- VerificationState: unverified, verified, invalid.

Правила:

- unique step ids, acyclic dependencies, known runnable pipelines;
- inputs разрешаются в workspace/data roots; absolute path вне roots
  отклоняется до создания RunRecord;
- params валидируются манифестом;
- outputs компилируются из expected_outputs; каждый declared output обязателен;
- file outputs проверяются размером и sha256; dir outputs — непустым
  детерминированным manifest и tree hash (например results/trim);
- pipeline без declared outputs не может стать успешным аналитическим шагом;
- при нескольких matches выбирается первый в лексикографическом порядке, все
  matches записываются как artifacts;
- pipeline content hash включает канонический PipelineSpec и содержимое
  локального .nf; reference_sha256 входит в план, если reference есть;
- plan_hash считается по каноническому JSON без plan_hash; mutation step
  блокирует исполнение;
- plan_id = plan-<sha256(canonical plan body)> и не зависит от случайности:
  body = session_id, goal и упорядоченные steps с resolved inputs/params,
  pipeline content hashes, output contracts и parent_run_id; plan_id, plan_hash,
  revision, limits, created_at и случайные значения в body не входят;
  повторная компиляция той же логики даёт тот же plan_id, изменённая — новый;
- plan revision immutable: replan с изменённым содержимым создаёт новую
  ревизию и новый plan_id.

Явный chain, single pipeline, QC preflight и PlanProposal компилируются в один
ExecutionPlan. Компиляторы принимают registry, workspace, read roots и
PlanLimits; у них нет неявных глобальных источников.

### 4.2. Runtime marker

До перевода сессии в running API/worker записывает sessions.runtime = agent|graph.
Recovery не угадывает runtime по наличию плана или transcript. NULL runtime для
новой сессии — fail closed/HITL; миграция старых строк ставит graph.

Перед drive сессия получает execution lease в SQLite
(session_id, owner_instance_id, boot_id, heartbeat, expires_at). Два процесса не
могут одновременно исполнять одну сессию. Просроченный lease перехватывается
только после подтверждения stale owner.

### 4.3. PlanStore

Таблица plans хранит plan_id, session_id, revision, plan_hash, body_json,
created_at. Запись плана происходит до первого step RunRecord. Replan только
добавляет новую ревизию; старые не изменяются. Сохранение плана одной
транзакцией пишет body и переключает sessions.active_plan_id/revision. Новый
plan_id/revision нельзя активировать, пока у сессии есть open RunRecord.
Healing поэтому выполняется после возврата текущего PlanRun, когда все его
steps terminal; repair-revision содержит только repair steps с parent_run_id и
не переисполняет уже успешные шаги.

Recovery загружает active plan по plan_id и revision. Он не вызывает LLM и не
компилирует план заново.

### 4.4. PlanExecutor

Один исполнитель в loom/execution/executor.py:

- принимает сохранённый ExecutionPlan, StepRunner, RunLedger,
  CancellationToken;
- запускает готовые узлы параллельно в пределах PlanLimits;
- зависимые узлы запускает только после успешных outputs;
- перед каждым side effect создаёт RunRecord с уже зафиксированными work_dir и
  attempt;
- после выполнения проверяет OutputContract;
- пишет progress/status events;
- при отмене останавливает процесс и помечает шаг cancelled;
- при restart восстанавливает ровно сохранённый план и незавершённые
  RunRecord.

Первая версия синхронна внутри session worker. Async scheduler не добавляется
до реальной потребности. Manual в P0 подтверждает план как один effect;
per-node HITL относится к P1.

Optional step: его failure не делает PlanRun failed, но зависимые шаги
пропускаются, ошибка остаётся в provenance; PlanRun получает
succeeded_with_warnings, если все required шаги успешны. Healing не мутирует
план: интервенция создаёт новую immutable revision со step kind=repair и
parent_run_id, со своим attempt work_dir.

### 4.5. RunRecord, write-ahead и idempotency

Таблица runs хранит:

- run_id, session_id, plan_id, revision, step_id, attempt, tool_call_id;
- idempotency_key UNIQUE и UNIQUE(plan_id, revision, step_id, attempt);
- owner_instance_id, boot_id, heartbeat_at; только owner меняет prelaunch/running;
- state и verification_state;
- request_json, result_json, work_dir, launch_lock, pid, exit_code;
- inputs_hash, input_manifest, outputs_json, output_hashes_frozen;
- started_at, finished_at, heartbeat_at, error.

Порядок side effect:

1. Зафиксировать work_dir = .../step_id/attempt-N.
2. Создать/найти RunRecord по idempotency key.
3. Записать prelaunch и input manifest.
4. Создать O_EXCL launch lock в work_dir.
5. Запустить процесс.
6. Записать pid/state running.
7. Дождаться завершения.
8. Проверить outputs и записать hashes.
9. Атомарно записать result, verification_state и terminal state.

Input manifest строится детерминированно: regular files сортируются по
относительному пути, для каждого пишутся path/size/sha256; symlink наружу
workspace/read roots отклоняется. Агрегат манифеста входит в idempotency key.

Idempotency key = sha256(canonical JSON):

- session_id, plan_id, revision, step_id, attempt;
- input manifest hashes;
- canonical params;
- pipeline content hash;
- reference_sha256 или null;
- Nextflow profile/config hash.

Повтор с тем же ключом не создаёт второй RunRecord. Retry увеличивает attempt и
получает новый work_dir и ключ; старый attempt остаётся историей. Attempt
входит в ключ, поэтому UNIQUE-конфликт между retry невозможен.

### 4.6. Recovery-таблица

Источник liveness для новых runs — atomic launch.json + detect_run_state
(pid/cmdline/start_time); nextflow.pid остаётся legacy fallback. Конфликт или
unparseable metadata — interrupted/HITL. Голый os.kill(pid, 0) — только первая
проверка существования процесса; идентичность доказывают записанный start_time
и cmdline, а отсутствующий или несравнимый start_time оставляет состояние
unknown (процесс не убивается и не очищается); pid в RunRecord диагностический.

- succeeded + output hashes совпадают: reuse, процесса нет.
- succeeded + outputs исчезли/изменились: verification_state=invalid, новый
  side effect не запускается, сессия останавливается с HITL/ошибкой.
- running + launch lock есть, pid отсутствует: interrupted/HITL; возможно
  окно Popen → pid, дубль запрещён.
- running + detect_run_state=live: PlanRun interrupted, session waiting_hitl,
  pending type interrupted_run; процесс не дублируется. Cancel повторно
  проверяет detect_run_state и не убивает переиспользованный pid.
- running + detect_run_state=finished, exit code известен: проверить outputs;
  при успехе завершить RunRecord без relaunch, иначе -resume в том же attempt.
- running + detect_run_state=finished, exit code утрачен: outputs можно
  верифицировать, но RunRecord получает verified_without_exit_code; это не
  success и не done. HITL approve `accept_unverified_exit` переводит его в
  terminal accepted_without_exit_code с actor и provenance exit code unknown;
  cancel переводит в cancelled. Без решения состояние остаётся waiting_hitl и
  не перезапускается.
- running без pid и без lock: безопасный retry того же attempt только если в
  work_dir нет trace/.nextflow.log/outputs; иначе interrupted/HITL, чтобы не
  принять stale outputs за результат.
- outputs готовы, запись ещё running: если exit code записан и равен 0 —
  верифицировать и завершить без relaunch; иначе verified_without_exit_code.
- unparseable/truncated launch metadata или lock без pid: interrupted/HITL,
  никогда не finished.
- failed: retry только по retry_policy с новым attempt; healed rerun — новая
  plan revision с parent_run_id, не mutation старого плана.
- cancelled/interrupted: не запускать без явного решения человека.

### 4.7. Transcript и reconciliation

Таблица agent_messages хранит все provider-visible сообщения: system, user,
assistant, tool, synthetic tool answers для лишних parallel calls и
PROMPT_PREFIX nudge.

Правила:

- assistant response сохраняется до исполнения tool;
- до вызова tool сохраняется tool_call_id;
- tool result сохраняется до следующего model call;
- synthetic ToolMessage для каждого невыполненного tool_call_id тоже
  сохраняется;
- assistant message с tool_call — это durable intent; она и все synthetic stubs
  пишутся одной транзакцией до исполнения tool;
- compute-tool обязан создать план/RunRecord до side effect; поэтому intent без
  RunRecord означает «эффект не начинался» и безопасно превращается в
  not_executed answer, а не в вечный transcript_invalid;
- read-only tool без RunRecord безопасно повторяется или получает not_executed;
- write-tool без ledger при неясном исходе — fail closed, transcript_invalid;
- transcript — единственная provider history; LoopState хранит только counters,
  absolute deadline и ссылку на transcript, но не observations;
- старые agent_state с observations загружаются с ignore unknown keys;
- manual-resume восстанавливает transcript, а не склеивает observations;
- unanswered tool_call + RunRecord: синтезировать tool result из ledger и
  сохранить его до model call;
- provider-visible observation — summary + artifact reference, не полный 20k output;
- при непарном tool_call_id сессия не отправляет заведомо невалидный request.

### 4.8. OutputVerifier и false success

После exit code 0:

- каждый declared output найден;
- file: размер не ниже min_bytes (default 1); sha256 фиксируется один раз в
  терминальной транзакции и больше не пересчитывается читателями;
- dir: непустой детерминированный manifest и tree hash;
- пустой файл, отсутствие или нечитаемый формат — failed;
- error_code: missing_required_output, empty_output, unreadable_output,
  runner_failed, cancelled, interrupted.

Отсутствие required output делает шаг failed; зависимые skipped; сессия не
получает done. Необязательных outputs в P0 нет.

### 4.9. Provenance

ProvenanceBuilder собирает RO-Crate только из PlanStore, RunLedger и
зафиксированных output hashes; он не пересчитывает файлы с диска.

- plan_id, revision, plan_hash и тело плана;
- каждый step, attempt и RunRecord;
- pipeline name/revision/content hash, params file и params hash;
- input manifest с sha256 каждого входа;
- output artifacts, размеры и sha256;
- trace.txt каждого запуска;
- версии Nextflow, profile, container/conda environment, когда доступны;
- ошибки, retries, human approvals, accepted_without_exit_code actor и
  interventions;
- ResultsDigest.

Удаляются оба text-based provenance пути: agent-only crate из финального
ответа и graph-путь, собирающий outputs из execute/observation сообщений.
Финальный ответ LLM — только секция Interpretation. Если exit_code отсутствует,
provenance не подставляет 0 и не объявляет success. Единственное исключение —
явно принятый человеком accepted_without_exit_code: сессия завершается как
done-with-warning с actor и exit code unknown. finalize возвращает
ProvenanceResult; done требует crate key. Нет provenance — нет done.

Answer-only сессия без анализа допустима: crate содержит session metadata,
transcript reference и Interpretation с явным analysis_performed=false; она не
содержит pipeline/runs/outputs и не выдаёт ответ за доказательство анализа.

### 4.10. Cancel, shutdown и graph projection

NextflowStepRunner пишет атомарный launch.json {run_id,pid,start_time} и
регистрирует live handle по run_id. cancel_session и shutdown:

1. shutdown читает только СВОИ RunRecord по owner_instance_id/boot_id;
2. explicit operator cancel (API/HITL) может адресовать любой run этой сессии;
3. находят process group по work_dir/launch.json;
4. проверяют cmdline и start_time; при несовпадении — no-op/HITL;
5. отправляют SIGTERM, затем SIGKILL; фиксируют cancelled и actor.

После restart новый execution lease owner сначала adopt-ит open runs умершего
boot_id: подтверждает stale heartbeat/процесс и переводит owner на текущий
boot_id с записью previous_owner. Только после этого shutdown может их
остановить. Shutdown никогда не убивает run живого чужого owner; explicit
operator cancel с атрибуцией launch.json может. HITL interrupted_run
поддерживает approve/cancel: cancel kills and clears lock, approve только после
подтверждённой смерти процесса. HITL verified_without_exit_code поддерживает
accept_unverified_exit или cancel.

PlanRun проецируется обратно в graph state:

- run_result: run_id, work_dir, exit_code, steps с id/status/run_id/work_dir;
- facts chain и results_digest;
- intervention events из healing.

### 4.11. Tool contract

P0: strict Pydantic args models, runtime-валидация аргументов, structured
ToolResult с summary/data/run_id/error_code/full_output artifact reference.
ToolDispatcher.run — единственная точка вызова; loop не обращается к spec.run
напрямую. Provider-visible observation — summary + artifact reference.

P1: effect policy, approvals, cost reservation и network egress.

### 4.12. Profiling P1

P1: sampling coverage, Phred+33/+64, per-sample metrics, multi-sample wording,
явное not_measured. P0 не расширяет профилирование.

## 5. Инварианты P0

1. Любой аналитический запуск идёт через PlanExecutor.
2. Нет pipeline side effect без durable RunRecord и launch intent.
3. Один idempotency key не создаёт второй side effect.
4. Нет exit 0 без проверки обязательных outputs.
5. Нет done без provenance.
6. LLM не является источником чисел и фактов.
7. План и transcript восстанавливаются из БД, а не пересоздаются.
8. Manual-resume отправляет только валидный transcript.
9. Cancel/shutdown находит процесс по durable work_dir/pid.
10. Legacy graph — адаптер, не второй executor.
11. Новые возможности не начинаются до P0 gate.

P1 инварианты: hard cost budget, context limit, effect approvals; cancel во
время блокирующего model/tool call (P0 отмена работает между шагами и для
запущенного Nextflow через токен).

## 6. Этапы

### M1. Unified durable plan core

ExecutionPlan, PlanProposal, PlanStore, RunRecord, PlanExecutor,
OutputVerifier, NextflowStepRunner, run_plan/read_run.

### M2. Recovery, transcript и cancellation

durable transcript, manual-resume, transcript ↔ ledger reconciliation,
startup recovery, cancel/shutdown, attempt-aware work dirs, fault injection.

### M3. Truthful provenance

PlanStore/RunLedger facts, RO-Crate, deterministic report, удаление text-based
provenance, graph projection.

### M4. P1 bounded agent

hard budgets, context compaction, ToolDispatcher effect policy, network
approvals, per-node HITL.

### M5. P1 profiling и evaluation

profile coverage/encoding/multi-sample, agent evaluation suite, full CI,
independent reviews, release gate.

## 7. Приёмка P0

- agent loop, chain, single pipeline, preflight, healing и reproduce используют
  один PlanExecutor; import-guard не находит direct runner imports/calls вне
  execution layer, а run_dag/run_chain не имеют production callers;
- restart во всех окнах model/tool/process/attempt восстанавливает сессию из
  active plan и ledger без дубля side effect и без перепланирования;
- execution lease не даёт двум процессам вести одну сессию; shutdown/cancel
  затрагивает только owned runs;
- live-процесс после restart даёт interrupted_run и не дублируется; unparseable
  pid/lock и неизвестный exit code не становятся success;
- manual-resume с parallel tool calls проходит fake provider, который
  отвергает невалидную последовательность;
- mandatory file/dir output missing, empty or invalid -> step failed, session
  не done;
- RO-Crate содержит plan, runs, params, input/output hashes, traces и не
  содержит text-based evidence paths;
- cancel/shutdown убивает process group, пережившую restart;
- все проверки AGENTS.md зелёные;
- каждое изменение прошло независимое review, финальная ветка — whole-branch
  review.

P1 gate: hard USD budget, context limit, policy dispatcher, honest profiling,
scientific evaluation.

## 8. Риски и решения

- **SQLite и несколько процессов.** P0 поддерживает один execution driver.
  Events/decisions могут писаться несколькими процессами через атомарную
  вставку seq; multi-process recovery/HA не входит.
- **Дорогой recovery.** Живой процесс не перезапускается: waiting_hitl +
  interrupted_run.
- **Stale outputs.** Work dir включает attempt; новый attempt не видит outputs
  прошлого.
- **Большие outputs.** В контекст идут summaries; полные файлы — артефакты.
- **Legacy paths.** Healing/reproduce/preflight сначала переводятся на
  одношаговый план, затем direct runner guard становится обязательным.
- **Научная неоднозначность.** Отчёт разделяет execution success, structural
  checks и interpretation.

## 9. Процесс ревью

Для каждой задачи плана:

1. TDD: падающий тест, минимальная реализация, зелёный тест.
2. Independent review diff против spec и acceptance criteria.
3. Исправление findings и повторная проверка.
4. Только затем commit.

Финальный gate: dsh_code_review всей ветки плюс fresh reviewer на recovery,
provenance и policy. P0/P1 findings блокируют merge.
