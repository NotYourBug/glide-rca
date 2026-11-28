import { formatNs, type Run, type Window } from '../types';

export const stateLabel: Record<string, string> = {
  queued: '排队中', collecting: '采集中', ranking: '排序中', completed: '执行完成', partial: '部分数据完成',
  failed: '执行失败', cancelled: '已取消', interrupted: '执行中断',
};

export function RunStatus({ run }: { run: Run }) {
  const waiting = run.state === 'queued' && typeof run.ready_at === 'string' && Date.parse(run.ready_at) > Date.now();
  return <span className={`badge state-${run.state}`}>
    {run.stop_pending && run.state === 'cancelled' ? '已取消，正在停止执行' : waiting ? '排队中 · 等待数据' : stateLabel[run.state] ?? run.state}
  </span>;
}

const alertLabels: Record<string, string> = { firing: '告警触发', resolved: '告警已恢复', not_applicable: '不适用', unknown: '未知' };
export function AlertStatus({ state }: { state: string }) {
  return <span className={`badge alert-${state}`}>{alertLabels[state] ?? state}</span>;
}

export function WindowDetails({ window, readyAt }: { window: Window; readyAt?: string }) {
  return <dl className="facts window-facts">
    <div><dt>协议</dt><dd><code>{window.protocol}</code></dd></div>
    <div><dt>基线窗口</dt><dd>{formatNs(window.baseline_start_ns)}<br />至 {formatNs(window.baseline_end_ns)}</dd></div>
    <div><dt>异常窗口</dt><dd>{formatNs(window.anomaly_start_ns)}<br />至 {formatNs(window.as_of_ns)}</dd></div>
    <div><dt>可领取时间</dt><dd>{readyAt ?? formatNs(window.ready_at_ns)}</dd></div>
  </dl>;
}
