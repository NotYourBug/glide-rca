import { useEffect, useState } from 'react';
import { api } from '../api';
import { ErrorMessage } from '../App';
import { money, modelStatusLabel, type EvaluationBatch, type EvaluationDetail } from '../types';

const statuses: Record<string, string> = {
  planned: '计划', blocked_unattempted: '阻塞 · 未尝试', queued: '已排队', running: '执行中',
  source_unavailable: '来源不可用', legal_empty: '合法空种子', executed_agent: '有效智能结果',
  executed_fallback: '已执行并回退', executed_baseline: '有效基线', executed_failed: '执行失败',
  sealed: '已封存', version_changed: '模型版本变化', active: '执行中', incomplete: '未完成', complete: '完成',
};
const variants: Record<string, string> = { baseline: '确定性基线', full: '完整智能诊断', no_graph: '去图消融' };
const protocols: Record<string, string> = {
  known_onset: '已知故障时刻', alert_replay: '盲告警回放', demo: 'Demo 窗口', demo_natural_alert: 'Demo 自然告警',
};
const preflightLabels: Record<string, string> = {
  cases: '盲案例', alert_replay_available: '可回放告警案例', alert_replay_firings: '盲触发事件',
  baseline_slots: '基线分母', eligible_baseline_slots: '可执行基线',
  model_slots: '模型分母', eligible_model_slots: '可执行模型槽位',
  planned_model_request_upper: '计划请求数上限', planned_model_reserve_microusd: '计划费用预留',
};
type Batches = { batches: EvaluationBatch[]; next_cursor: string | null };

function EvaluationMatrix({ id }: { id: string }) {
  const [data, setData] = useState<EvaluationDetail | null>(null);
  const [cursor, setCursor] = useState('');
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    const query = cursor ? `?${new URLSearchParams({ cursor })}` : '';
    void api<EvaluationDetail>(`/evaluations/${encodeURIComponent(id)}${query}`, { signal: controller.signal })
      .then(page => setData(current => ({ ...page, items: cursor ? [...current?.items ?? [], ...page.items] : page.items })))
      .catch(reason => { if (!controller.signal.aborted) setError(reason); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [id, cursor, revision]);
  return <section className="surface inset" aria-labelledby="matrix-heading">
    <div className="section-heading"><h2 id="matrix-heading">配对评测矩阵</h2>
      {data && <span className="badge">{statuses[data.status] ?? data.status}{data.mock && ' · 模拟'}</span>}
    </div>
    <ErrorMessage error={error} />
    {error != null && <button type="button" onClick={() => setRevision(revision + 1)}>重试读取矩阵</button>}
    {loading && <p role="status">正在读取矩阵…</p>}
    {data && <>
      <dl className="facts run-facts">
        {Object.entries(preflightLabels).map(([key, label]) => typeof data.preflight[key] === 'number' &&
          <div key={key}><dt>{label}</dt><dd>{key.endsWith('_microusd') ? money(data.preflight[key]) : data.preflight[key]}</dd></div>)}
        <div><dt>账本费用</dt><dd>{money(data.charged_microusd)}</dd></div>
        <div><dt>响应模型</dt><dd>{data.response_models.join('、') || '暂无'}</dd></div>
      </dl>
      <details><summary>槽位状态与分母</summary><dl className="facts run-facts">
        {Object.entries(data.counts).map(([key, value]) => <div key={key}><dt>{statuses[key] ?? key}</dt><dd>{value}</dd></div>)}
      </dl></details>
      {data.items.length ? <table className="incident-table evaluation-table">
        <caption className="sr-only">按盲案例列出运行状态和费用</caption>
        <thead><tr><th scope="col">盲案例</th><th scope="col">方案与协议</th><th scope="col">状态</th><th scope="col">耗时</th><th scope="col">账本费用</th></tr></thead>
        <tbody>{data.items.map(item => <tr key={item.slot_id}>
          <td data-label="盲案例"><code>{item.case_id}</code>{item.event_id && <small>触发 <code>{item.event_id}</code></small>}</td>
          <td data-label="方案与协议"><span>{variants[item.variant] ?? item.variant}<small>{protocols[item.protocol] ?? item.protocol}
            {item.repetition_id != null && ` · 重复 ${item.repetition_id}`}</small></span></td>
          <td data-label="状态"><span>{statuses[item.status] ?? item.status}
            {item.model_status && <small>{modelStatusLabel(item.model_status)}</small>}
            {item.reason && <small><code>{item.reason}</code></small>}</span></td>
          <td data-label="耗时">{item.elapsed_seconds == null ? '—' : `${item.elapsed_seconds.toFixed(1)} 秒`}</td>
          <td data-label="账本费用"><span>{money(item.usage.charged_microusd)}<small>{item.usage.attempts} 次调用</small></span></td>
        </tr>)}</tbody>
      </table> : <p className="muted">该批次暂无槽位。</p>}
      {data.next_cursor && <button type="button" disabled={loading} onClick={() => setCursor(data.next_cursor!)}>加载更多槽位</button>}
    </>}
  </section>;
}

export function Evaluations() {
  const [data, setData] = useState<Batches | null>(null);
  const [cursor, setCursor] = useState('');
  const [revision, setRevision] = useState(0);
  const [selected, setSelected] = useState(new URLSearchParams(location.search).get('batch') ?? '');
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    const query = cursor ? `?${new URLSearchParams({ cursor })}` : '';
    void api<Batches>(`/evaluations${query}`, { signal: controller.signal })
      .then(page => setData(current => ({ ...page, batches: cursor ? [...current?.batches ?? [], ...page.batches] : page.batches })))
      .catch(reason => { if (!controller.signal.aborted) setError(reason); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [cursor, revision]);
  function selectBatch(id: string) {
    setSelected(id);
    history.replaceState(null, '', id ? `/evaluations?${new URLSearchParams({ batch: id })}` : '/evaluations');
  }
  return <>
    <div className="page-heading"><div><h1>配对评测</h1><p>查看基线、完整智能诊断和去图消融的同窗运行。</p></div></div>
    <section className="surface inset">
      <div className="toolbar"><label>评测批次<select value={selected} onChange={event => selectBatch(event.target.value)}>
        <option value="">选择批次</option>
        {selected && !data?.batches.some(row => row.batch_id === selected) && <option value={selected}>{selected}</option>}
        {data?.batches.map(row => <option key={row.batch_id} value={row.batch_id}>{row.suite} · {statuses[row.status] ?? row.status} · {row.batch_id}</option>)}
      </select></label>
      {data?.next_cursor && <button type="button" disabled={loading} onClick={() => setCursor(data.next_cursor!)}>加载更多批次</button>}</div>
      <ErrorMessage error={error} />
      {error != null && <button type="button" onClick={() => setRevision(revision + 1)}>重新读取批次</button>}
      {loading ? <p role="status">正在读取批次…</p> : !error && !data?.batches.length && <p className="muted">暂无已登记的评测批次。</p>}
    </section>
    {selected && <EvaluationMatrix key={selected} id={selected} />}
  </>;
}
