import { expect, test } from '@playwright/test';
import { createServer, type ViteDevServer } from 'vite';
import { analysis, batch, candidate, evidenceId, fact, run, stamp } from '../src/tests/m3-fixtures';

let server: ViteDevServer;
let base = '';

test.beforeAll(async () => {
  server = await createServer({
    server: { host: '127.0.0.1', port: 0 },
    plugins: [{
      name: 'mock-analysis-download',
      configureServer(vite) {
        vite.middlewares.use((request, response, next) => {
          if (request.url !== `/api/v1/runs/${run.id}/analysis/export?format=zip`) return next();
          response.setHeader('Content-Disposition', 'attachment; filename=analysis.zip');
          response.end('synthetic archive');
        });
      },
    }],
  });
  await server.listen();
  base = server.resolvedUrls!.local[0];
});
test.afterAll(async () => { await server?.close(); });

test('360px 模拟工作台对照基线、键盘查证、反馈、导出和评测', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 780 });
  let selected = false;
  let feedback = false;
  const original = { ...run, id: run.parent_run_id!, diagnosis_mode: undefined, model_status: undefined, phase: undefined };
  await page.route('**/api/v1/**', async route => {
    const path = new URL(route.request().url()).pathname.replace('/api/v1', '');
    if (path.endsWith('/analyze')) {
      expect(path).toBe(`/runs/${original.id}/analyze`);
      expect(route.request().method()).toBe('POST');
      expect(route.request().headers()['idempotency-key']).toMatch(/^[0-9a-f-]{36}$/);
      selected = true;
      return route.fulfill({ status: 202, json: { run_id: run.id, incident_id: run.incident_id } });
    }
    if (path.endsWith('/feedback')) {
      expect(route.request().postDataJSON()).toEqual({ status: 'correct' });
      feedback = true;
      return route.fulfill({ status: 201, json: { status: 'correct' } });
    }
    const responses: Record<string, unknown> = {
      [`/incidents/${run.incident_id}`]: {
        id: run.incident_id, environment_id: 'demo', symptom: '演示事故', incident_time_ns: stamp,
        source: 'replay', alert_state: 'not_applicable', runs: selected ? [run, original] : [original],
      },
      [`/runs/${original.id}`]: original,
      [`/runs/${run.id}`]: run,
      [`/runs/${run.id}/analysis`]: analysis,
      [`/runs/${run.id}/analysis/facts/${fact.fact_id}`]: fact,
      [`/runs/${run.id}/evidence/${evidenceId}`]: {
        evidence: { evidence_id: evidenceId, start_time_ns: stamp }, normalized: { code: 2 }, modality: 'traces',
      },
      '/evaluations': { batches: [batch], next_cursor: null },
      [`/evaluations/${batch.batch_id}`]: batch,
    };
    if (path.endsWith('/events')) return route.fulfill({ json: { items: [], next_after: null } });
    if (path.endsWith('/graph')) return route.fulfill({ json: { nodes: [], edges: [] } });
    if (path.endsWith('/report')) return route.fulfill({ json: { status: 'provisional', quality: [], evidence_count: 1,
      methods: { deterministic_rrf_v1: { status: 'provisional', ranking: [candidate], diagnostics: {}, truncated_ties: {} } } } });
    if (path in responses) return route.fulfill({ json: responses[path] });
    return route.fulfill({ status: 404, json: { code: 'not_found' } });
  });
  await page.goto(new URL(`incidents/${run.incident_id}`, base).href);
  await page.getByRole('button', { name: '运行智能分析' }).click();
  const result = page.getByRole('region', { name: '智能分析' });
  await expect(result.getByRole('heading', { name: '确定性基线' })).toBeVisible();
  await expect(result.getByRole('strong').filter({ hasText: 'mall / payment' })).toBeVisible();
  const open = result.getByRole('button', { name: '支持事实 1' });
  await open.focus();
  await page.keyboard.press('Enter');
  await expect(result.getByRole('heading', { name: '派生事实' })).toBeFocused();
  await result.getByRole('button', { name: '原始证据 1' }).click();
  await expect(page.getByRole('dialog').getByText(evidenceId)).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await result.getByRole('button', { name: '关闭事实' }).click();
  await expect(open).toBeFocused();
  await result.getByText('提交人工反馈').click();
  await result.getByLabel('诊断判断').selectOption('correct');
  await result.getByRole('button', { name: '保存反馈' }).click();
  await expect(result.getByText('反馈已保存。')).toBeVisible();
  expect(feedback).toBe(true);
  const download = page.waitForEvent('download');
  await result.getByRole('link', { name: '分析归档 ZIP' }).click();
  expect((await download).suggestedFilename()).toBe('analysis.zip');
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(360);
  await page.getByRole('link', { name: '评测' }).click();
  await page.getByLabel('评测批次').selectOption(batch.batch_id);
  await expect(page.getByText('360')).toBeVisible();
  await expect(page.getByRole('cell', { name: /去图消融/ })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(360);
});
