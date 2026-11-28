import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useVisiblePoll } from '../api';
import { AlertStatus, RunStatus } from '../components/RunStatus';
import { EvidencePanel } from '../components/EvidencePanel';
import { CreateIncident } from '../pages/CreateIncident';
import { formatNs, inputNs, type Run } from '../types';

const stamp = '1700000000123456789';
const windowValue = {
  environment_id: 'demo', protocol: 'online' as const, incident_time_ns: stamp, baseline_start_ns: stamp,
  baseline_end_ns: stamp, anomaly_start_ns: stamp, as_of_ns: stamp, ready_at_ns: stamp,
};
const run: Run = {
  id: 'run', incident_id: 'incident', state: 'cancelled', stop_pending: true, trigger: 'initial',
  parent_run_id: null, reason: null, window: windowValue, ready_at_ns: stamp,
  ready_at: '2023-11-14T22:13:20.123456789Z', elapsed_seconds: null, report_status: null,
  quality: null, top_candidates: [], snapshot_id: null,
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe('事故工作台', () => {
  it('保留精确 ns，并分别描述告警恢复和执行停止', () => {
    expect(formatNs(stamp)).toBe('2023-11-14 22:13:20.123456789 UTC');
    expect(inputNs('2023-11-14T22:13:20.123')).toBe('1700000000123000000');
    render(<><AlertStatus state="resolved" /><RunStatus run={run} /></>);
    expect(screen.getByText('告警已恢复')).toBeTruthy();
    expect(screen.getByText('已取消，正在停止执行')).toBeTruthy();
  });

  it('网络响应丢失后用同一幂等键重试，并聚焦错误', async () => {
    const requests: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_input: string, init?: RequestInit) => {
      if (init?.method !== 'POST') return Response.json({ items: [{ id: 'demo', services: [] }] });
      requests.push(new Headers(init.headers).get('Idempotency-Key') ?? '');
      if (requests.length === 1) throw new TypeError('simulated connection drop');
      expect(JSON.parse(String(init.body))).toEqual({ mode: 'online', environment_id: 'demo' });
      return Response.json({ incident_id: 'incident', run_id: 'run', window: windowValue, ready_at_ns: stamp, ready_at: run.ready_at }, { status: 202 });
    }));
    render(<CreateIncident />);
    const submit = screen.getByRole<HTMLButtonElement>('button', { name: '提交诊断' });
    await waitFor(() => expect(submit.disabled).toBe(false));
    fireEvent.click(submit);
    expect((await screen.findByRole('alert')).textContent).toContain('连接中断');
    expect(screen.getByRole('alert')).toBe(document.activeElement);
    fireEvent.click(submit);
    await screen.findByRole('heading', { name: '已接单' });
    expect(requests).toEqual([requests[0], requests[0]]);
    expect(requests[0]).toMatch(/^[0-9a-f-]{36}$/);
  });

  it('证据筛选使用 M1 实体键，恶意日志按普通文本显示', async () => {
    Object.assign(HTMLDialogElement.prototype, {
      showModal(this: HTMLDialogElement) { this.open = true; },
      close(this: HTMLDialogElement) { this.open = false; },
    });
    const entity = { environment_id: 'demo', service_namespace: 'mall', service_name: 'payment' };
    const evidence = { evidence_id: 'log-1', entity, modality: 'logs', start_time_ns: stamp, end_time_ns: stamp,
      source_locator: { source: 'opensearch' }, transform_version: 'glide.normalize.v1', parent_ids: [] };
    const payload = '<img src=x onerror=alert(1)>';
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/log-1')) return Response.json({ evidence, modality: 'logs', normalized: { body: payload }, source: { body: payload }, truncated: false });
      expect(new URL(url, 'http://127.0.0.1').searchParams.get('entity_key')).toBe('["demo","mall","payment"]');
      return Response.json({ items: [evidence], next_cursor: null });
    }));
    const view = render(<EvidencePanel runId="run" entity={entity} onClose={() => {}} />);
    fireEvent.click(await screen.findByRole('button', { name: /日志 · payment/ }));
    const previews = await screen.findAllByText(/<img src=x onerror=alert\(1\)>/);
    expect(previews[0].tagName).toBe('PRE');
    expect(view.container.querySelector('img')).toBeNull();
  });

  it('轮询失败退避，隐藏暂停，恢复时重取并在卸载时中止', async () => {
    vi.useFakeTimers();
    let hidden = false;
    vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
    const poll = vi.fn<(signal: AbortSignal) => Promise<number | null>>()
      .mockRejectedValueOnce(new Error('断线'))
      .mockResolvedValue(2000);
    function Status() {
      const error = useVisiblePoll(poll, 'run');
      return <p>{error ? '断连' : '已连接'}</p>;
    }
    const view = render(<Status />);
    await act(async () => { await vi.advanceTimersByTimeAsync(1999); });
    expect(screen.getByText('断连')).toBeTruthy();
    expect(poll).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(poll).toHaveBeenCalledTimes(2);
    expect(screen.getByText('已连接')).toBeTruthy();
    hidden = true;
    fireEvent(document, new Event('visibilitychange'));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(poll).toHaveBeenCalledTimes(2);
    hidden = false;
    await act(async () => { fireEvent(document, new Event('visibilitychange')); });
    expect(poll).toHaveBeenCalledTimes(3);
    view.unmount();
    expect(poll.mock.calls[2][0].aborted).toBe(true);
  });
});
