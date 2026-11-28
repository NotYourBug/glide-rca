import { useEffect, useState } from 'react';
import { api } from '../api';
import { ErrorMessage } from '../App';
import { formatNs, type Capability, type Environment, type Items } from '../types';

const statusLabels: Record<string, string> = {
  healthy: '正常', degraded: '降级', stale: '探测过期', unknown: '未知', unavailable: '不可用',
  firing: '告警触发', insufficient_traffic: '低流量', inactive: '未触发', resolved: '已恢复', disabled: '未启用',
  warming_up: '预热中', available: '可用', ok: '正常', normal: '未触发', pending: '待确认触发', stopped: '已停止',
};
const capabilityLabels: Record<string, string> = {
  'source:prometheus': 'Prometheus 指标', 'source:opensearch': 'OpenSearch 日志', 'source:jaeger': 'Jaeger 链路',
  'source:alert_pipeline': '独立告警管线', 'source:alert_metrics': '独立告警管线', poller: '独立告警管线轮询', worker: '诊断执行器',
};

export function Sources() {
  const [environments, setEnvironments] = useState<Environment[]>([]);
  const [environmentId, setEnvironmentId] = useState('');
  const [capabilities, setCapabilities] = useState<Capability[] | null>(null);
  const [cadence, setCadence] = useState<number | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    async function load() {
      const options = { signal: controller.signal };
      if (!environmentId) {
        const { items } = await api<Items<Environment>>('/environments', options);
        setEnvironments(items);
        setEnvironmentId(items[0]?.id ?? '');
        return;
      }
      const { items, m1_red_cadence_seconds } = await api<Items<Capability> & { m1_red_cadence_seconds: number }>(`/environments/${encodeURIComponent(environmentId)}/capabilities`, options);
      setCapabilities(items.some(item => item.key === 'poller') ? items : [
        ...items, { key: 'poller', status: 'unavailable', reason: 'not_probed', checked_at_ns: null, data: null },
      ]);
      setCadence(m1_red_cadence_seconds);
    }
    void load().catch(reason => { if (!controller.signal.aborted) setError(reason); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [environmentId, revision]);

  return <>
    <div className="page-heading"><div><h1>数据源</h1><p>查看各环境的数据可达性与告警规则状态。</p></div></div>
    <section className="surface inset">
      <div className="toolbar"><label>环境<select value={environmentId} onChange={event => { setCapabilities(null); setEnvironmentId(event.target.value); }}><option value="" disabled>选择环境</option>{environments.map(item => <option key={item.id}>{item.id}</option>)}</select></label><button type="button" disabled={loading} onClick={() => setRevision(revision + 1)}>刷新状态</button></div>
      <ErrorMessage error={error} />
      {loading && <p role="status">正在读取能力状态…</p>}
      {!loading && error == null && !capabilities?.length && <p className="muted">暂无能力探测记录。</p>}
      {capabilities?.length ? <ul className="capabilities">{capabilities.map(item => <li key={item.key}>
        <div className="section-heading"><h2>{capabilityLabels[item.key] ?? (item.key.startsWith('rule:') ? `规则 ${item.key.slice(5)}` : item.key)}</h2><span className={`badge capability-${item.status}`}>{statusLabels[item.status] ?? item.status}</span></div>
        <p className="muted">最近探测 {formatNs(item.checked_at_ns)}</p>
        {item.reason && <p>原因 <code>{item.reason}</code></p>}
        {item.data != null && <details><summary>查看探测详情</summary><pre>{JSON.stringify(item.data, null, 2)}</pre></details>}
      </li>)}</ul> : null}
    </section>
    <section className="surface inset"><h2>采样限制</h2><p>诊断沿用 M1 的指标、日志和链路采集。{cadence && <>M1 RED 指标采样间隔为 {cadence} 秒。</>}链路完整性和日志覆盖率会影响可用证据。独立的 10 秒告警管线用于规则判定。</p></section>
  </>;
}
