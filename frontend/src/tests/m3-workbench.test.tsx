import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { AgentReport } from '../components/AgentReport';
import { CreateIncident } from '../pages/CreateIncident';
import { Evaluations } from '../pages/Evaluations';
import { analysis, batch, candidate, evidenceId, fact, run } from './m3-fixtures';

afterEach(() => {
  cleanup();
  history.replaceState(null, '', '/');
  vi.unstubAllGlobals();
});

it('显式选择智能分析才提交 agent 模式', async () => {
  const fetch = vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method !== 'POST') return Response.json({ items: [{ id: 'demo', services: [] }] });
    expect(JSON.parse(String(init.body))).toEqual({ mode: 'online', environment_id: 'demo', diagnosis_mode: 'agent' });
    return Response.json({ incident_id: run.incident_id, run_id: run.id, window: run.window, ready_at: run.ready_at });
  });
  vi.stubGlobal('fetch', fetch);
  render(<CreateIncident />);
  const submit = screen.getByRole<HTMLButtonElement>('button', { name: '提交诊断' });
  await waitFor(() => expect(submit.disabled).toBe(false));
  fireEvent.click(screen.getByRole('checkbox', { name: '增加智能分析' }));
  fireEvent.click(submit);
  expect(await screen.findByRole('heading', { name: '已接单' })).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('读取同运行的事实与原始证据，支持键盘焦点返回', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    expect(url).toBe(`/api/v1/runs/${run.id}/analysis/facts/${fact.fact_id}`);
    return Response.json(fact);
  }));
  const onEvidence = vi.fn();
  const view = render(<AgentReport runId={run.id} report={analysis} baseline={[candidate]} onEvidence={onEvidence} />);
  expect(screen.getByText('mall / frontend-proxy')).toBeTruthy();
  expect(screen.getByText('mall / payment', { selector: 'strong' })).toBeTruthy();
  const open = screen.getByRole('button', { name: '支持事实 1' });
  open.focus();
  fireEvent.click(open);
  expect(document.activeElement).toBe(screen.getByRole('heading', { name: '派生事实' }));
  fireEvent.click(await screen.findByRole('button', { name: '原始证据 1' }));
  expect(onEvidence).toHaveBeenCalledWith(evidenceId);
  fireEvent.click(screen.getByRole('button', { name: '关闭事实' }));
  expect(document.activeElement).toBe(open);
  expect(view.container.querySelector('a[href$="format=zip"]')).toBeTruthy();
});

it('评测页展示固定分母、未尝试槽位及消融重复', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) =>
    Response.json(url.endsWith('/evaluations') ? { batches: [batch], next_cursor: null } : batch)));
  render(<Evaluations />);
  await screen.findByRole('option', { name: /re2-ob/ });
  fireEvent.change(screen.getByLabelText('评测批次'), { target: { value: batch.batch_id } });
  expect(await screen.findByText('360')).toBeTruthy();
  expect(screen.getByText(/重复 2/)).toBeTruthy();
  expect(screen.getByText('去图消融')).toBeTruthy();
  expect(screen.getByRole('table')).toBeTruthy();
});
