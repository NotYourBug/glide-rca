import { useEffect, useState } from 'react';
import { ErrorMessage } from '../App';
import { api, incidentPath } from '../api';
import { AlertStatus, RunStatus } from '../components/RunStatus';
import { formatNs, sourceLabel, type Environment, type IncidentSummary, type Items, type Page } from '../types';

export function Incidents() {
  const [environments, setEnvironments] = useState<Environment[]>([]);
  const [filters, setFilters] = useState({ environment_id: '', source: '', alert_state: '' });
  const [cursor, setCursor] = useState<string | null>(null);
  const [page, setPage] = useState<Page<IncidentSummary> | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    void api<Items<Environment>>('/environments', { signal: controller.signal })
      .then(data => setEnvironments(data.items)).catch(() => {});
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const query = new URLSearchParams();
    for (const [name, value] of Object.entries(filters)) if (value) query.set(name, value);
    if (cursor) query.set('cursor', cursor);
    setLoading(true);
    setError(null);
    void api<Page<IncidentSummary>>(`/incidents?${query}`, { signal: controller.signal })
      .then(data => setPage(previous => ({ ...data, items: cursor ? [...(previous?.items ?? []), ...data.items] : data.items })))
      .catch(reason => { if (!controller.signal.aborted) setError(reason); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [cursor, filters, revision]);

  function filter(name: keyof typeof filters, value: string) {
    setPage(null);
    setCursor(null);
    setFilters(current => ({ ...current, [name]: value }));
  }

  return <>
    <div className="page-heading">
      <div><h1>事故</h1><p>查看告警、诊断进度与证据。</p></div>
      <a className="button primary" href="/new"><span aria-hidden="true">＋</span> 新建事故</a>
    </div>
    <section className="surface" aria-label="事故列表">
      <div className="toolbar filters">
        <label>环境<select value={filters.environment_id} onChange={event => filter('environment_id', event.target.value)}><option value="">全部环境</option>{environments.map(env => <option key={env.id}>{env.id}</option>)}</select></label>
        <label>来源<select value={filters.source} onChange={event => filter('source', event.target.value)}><option value="">全部来源</option>{['manual', 'replay', 'poller', 'webhook'].map(source => <option key={source} value={source}>{sourceLabel(source)}</option>)}</select></label>
        <label>告警状态<select value={filters.alert_state} onChange={event => filter('alert_state', event.target.value)}><option value="">全部状态</option><option value="firing">告警触发</option><option value="resolved">告警已恢复</option><option value="not_applicable">不适用</option></select></label>
        <button type="button" onClick={() => { setCursor(null); setRevision(revision + 1); }} disabled={loading}>刷新列表</button>
      </div>
      <ErrorMessage error={error} />
      {page?.items.length ? <table className="incident-table">
        <thead><tr><th>事故 / 环境</th><th>发生时间</th><th>告警</th><th>诊断任务</th><th>融合候选</th></tr></thead>
        <tbody>{page.items.map(incident => {
          const run = incident.latest_run;
          return <tr key={incident.id}>
            <td data-label="事故 / 环境"><a className="incident-link" href={incidentPath(incident.id)}>{incident.symptom || incident.entry_entity?.service_name || incident.id}</a><small>{incident.environment_id} · {sourceLabel(incident.source)}</small></td>
            <td data-label="发生时间" className="time">{formatNs(incident.incident_time_ns)}</td>
            <td data-label="告警"><AlertStatus state={incident.alert_state} /></td>
            <td data-label="诊断任务">{run ? <RunStatus run={run} /> : '—'}</td>
            <td data-label="融合候选">{run?.top_candidates.length ? run.top_candidates.slice(0, 3).join('、') : run?.report_status === 'insufficient_evidence' ? '证据不足' : '—'}</td>
          </tr>;
        })}</tbody>
      </table> : !loading && !error && <div className="empty"><strong>暂无事故</strong><p>调整筛选条件，或新建一次诊断。</p></div>}
      {loading && <p className="inset muted" role="status">正在加载事故…</p>}
      {page?.next_cursor && <div className="inset"><button type="button" disabled={loading} onClick={() => error ? setRevision(revision + 1) : setCursor(page.next_cursor)}>加载更多</button></div>}
    </section>
  </>;
}
