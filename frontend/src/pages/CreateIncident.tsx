import { useEffect, useState, type FormEvent } from 'react';
import { api, incidentPath, useMutation } from '../api';
import { ErrorMessage } from '../App';
import { WindowDetails } from '../components/RunStatus';
import { entityKey, entityName, formatNs, inputNs, type Environment, type Items, type Page, type ReceivedRun, type Snapshot } from '../types';

export function CreateIncident() {
  const [mode, setMode] = useState<'online' | 'snapshot'>('online');
  const [environments, setEnvironments] = useState<Environment[]>([]);
  const [environmentId, setEnvironmentId] = useState('');
  const [snapshots, setSnapshots] = useState<Snapshot[]>([]);
  const [snapshotId, setSnapshotId] = useState('');
  const [cursor, setCursor] = useState<string | null>(null);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [error, setError] = useState<unknown>(null);
  const [received, setReceived] = useState<ReceivedRun | null>(null);
  const { post, busy } = useMutation();
  const environment = environments.find(item => item.id === environmentId);
  const snapshot = snapshots.find(item => item.snapshot_id === snapshotId);

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    setLoading(true);
    setLoadError(null);
    async function load() {
      if (mode === 'online') {
        const result = await api<Items<Environment>>('/environments', options);
        setEnvironments(result.items);
        setEnvironmentId(current => current || result.items[0]?.id || '');
      } else {
        const query = cursor ? `?${new URLSearchParams({ cursor })}` : '';
        const result = await api<Page<Snapshot>>(`/snapshots${query}`, options);
        setSnapshots(current => cursor ? [...current, ...result.items] : result.items);
        setNextCursor(result.next_cursor);
      }
    }
    void load().catch(reason => { if (!options.signal.aborted) setLoadError(reason); })
      .finally(() => { if (!options.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [mode, cursor, revision]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || received) return;
    const fields = new FormData(event.currentTarget);
    setError(null);
    try {
      const incidentTime = String(fields.get('incident_time') ?? '');
      const asOf = String(fields.get('as_of') ?? '');
      const symptom = String(fields.get('symptom') ?? '').trim();
      const entry = environment?.services.find(service => entityKey(service) === fields.get('entry_entity'));
      const diagnosis = fields.get('agent') === 'on' ? { diagnosis_mode: 'agent' } : {};
      const payload = mode === 'snapshot' ? { mode, snapshot_id: snapshotId, ...diagnosis } : {
        mode,
        environment_id: environmentId,
        ...(entry ? { entry_entity: entry } : {}),
        ...(symptom ? { symptom } : {}),
        ...(incidentTime ? { incident_time_ns: inputNs(incidentTime) } : {}),
        ...(asOf ? { as_of_ns: inputNs(asOf) } : {}),
        ...diagnosis,
      };
      const result = await post<ReceivedRun>('/incidents', payload);
      if (result) setReceived(result);
    } catch (reason) { setError(reason); }
  }

  return <>
    <a className="back-link" href="/">← 事故列表</a>
    <div className="page-heading"><div><h1>新建事故</h1><p>选择在线采集或使用已注册的盲快照。</p></div></div>
    {received ? <section className="surface inset">
      <div aria-live="polite"><h2>已接单</h2></div><p>运行 ID <code>{received.run_id}</code></p>
      <WindowDetails window={received.window} readyAt={received.ready_at} />
      <a className="button primary" href={`${incidentPath(received.incident_id)}?${new URLSearchParams({ run: received.run_id })}`}>查看运行</a>
    </section> : <div className="form-layout">
      <form className="surface inset create-form" onSubmit={submit}>
        <fieldset disabled={busy}>
          <legend>诊断方式</legend>
          <div className="radio-group" onChange={() => setError(null)}>
            <label><input type="radio" name="mode" checked={mode === 'online'} onChange={() => setMode('online')} /> 在线采集</label>
            <label><input type="radio" name="mode" checked={mode === 'snapshot'} onChange={() => { setCursor(null); setMode('snapshot'); }} /> 快照重跑</label>
          </div>
          {loading && <p className="muted" role="status">正在加载选项…</p>}
          <ErrorMessage error={loadError} />
          {loadError != null && <button type="button" onClick={() => setRevision(revision + 1)}>重新加载</button>}
          {mode === 'online' ? <div className="form-fields">
            <label>环境<select required value={environmentId} onChange={event => setEnvironmentId(event.target.value)}><option value="">选择环境</option>{environments.map(item => <option key={item.id}>{item.id}</option>)}</select></label>
            <label>入口服务（可选）<select key={environmentId} name="entry_entity"><option value="">未指定</option>{environment?.services.map(entity => <option key={entityKey(entity)} value={entityKey(entity)}>{entityName(entity)}</option>)}</select></label>
            <label>事故时间（UTC，可选）<input type="datetime-local" name="incident_time" step="1" aria-describedby="incident-time-help" /></label>
            <small id="incident-time-help">留空时使用服务器当前时间。</small>
            <label>症状（可选）<textarea name="symptom" maxLength={2000} rows={4} /></label>
            <details><summary>高级选项</summary><label>历史截止（UTC，可选）<input name="as_of" type="datetime-local" step="1" /></label></details>
          </div> : <div className="form-fields">
            <label>已注册快照<select value={snapshotId} required onChange={event => setSnapshotId(event.target.value)}><option value="">选择快照</option>{snapshots.map(item => <option key={item.snapshot_id} value={item.snapshot_id}>{item.environment_id} · {formatNs(item.window.incident_time_ns)} · {item.snapshot_id}</option>)}</select></label>
            {nextCursor && <button type="button" disabled={loading} onClick={() => setCursor(nextCursor)}>加载更多快照</button>}
            {!loading && !snapshots.length && loadError == null && <p className="muted">暂无已注册盲快照。</p>}
          </div>}
          <div className="diagnosis-choice">
            <label className="check-label"><input type="checkbox" name="agent" /> 增加智能分析</label>
            <small>启用后先计算基线，再向 DeepSeek 发送经授权的脱敏事实。模型调用可能产生费用。 <a href="/sources#model-status">查看权限与额度</a></small>
          </div>
        </fieldset>
        <ErrorMessage error={error} focus />
        <button className="primary" type="submit" disabled={busy || loading || (mode === 'snapshot' ? !snapshotId : !environmentId)}>{busy ? '正在提交…' : '提交诊断'}</button>
      </form>
      <aside className="surface inset window-preview" aria-labelledby="window-heading">
        <h2 id="window-heading">协议与窗口</h2>
        {mode === 'online' ? <><p>协议 <code>online</code></p><p>基线为事故时间前 10 至 2 分钟。异常窗口从事故时间开始，截止按服务端的数据可见性和窗口规则确定。</p><p>历史截止须已可见，且最迟为事故时间后 30 分钟。接单后显示实际窗口和可领取时间。</p></> : snapshot ? <WindowDetails window={snapshot.window} /> : <p>快照重跑沿用注册快照的协议和窗口。选择快照后可查看窗口。</p>}
      </aside>
    </div>}
  </>;
}
