import { useEffect, useRef, useState, type FormEvent } from 'react';
import { api, endpoint, runPath, useMutation } from '../api';
import { ErrorMessage } from '../App';
import { entityName, formatNs, modelStatusLabel, money, phaseLabel, type Analysis, type AnalysisFact, type Candidate } from '../types';

const grades: Record<string, string> = {
  supported: '证据支持', provisional: '暂定', insufficient_evidence: '证据不足',
};
const actions: Record<string, string> = {
  inspect_resources: '检查资源使用', inspect_server_errors: '核查服务端错误', inspect_dependencies: '核查依赖关系',
  review_capacity: '复核资源容量', reproduce_in_test: '在测试环境复现', improve_monitoring: '补充监控覆盖',
  add_regression_test: '增加回归测试', collect_evidence: '人工补充证据',
};
const categories: Record<string, string> = { mitigate: '即时缓解', repair: '永久修复', prevent: '预防' };
const factNames: Record<string, string> = {
  metric_anomaly: '指标异常', server_anomaly: '服务端链路异常', observed_server_error: '观测到服务端错误',
  resource_measurement: '完整资源测量', observed_edge: '观测调用关系', log_group: '日志摘要',
  metric_samples: '指标样本', server_span_sample: '服务端链路样本',
};
const mechanisms: Record<string, string> = {
  unknown: '机制未定', cpu_saturation: 'CPU 饱和', memory_pressure: '内存压力',
  server_errors: '服务端错误', server_latency: '服务端延迟', dependency_impact: '依赖影响',
};
const stops: Record<string, string> = {
  supported_early_stop: '达到证据门槛', no_observed_edge: '无观测调用边', neighbors_exhausted: '已查完一跳邻居',
  entity_limit: '达到实体数量上限', deadline_exceeded: '阶段时限已到', budget_blocked: '预算不足',
};
const stages: Record<string, string> = { success: '成功', failed: '失败', partial: '部分完成', skipped: '跳过' };

function Facts({ ids, label, onOpen }: { ids: string[]; label: string; onOpen: (id: string) => void }) {
  return ids.length ? <div className="toolbar fact-buttons">{ids.map((id, i) =>
    <button type="button" key={id} title={id} onClick={() => onOpen(id)}>{label} {i + 1}</button>
  )}</div> : null;
}

function FactPreview({ runId, id, onEvidence, onClose }: {
  runId: string; id: string; onEvidence: (id: string) => void; onClose: () => void;
}) {
  const [fact, setFact] = useState<AnalysisFact | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [revision, setRevision] = useState(0);
  const [parents, setParents] = useState(12);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    void api<AnalysisFact>(`${runPath(runId)}/analysis/facts/${encodeURIComponent(id)}`, { signal: controller.signal })
      .then(setFact).catch(reason => { if (!controller.signal.aborted) setError(reason); });
    return () => controller.abort();
  }, [runId, id, revision]);
  return <section className="fact-preview" aria-label="派生事实预览">
    <div className="section-heading"><h3 tabIndex={-1} ref={heading}>派生事实</h3><button type="button" onClick={onClose}>关闭事实</button></div>
    <ErrorMessage error={error} />
    {error != null && <button type="button" onClick={() => setRevision(revision + 1)}>重试读取事实</button>}
    {!fact && !error && <p role="status">正在读取事实…</p>}
    {fact && <>
      <p><strong>{factNames[fact.kind] ?? fact.kind}</strong> · {entityName(fact.entity)} · <code>{fact.alias}</code></p>
      <p>{formatNs(fact.start_time_ns)} 至 {formatNs(fact.end_time_ns)}</p>
      <details><summary>事实测量值</summary><pre>{JSON.stringify(fact.values, null, 2)}</pre></details>
      <Facts ids={fact.parent_ids.slice(0, parents)} label="原始证据" onOpen={onEvidence} />
      {parents < fact.parent_ids.length && <button type="button" onClick={() => setParents(parents + 12)}>更多原始证据（共 {fact.parent_ids.length} 条）</button>}
    </>}
  </section>;
}

function Feedback({ runId }: { runId: string }) {
  const { post, busy } = useMutation();
  const [error, setError] = useState<unknown>(null);
  const [sent, setSent] = useState(false);
  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const note = String(fields.get('note') ?? '').trim();
    setError(null);
    try {
      const result = await post(`${runPath(runId)}/feedback`, { status: fields.get('status'), ...(note ? { note } : {}) });
      if (result) setSent(true);
    } catch (reason) { setError(reason); }
  }
  return <details><summary>提交人工反馈</summary>
    {sent ? <p role="status">反馈已保存。</p> : <form className="form-fields compact-form" onSubmit={send}>
      <label>诊断判断<select name="status" required defaultValue="">
        <option value="" disabled>选择判断</option><option value="correct">定位正确</option>
        <option value="incorrect">定位错误</option><option value="insufficient">证据不足</option>
      </select></label>
      <label>本机备注（可选）<textarea name="note" rows={2} maxLength={500} /></label>
      <button type="submit" disabled={busy}>{busy ? '正在提交…' : '保存反馈'}</button>
      <ErrorMessage error={error} focus />
    </form>}
  </details>;
}

export function AgentReport({ runId, report, baseline, onEvidence }: {
  runId: string; report: Analysis; baseline: Candidate[]; onEvidence: (id: string) => void;
}) {
  const [fact, setFact] = useState<string | null>(null);
  const previous = useRef<HTMLElement | null>(null);
  const entity = (alias: string) => report.entities[alias]?.service_name ?? alias;
  const openFact = (id: string) => {
    if (document.activeElement instanceof HTMLElement) previous.current = document.activeElement;
    setFact(id);
  };
  const closeFact = () => { setFact(null); previous.current?.focus(); };
  const path = `${runPath(runId)}/analysis`;
  return <section className="surface inset agent-report" aria-labelledby="agent-report-heading">
    <div className="section-heading"><h2 id="agent-report-heading">智能分析</h2>
      <span className={`badge state-${report.status === 'supported' ? 'completed' : 'partial'}`}>{grades[report.status] ?? report.status}</span>
    </div>
    <p>{modelStatusLabel(report.model_status)}{report.partial && ' · 部分阶段未完成'}{report.mock && ' · 模拟运行'}</p>
    {report.usage && <p className="muted">账本费用 <strong>{money(report.usage.charged_microusd)}</strong> · {report.usage.attempts} 次请求
      {report.usage.unknown_microusd ? ` · 含 ${money(report.usage.unknown_microusd)} 未核实费用` : ''}{report.usage.overshoot && ' · 已超过预占'}</p>}
    {report.archive_truncated && <p className="notice">归档已裁剪至大小上限。</p>}
    <div className="analysis-comparison">
      <div><h3>确定性基线</h3>{baseline.length ? <ol>{baseline.slice(0, 6).map(row =>
        <li key={entityName(row.entity)}>{entityName(row.entity)}</li>
      )}</ol> : <p className="muted">暂无可显示的基线候选。</p>}</div>
      <div><h3>{report.model_status === 'baseline_fallback' || report.model_status === 'budget_blocked' ? '基线回退结果' : '智能排序'}</h3>
        {report.ranking.length ? <ol>{report.ranking.map(row => <li key={row.alias}>
          <strong>{entityName(row.entity)}</strong> <span className="badge">{grades[row.status] ?? row.status}</span>
          <small>{mechanisms[row.mechanism] ?? row.mechanism}{row.admission === 'observed_server_error' ? ' · 一跳错误观测晋升' : ''}</small>
          <Facts ids={row.fact_ids} label="支持事实" onOpen={openFact} />
          <Facts ids={row.counter_fact_ids} label="反证" onOpen={openFact} />
          {row.gaps.length > 0 && <small>覆盖说明 <code>{row.gaps.join(' · ')}</code></small>}
        </li>)}</ol> : <p className="muted">没有符合证据要求的候选。</p>}
      </div>
    </div>
    {fact && <FactPreview key={fact} runId={runId} id={fact} onEvidence={onEvidence} onClose={closeFact} />}
    <details><summary>调查分支和阶段</summary>
      {report.branches.length ? <ul>{report.branches.map(row => <li key={row.seed}>
        <strong>{entity(row.seed)}</strong> · {stops[row.stop_reason] ?? row.stop_reason}
        <small>实际调查 {row.visited.length ? row.visited.map(entity).join('、') : '无'}</small>
      </li>)}</ul> : <p className="muted">无调查分支。</p>}
      <ul>{report.stages.map(row => <li key={row.role}>{phaseLabel(row.role)} · {stages[row.status] ?? row.status}
        {row.reason && <> · <code>{row.reason}</code></>}{row.context_truncated && ' · 已裁剪上下文'}</li>)}</ul>
      <Facts ids={report.conflict_fact_ids} label="综合反证" onOpen={openFact} />
      {report.gaps.length > 0 && <p>数据缺口 <code>{report.gaps.join(' · ')}</code></p>}
      {report.quality.length > 0 && <ul>{report.quality.map(row =>
        <li key={`${row.modality}:${row.status}`}>{row.modality} · {row.status} · {row.count}</li>
      )}</ul>}
    </details>
    {(report.observed_edges.length > 0 || report.impacts.length > 0) && <details><summary>调用关系与推断影响</summary>
      {report.observed_edges.length > 0 && <><h3>观测调用</h3><ul>{report.observed_edges.map(row =>
        <li key={row.alias}>{entity(row.caller)} → {entity(row.callee)} <Facts ids={[row.fact_id]} label="调用事实" onOpen={openFact} /></li>
      )}</ul></>}
      {report.impacts.length > 0 && <><h3>推断影响</h3><ul>{report.impacts.map((row, index) =>
        <li key={index}>{entity(row.source)} → {entity(row.target)}<small>观测调用 {entity(row.observed_caller)} → {entity(row.observed_callee)}</small>
          <Facts ids={row.fact_ids} label="影响依据" onOpen={openFact} /></li>
      )}</ul></>}
    </details>}
    <details><summary>人工处置建议</summary>
      {report.suggestions.map((row, index) => <div className="operator-action" key={index}>
        <h3>{categories[row.category] ?? row.category} · {actions[row.action] ?? row.action}</h3>
        {row.entity && <p>{entityName(row.entity)}</p>}
        <dl className="facts">
          <div><dt>前置检查</dt><dd>{row.precheck}</dd></div>
          <div><dt>验证条件</dt><dd>{row.verification}</dd></div>
          <div><dt>影响范围</dt><dd>{row.impact}</dd></div>
        </dl>
        <Facts ids={row.fact_ids} label="建议依据" onOpen={openFact} />
      </div>)}
    </details>
    <Feedback runId={runId} />
    <div className="toolbar" aria-label="智能分析下载">
      <a className="button" href={endpoint(`${path}/export?format=json`)} download>分析 JSON</a>
      <a className="button" href={endpoint(`${path}/export?format=markdown`)} download>分析 Markdown</a>
      <a className="button" href={endpoint(`${path}/export?format=zip`)} download>分析归档 ZIP</a>
    </div>
  </section>;
}
