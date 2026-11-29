import { lazy, Suspense, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, endpoint, incidentPath, runPath, useMutation, useVisiblePoll } from '../api';
import { ErrorMessage } from '../App';
import { AgentReport } from '../components/AgentReport';
import { EvidencePanel } from '../components/EvidencePanel';
import { FUSION, Rankings } from '../components/Rankings';
import { AlertStatus, RunStatus, stateLabel, WindowDetails } from '../components/RunStatus';
import { entityKey, entityName, formatNs, inputNs, isActive, modelStatusLabel, money, phaseLabel, sourceLabel, type Analysis, type Entity, type EventPage, type Graph, type IncidentDetails, type ReceivedRun, type Report, type Run, type RunEvent } from '../types';

const Topology = lazy(() => import('../components/Topology'));
const triggerNames: Record<string, string> = { initial: '首次执行', replay: '快照重跑', retry: '重试', refresh: '刷新', analyze: '智能分析' };

export function IncidentDetail({ id }: { id: string }) {
  const [incident, setIncident] = useState<IncidentDetails | null>(null);
  const [requestedRun, setRequestedRun] = useState(new URLSearchParams(location.search).get('run'));
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState<unknown>(null);
  const run = requestedRun ? incident?.runs.find(candidate => candidate.id === requestedRun) : incident?.runs[0];

  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    setLoading(true);
    void api<IncidentDetails>(incidentPath(id), { signal: controller.signal })
      .then(setIncident).catch(reason => { if (!controller.signal.aborted) setError(reason); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [id, revision]);

  function selectRun(runId: string) {
    const query = new URLSearchParams({ run: runId });
    history.replaceState(null, '', `${incidentPath(id)}?${query}`);
    setRequestedRun(runId);
  }

  function newRun(result: ReceivedRun) {
    setLoading(true);
    selectRun(result.run_id);
    setRevision(current => current + 1);
  }

  if (!incident) return <><a className="back-link" href="/">← 事故列表</a><h1>事故详情</h1>
    <ErrorMessage error={error} focus />{error == null ? <p role="status">正在读取事故…</p> : <button type="button" onClick={() => setRevision(revision + 1)}>重新加载</button>}
  </>;

  return <>
    <a className="back-link" href="/">← 事故列表</a>
    <div className="page-heading"><div><h1>{incident.symptom || incident.entry_entity?.service_name || '事故详情'}</h1><p><code>{incident.id}</code></p></div></div>
    <section className="surface inset" aria-label="事故概要">
      <dl className="facts incident-facts">
        <div><dt>环境与来源</dt><dd>{incident.environment_id} · {sourceLabel(incident.source)}</dd></div>
        <div><dt>事故时间</dt><dd>{formatNs(incident.incident_time_ns)}</dd></div>
        <div><dt>入口服务</dt><dd>{incident.entry_entity ? entityName(incident.entry_entity) : '未指定'}</dd></div>
        <div><dt>告警状态</dt><dd><AlertStatus state={incident.alert_state} />{incident.resolved_at_ns && <small>{formatNs(incident.resolved_at_ns)}</small>}</dd></div>
      </dl>
      <div className="toolbar"><label>选择运行<select value={run?.id ?? ''} onChange={event => selectRun(event.target.value)}>
        {!run && <option value="" disabled>{loading ? '正在读取运行' : '选择运行'}</option>}{incident.runs.map(item => <option key={item.id} value={item.id}>{triggerNames[item.trigger] ?? item.trigger} · {stateLabel[item.state]} · {item.id}</option>)}
      </select></label><button type="button" onClick={() => setRevision(revision + 1)}>更新事故状态</button></div>
      <ErrorMessage error={error} />
    </section>
    {run ? <RunDetails key={run.id} initial={run} incident={incident} onIncident={setIncident} onNewRun={newRun} /> : <p role="status">
      {loading ? '正在读取所选运行…' : requestedRun ? '该事故下找不到所选运行。' : '该事故暂无运行。'}
    </p>}
  </>;
}

function RunDetails({ initial, incident, onIncident, onNewRun }: {
  initial: Run; incident: IncidentDetails; onIncident: (value: IncidentDetails) => void; onNewRun: (value: ReceivedRun) => void;
}) {
  const [run, setRun] = useState(initial);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const after = useRef(0);
  const [actionError, setActionError] = useState<unknown>(null);
  const [revision, setRevision] = useState(0);
  const [evidence, setEvidence] = useState<{ entity: Entity | null; id?: string } | null>(null);
  const [agentNext, setAgentNext] = useState(false);
  const { post, busy } = useMutation();
  const path = runPath(initial.id);
  const live = useVisiblePoll(async signal => {
    const [current, activity, parent] = await Promise.all([
      api<Run>(path, { signal }),
      api<EventPage>(`${path}/events?after=${after.current}`, { signal }),
      api<IncidentDetails>(incidentPath(incident.id), { signal }),
    ]);
    if (signal.aborted) return null;
    setRun(current);
    onIncident(parent);
    const newEvents = activity.items.filter(event => event.sequence > after.current);
    if (newEvents.length) {
      after.current = Math.max(...newEvents.map(event => event.sequence));
      setEvents(previous => [...previous, ...newEvents]);
    }
    if (activity.items.length >= 200 || (activity.next_after ?? 0) > after.current) return 0;
    if (isActive(current) || current.stop_pending) return 2000;
    return null;
  }, `${initial.id}:${revision}`);

  const [report, setReport] = useState<Report | null>(null);
  const [graph, setGraph] = useState<Graph | null>(null);
  const [reportError, setReportError] = useState<unknown>(null);
  const [graphError, setGraphError] = useState<unknown>(null);
  const [analysis, setAnalysis] = useState<Analysis | null>(null);
  const [analysisError, setAnalysisError] = useState<unknown>(null);
  const [artifactRevision, setArtifactRevision] = useState(0);
  const reportReady = Boolean(run.report_status) || run.state === 'completed' || run.state === 'partial';
  useEffect(() => {
    if (!reportReady) return;
    const controller = new AbortController();
    const options = { signal: controller.signal };
    setReportError(null);
    setGraphError(null);
    void api<Report>(`${path}/report`, options).then(setReport)
      .catch(reason => { if (!options.signal.aborted) setReportError(reason); });
    void api<Graph>(`${path}/graph`, options).then(setGraph)
      .catch(reason => { if (!options.signal.aborted) setGraphError(reason); });
    return () => controller.abort();
  }, [reportReady, path, artifactRevision]);
  const analysisReady = run.diagnosis_mode === 'agent' && ['completed', 'partial'].includes(run.state)
    && !!run.model_status;
  useEffect(() => {
    if (!analysisReady) return;
    const controller = new AbortController();
    setAnalysisError(null);
    void api<Analysis>(`${path}/analysis`, { signal: controller.signal }).then(setAnalysis)
      .catch(reason => { if (!controller.signal.aborted) setAnalysisError(reason); });
    return () => controller.abort();
  }, [analysisReady, path, artifactRevision]);

  const candidates = useMemo(() => new Set(report?.methods[FUSION]?.ranking.map(item => entityKey(item.entity))), [report]);
  const active = isActive(run);
  const anyActive = active || incident.runs.some(isActive);
  const refreshable = !anyActive && incident.source !== 'replay' && run.window.protocol === 'online';
  const showEntity = (entity: Entity) => setEvidence({ entity });

  async function act(action: 'cancel' | 'retry' | 'refresh' | 'analyze', event?: FormEvent<HTMLFormElement>) {
    event?.preventDefault();
    const fields = event && new FormData(event.currentTarget);
    setActionError(null);
    try {
      if (action === 'cancel') {
        const result = await post<Run>(`${path}/cancel`, undefined, false);
        if (result) {
          setRun(result);
          setRevision(current => current + 1);
        }
        return;
      }
      const cutoff = String(fields?.get('as_of') ?? '');
      const mode = agentNext ? { diagnosis_mode: 'agent' } : undefined;
      const result = action === 'refresh' ? await post<ReceivedRun>(`${incidentPath(incident.id)}/refresh`,
        { ...mode, ...(cutoff ? { as_of_ns: inputNs(cutoff) } : {}) })
        : await post<ReceivedRun>(`${path}/${action}`, action === 'retry' ? mode : undefined);
      if (result) onNewRun(result);
    } catch (reason) {
      setActionError(reason);
      if (reason instanceof ApiError && reason.status === 409) setRevision(current => current + 1);
    }
  }

  return <>
    <section className="surface inset" aria-labelledby="run-heading">
      <div className="section-heading"><h2 id="run-heading">诊断运行</h2><div role="status" aria-label="运行状态"><RunStatus run={run} /></div></div>
      <dl className="facts run-facts">
        <div><dt>运行 ID</dt><dd><code>{run.id}</code></dd></div>
        <div><dt>执行耗时</dt><dd>{run.elapsed_seconds == null ? '—' : `${run.elapsed_seconds.toFixed(1)} 秒`}</dd></div>
        {run.parent_run_id && <div><dt>上次运行</dt><dd><code>{run.parent_run_id}</code></dd></div>}
        {run.reason && <div><dt>状态原因</dt><dd><code>{run.reason}</code></dd></div>}
        {run.phase && <div><dt>智能分析阶段</dt><dd>{phaseLabel(run.phase)}{run.mock && ' · 模拟'}</dd></div>}
        {run.model_status && <div><dt>模型状态</dt><dd>{modelStatusLabel(run.model_status)}</dd></div>}
        {run.model_usage && <div><dt>账本费用</dt><dd>{money(run.model_usage.charged_microusd)} · {run.model_usage.attempts} 次</dd></div>}
      </dl>
      <details><summary>实际诊断窗口</summary><WindowDetails window={run.window} readyAt={run.ready_at} /></details>
      <div className="toolbar run-actions">
        {active ? <button type="button" className="danger" disabled={busy} onClick={() => void act('cancel')}>取消运行</button> : <button type="button" disabled={busy || anyActive} onClick={() => void act('retry')}>重试运行</button>}
        {refreshable && <form className="toolbar" onSubmit={event => void act('refresh', event)}><details><summary>指定历史截止</summary><label>历史截止（UTC）<input type="datetime-local" name="as_of" step="1" /></label></details><button type="submit" disabled={busy}>刷新诊断</button></form>}
        {run.snapshot_id && <button type="button" onClick={() => setEvidence({ entity: null })}>浏览快照证据</button>}
        {run.snapshot_id && !active && <button type="button" disabled={busy || anyActive} onClick={() => void act('analyze')}>运行智能分析</button>}
        {busy && <span role="status">正在提交…</span>}
      </div>
      {!anyActive && <div className="diagnosis-choice">
        <label className="check-label"><input type="checkbox" checked={agentNext} onChange={event => setAgentNext(event.target.checked)} /> 重试或刷新时增加智能分析</label>
        <small>智能分析使用同一盲快照或刷新后的窗口，付费调用须具备 <a href="/sources#model-status">本机来源授权和额度</a>。</small>
      </div>}
      <ErrorMessage error={actionError} focus />
      {live != null && <><p className="notice" role="status">状态连接中断，正在自动重试。</p><ErrorMessage error={live} /></>}
      <details open={active}><summary>运行事件 · {events.length}</summary>
        {events.length ? <ol className="events" aria-label="运行事件">{events.map(item => <li key={item.sequence}>
          <time>{formatNs(item.created_at_ns)}</time><strong>{item.event_code}</strong>{item.stage && <span>{stateLabel[item.stage] ?? item.stage}</span>}
          {item.details && Object.keys(item.details).length ? <details><summary>事件详情</summary><pre>{JSON.stringify(item.details, null, 2)}</pre></details> : null}
        </li>)}</ol> : <p className="muted">暂未记录运行事件。</p>}
      </details>
    </section>
    {analysis && <AgentReport runId={run.id} report={analysis} baseline={report?.methods[FUSION]?.ranking ?? []}
      onEvidence={id => setEvidence({ entity: null, id })} />}
    {analysisReady && !analysis && <section className="surface inset"><h2>智能分析</h2>
      {analysisError ? <><ErrorMessage error={analysisError} /><button type="button" onClick={() => setArtifactRevision(current => current + 1)}>重新读取分析</button></>
        : <p role="status">正在读取分析…</p>}
    </section>}
    {report && <div className="toolbar exports" aria-label="报告下载">
      <a className="button" href={endpoint(`${path}/export?format=json`)} download>下载 JSON</a>
      <a className="button" href={endpoint(`${path}/export?format=markdown`)} download>下载 Markdown</a>
    </div>}
    {report && <Rankings report={report} onEvidence={showEntity} />}
    {graph && <Suspense fallback={<p role="status">正在加载调用图…</p>}><Topology graph={graph} candidates={candidates} entry={incident.entry_entity} onSelect={showEntity} /></Suspense>}
    {(reportError != null || graphError != null) && <section className="surface inset"><h2>读取诊断产物</h2><ErrorMessage error={reportError} /><ErrorMessage error={graphError} /><button type="button" onClick={() => setArtifactRevision(current => current + 1)}>重新读取</button></section>}
    {!reportReady && <section className="surface inset"><h2>诊断结果</h2><p className="muted">{active ? '运行结束后在此查看结果。' : '本次运行没有可用报告。'}</p>{run.quality != null && <details><summary>运行数据质量</summary><pre>{JSON.stringify(run.quality, null, 2)}</pre></details>}</section>}
    {evidence && <EvidencePanel key={evidence.id ?? entityKeyOrAll(evidence.entity)} runId={run.id} entity={evidence.entity}
      initialEvidenceId={evidence.id} onClose={() => setEvidence(null)} />}
  </>;
}

const entityKeyOrAll = (entity: Entity | null) => entity ? entityKey(entity) : 'all';
