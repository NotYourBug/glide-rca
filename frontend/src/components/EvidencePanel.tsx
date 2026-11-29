import { useEffect, useRef, useState } from 'react';
import { api, runPath } from '../api';
import { ErrorMessage } from '../App';
import { entityKey, entityName, formatNs, type Entity, type Evidence, type EvidenceDetails, type Modality, type Page } from '../types';

const modalityLabels = { metrics: '指标', logs: '日志', traces: '链路' };

export function EvidencePanel({ runId, entity, initialEvidenceId, onClose }: {
  runId: string; entity: Entity | null; initialEvidenceId?: string; onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [modality, setModality] = useState<Modality | ''>('');
  const [page, setPage] = useState<Page<Evidence> | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [evidenceId, setEvidenceId] = useState<string | null>(initialEvidenceId ?? null);
  const [detail, setDetail] = useState<EvidenceDetails | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [detailError, setDetailError] = useState<unknown>(null);
  const [revision, setRevision] = useState(0);
  const resolution = detail?.normalized && typeof detail.normalized === 'object' ? detail.normalized.source_resolution_ns : null;

  useEffect(() => {
    const element = dialog.current;
    const previous = document.activeElement;
    element?.showModal();
    return () => {
      element?.close();
      if (previous instanceof HTMLElement) previous.focus();
    };
  }, []);

  useEffect(() => {
    if (initialEvidenceId) return;
    const controller = new AbortController();
    const query = new URLSearchParams({ page_size: '20' });
    if (entity) query.set('entity_key', entityKey(entity));
    if (modality) query.set('modality', modality);
    if (cursor) query.set('cursor', cursor);
    setLoading(true);
    setError(null);
    void api<Page<Evidence>>(`${runPath(runId)}/evidence?${query}`, { signal: controller.signal })
      .then(data => setPage(current => ({ ...data, items: cursor ? [...(current?.items ?? []), ...data.items] : data.items })))
      .catch(reason => { if (!controller.signal.aborted) setError(reason); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [runId, entity, modality, cursor, revision, initialEvidenceId]);

  useEffect(() => {
    if (!evidenceId) return;
    const controller = new AbortController();
    setDetail(null);
    setDetailError(null);
    void api<EvidenceDetails>(`${runPath(runId)}/evidence/${encodeURIComponent(evidenceId)}`, { signal: controller.signal })
      .then(setDetail).catch(reason => { if (!controller.signal.aborted) setDetailError(reason); });
    return () => controller.abort();
  }, [runId, evidenceId, revision]);

  return <dialog className="evidence-drawer" ref={dialog} aria-labelledby="evidence-heading" onCancel={event => { event.preventDefault(); onClose(); }}>
    <header className="section-heading"><h2 id="evidence-heading">证据</h2><button type="button" onClick={onClose} autoFocus>关闭</button></header>
    <div className="drawer-body">
      {!initialEvidenceId && <><p>{entity ? entityName(entity) : '快照全部实体'}</p>
      <label>模态<select value={modality} onChange={event => { setModality(event.target.value as Modality | ''); setPage(null); setCursor(null); setEvidenceId(null); }}>
        <option value="">全部模态</option>{Object.entries(modalityLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      <ErrorMessage error={error} />
      {loading && <p className="muted" role="status">正在加载证据…</p>}
      {page?.items.length ? <ul className="evidence-list">{page.items.map(item => <li key={item.evidence_id}>
        <button type="button" aria-pressed={item.evidence_id === evidenceId} onClick={() => setEvidenceId(item.evidence_id)}>
          <strong>{modalityLabels[item.modality] ?? item.modality} · {item.entity?.service_name ?? '未解析实体'}</strong>
          <small>{formatNs(item.start_time_ns)} · {item.evidence_id.slice(0, 12)}</small>
        </button>
      </li>)}</ul> : !loading && error == null && <p className="empty">该筛选条件下没有证据。</p>}
      {page?.next_cursor && <button type="button" disabled={loading} onClick={() => error ? setRevision(revision + 1) : setCursor(page.next_cursor)}>加载更多证据</button>}
      {error != null && !page?.next_cursor && <button type="button" onClick={() => setRevision(revision + 1)}>重试读取</button>}
      </>}
      {evidenceId && <div className="evidence-detail" aria-live="polite">
        <h3>证据预览</h3>
        <ErrorMessage error={detailError} />
        {detailError != null && <button type="button" onClick={() => setRevision(revision + 1)}>重试预览</button>}
        {detail ? <>
          {detail.truncated && <p className="notice">预览已截断。</p>}
          <dl className="facts">
            <div><dt>来源</dt><dd>{String(detail.evidence.source_locator?.source ?? '未知')}</dd></div>
            <div><dt>事件时间</dt><dd>{formatNs(detail.evidence.start_time_ns)}{detail.evidence.end_time_ns && detail.evidence.start_time_ns !== detail.evidence.end_time_ns && <> 至 {formatNs(detail.evidence.end_time_ns)}</>}</dd></div>
            <div><dt>源时间精度</dt><dd>{resolution != null ? `${String(resolution)} ns` : '源未提供'}</dd></div>
            <div><dt>转换版本</dt><dd>{detail.evidence.transform_version ?? '—'}</dd></div>
            <div><dt>证据 ID</dt><dd><code>{detail.evidence.evidence_id}</code></dd></div>
          </dl>
          <details open><summary>规范值</summary><pre>{detail.normalized == null ? '无可用规范值' : JSON.stringify(detail.normalized, null, 2)}</pre></details>
          <details><summary>盲源预览</summary><pre>{detail.source == null ? '无可用源预览' : JSON.stringify(detail.source, null, 2)}</pre></details>
          <details><summary>血缘定位</summary><pre>{detail.evidence.source_locator ? JSON.stringify({ source_locator: detail.evidence.source_locator, parent_ids: detail.evidence.parent_ids }, null, 2) : '无可用血缘定位'}</pre></details>
        </> : detailError == null && <p>正在读取预览…</p>}
      </div>}
    </div>
  </dialog>;
}
