import { entityKey, entityName, type Candidate, type Entity, type Quality, type Report } from '../types';

export const FUSION = 'deterministic_rrf_v1';
const REFERENCE = 'baro_rcaeval_pinned';
const labels: Record<string, string> = {
  baro_engineering_v1: 'BARO 工程基线',
  strix_engineering_v1: 'STRIX 工程基线',
  baro_rcaeval_pinned: 'BARO 原始对照',
};

function Candidates({ items, onEvidence }: { items: Candidate[]; onEvidence: (entity: Entity) => void }) {
  if (!items.length) return <p className="muted">没有符合该方法异常条件的候选。</p>;
  return <ul className="ranking-list">{items.map(item => <li key={entityKey(item.entity)}>
    <span className="rank">{item.rank}</span>
    <div><strong>{item.entity.service_name}</strong><small>{item.entity.service_namespace} · {item.evidence_ids.length} 条支持证据</small></div>
    <span className="score" aria-label={`分数 ${item.score.toPrecision(4)}`}>{item.score.toPrecision(4)}</span>
    <button type="button" onClick={() => onEvidence(item.entity)}>查看证据<span className="sr-only"> {entityName(item.entity)}</span></button>
  </li>)}</ul>;
}

export function Rankings({ report, onEvidence }: { report: Report; onEvidence: (entity: Entity) => void }) {
  const fusion = report.methods[FUSION];
  const rows = fusion?.ranking ?? [];
  const other = Object.entries(report.methods).filter(([method]) => method !== FUSION);
  const quality = report.quality ?? [];
  const warnings = quality.filter(item => ['partial', 'error', 'unsupported', 'unavailable'].includes(item.status));
  return <section className="surface inset" aria-labelledby="candidate-heading">
    <div className="section-heading"><h2 id="candidate-heading">融合候选</h2><span className={`badge ${report.status === 'insufficient_evidence' ? 'state-partial' : 'state-completed'}`}>{report.status === 'insufficient_evidence' ? '证据不足' : '暂定候选'}</span></div>
    <p className="muted">{report.status === 'insufficient_evidence' ? '指标与链路没有提供符合异常门槛的融合候选。' : 'RRF 分数由方法排名计算。'} 共 {report.evidence_count} 条证据。</p>
    <Candidates items={rows.slice(0, 3)} onEvidence={onEvidence} />
    {rows.length > 3 && <details><summary>展开其余 {rows.length - 3} 个候选</summary><Candidates items={rows.slice(3)} onEvidence={onEvidence} /></details>}
    <details open={report.status === 'insufficient_evidence' || warnings.length > 0}>
      <summary>数据质量{warnings.length ? ` · ${warnings.length} 项限制` : ''}</summary>
      {quality.length ? <ul className="quality-list">{quality.map((item: Quality, index) => <li key={index}>
        <strong>{item.source} / {item.modality}</strong> <span className="badge">{item.status}</span>
        {item.entity && ` · ${entityName(item.entity)}`}{item.segment && ` · ${item.segment}`}{item.reason && <div><code>{item.reason}</code></div>}
        <details><summary>质量记录</summary><pre>{JSON.stringify(item, null, 2)}</pre></details>
      </li>)}</ul> : <p className="muted">无质量记录。</p>}
    </details>
    {other.map(([name, method]) => <details key={name} className={name === REFERENCE ? 'reference-method' : ''}>
      <summary>{labels[name] ?? name} · {method.ranking.length} 个候选</summary>
      {name === REFERENCE && <p className="muted">对照结果独立展示。</p>}
      <Candidates items={method.ranking} onEvidence={onEvidence} />
      <details><summary>查看方法诊断记录</summary><pre>{JSON.stringify(method.diagnostics, null, 2)}</pre></details>
    </details>)}
  </section>;
}
