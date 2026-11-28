import { expect, test } from '@playwright/test';
import { execFileSync, spawn, type ChildProcess } from 'node:child_process';
import { mkdtempSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const project = fileURLToPath(new URL('../../', import.meta.url));
const temporaryRoot = realpathSync(tmpdir());
let temp: string;
let config: string;
let base: string;
let python: string;
const processes: ChildProcess[] = [];
let output = '';

async function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const address = server.address();
      server.close(error => error ? reject(error) : resolve(address && typeof address !== 'string' ? address.port : 0));
    });
  });
}

function launch(command: 'serve' | 'worker') {
  const process = spawn(python, ['-m', 'gala.cli', command, '--config', config], { cwd: project, windowsHide: true });
  processes.push(process);
  process.stdout?.on('data', chunk => { output += chunk.toString(); });
  process.stderr?.on('data', chunk => { output += chunk.toString(); });
  return process;
}

test.beforeAll(async () => {
  temp = mkdtempSync(join(temporaryRoot, 'glide-workbench-e2e-'));
  const port = await freePort();
  base = `http://127.0.0.1:${port}`;
  config = join(temp, 'config.json');
  writeFileSync(config, JSON.stringify({
    root: join(temp, 'runtime'), port, m1_config: join(project, 'configs', 'm1.example.json'),
    alert_rules: join(project, 'configs', 'm2.alert-rules.json'),
  }));
  python = execFileSync('uv', ['run', '--locked', 'python', '-c', 'import sys; print(sys.executable)'], { cwd: project, encoding: 'utf8' }).trim();
  execFileSync(python, ['-m', 'gala.cli', 'init', '--config', config], { cwd: project });
  const fixture = [
    'import sys',
    'from pathlib import Path',
    'from gala.snapshot import publish_snapshot',
    'from tests.m1.test_snapshot import sample_data',
    'data = sample_data()',
    'data["logs"][0]["body"] = "<img src=x onerror=alert(1)>"',
    'print(publish_snapshot(data, Path(sys.argv[1])))',
  ].join('\n');
  const path = execFileSync(python, ['-c', fixture, join(temp, 'fixtures')], { cwd: project, encoding: 'utf8' }).trim();
  execFileSync(python, ['-m', 'gala.cli', 'register-snapshot', '--config', config, '--snapshot', path], { cwd: project });
  launch('serve');
  await expect.poll(async () => (await fetch(`${base}/api/v1/health/live`).catch(() => null))?.status, { timeout: 20_000 }).toBe(200);
});

test.afterAll(async () => {
  for (const child of processes.reverse()) {
    if (child.exitCode != null || child.signalCode != null) continue;
    await new Promise<void>(resolve => {
      child.once('exit', () => resolve());
      child.kill();
    });
  }
  if (temp && dirname(temp) === temporaryRoot && basename(temp).startsWith('glide-workbench-e2e-')) {
    rmSync(temp, { recursive: true, force: true, maxRetries: 3 });
  }
  if (output) console.log(output);
});

test('真实 API 的取消、重试和刷新推进截止', async ({ page }) => {
  await page.goto(`${base}/new`);
  await expect(page.getByLabel('环境')).toHaveValue('glide-demo');
  const incidentTime = new Date(Date.now() - 120_000).toISOString().slice(0, 19);
  const firstCutoff = new Date(Date.now() - 70_000).toISOString().slice(0, 19);
  await page.getByLabel('事故时间（UTC，可选）').fill(incidentTime);
  await page.getByText('高级选项').click();
  await page.getByLabel('历史截止（UTC，可选）').fill(firstCutoff);
  await page.getByLabel('症状（可选）').fill('E2E 在线事故');
  await page.getByRole('button', { name: '提交诊断' }).click();
  await expect(page.getByRole('heading', { name: '已接单' })).toBeVisible();
  await page.getByRole('link', { name: '查看运行' }).click();
  const status = page.getByRole('status', { name: '运行状态' });
  await expect(status).toHaveText('排队中');
  const first = new URL(page.url()).searchParams.get('run');
  await page.getByRole('button', { name: '取消运行' }).click();
  await expect(status).toHaveText('已取消');
  await page.getByRole('button', { name: '重试运行' }).click();
  await expect.poll(() => new URL(page.url()).searchParams.get('run')).not.toBe(first);
  await expect(page.getByRole('button', { name: '取消运行' })).toBeVisible();
  const second = new URL(page.url()).searchParams.get('run');
  await page.getByRole('button', { name: '取消运行' }).click();
  await page.getByRole('button', { name: '刷新诊断' }).click();
  await expect.poll(() => new URL(page.url()).searchParams.get('run')).not.toBe(second);
  const third = new URL(page.url()).searchParams.get('run');
  const initial = await (await page.request.get(`${base}/api/v1/runs/${first}`)).json();
  const retried = await (await page.request.get(`${base}/api/v1/runs/${second}`)).json();
  const refreshed = await (await page.request.get(`${base}/api/v1/runs/${third}`)).json();
  expect(retried.window).toEqual(initial.window);
  expect(BigInt(refreshed.window.as_of_ns) > BigInt(initial.window.as_of_ns)).toBe(true);
  await page.getByRole('button', { name: '取消运行' }).click();
  await expect(status).toHaveText('已取消');
  await page.reload();
  await expect(status).toHaveText('已取消');
});

test('真实 worker 生成快照报告，浏览器断连、窄屏、证据和下载可用', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 800 });
  await page.goto(`${base}/new`);
  await page.getByLabel('快照重跑').check();
  await expect(page.getByRole('option', { name: /1234567890abcdef/ })).toBeAttached();
  await page.getByLabel('已注册快照').selectOption('1234567890abcdef1234567890abcdef');
  await page.getByRole('button', { name: '提交诊断' }).click();
  await page.getByRole('link', { name: '查看运行' }).click();
  await expect(page.getByRole('status', { name: '运行状态' })).toHaveText('排队中');
  await page.route('**/api/v1/runs/**', route => route.abort('internetdisconnected'));
  await expect(page.getByText('状态连接中断，正在自动重试。')).toBeVisible({ timeout: 8_000 });
  await page.unroute('**/api/v1/runs/**');
  launch('worker');
  await expect(page.getByRole('heading', { name: '融合候选' })).toBeVisible({ timeout: 45_000 });
  await expect(page.getByText('证据不足', { exact: true })).toBeVisible();
  await expect(page.getByText('状态连接中断，正在自动重试。')).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole('heading', { name: '观测调用图' })).toBeVisible();
  await page.getByText('实体与调用列表').focus();
  await page.keyboard.press('Enter');
  const node = page.getByRole('button', { name: 'default / worker' });
  await node.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('dialog', { name: '证据' })).toBeVisible();
  await page.getByRole('button', { name: /日志 · worker/ }).click();
  await expect(page.getByRole('dialog').locator('details[open] pre')).toContainText('<img src=x onerror=alert(1)>');
  await expect(page.locator('dialog img')).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(node).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(360);
  const download = page.waitForEvent('download');
  await page.getByRole('link', { name: '下载 Markdown' }).click();
  expect((await download).suggestedFilename()).toBe('report.md');
  await page.setViewportSize({ width: 1280, height: 850 });
  await expect(page.getByRole('heading', { name: '观测调用图' })).toBeVisible();
  await page.getByRole('button', { name: '适应画布' }).click();
  const canvas = page.locator('.graph');
  await canvas.scrollIntoViewIfNeeded();
  await canvas.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const bounds = await canvas.boundingBox();
  expect(bounds).not.toBeNull();
  // This fixture has one node. Fit centers the node and its label below it.
  await page.mouse.click(bounds!.x + bounds!.width / 2, bounds!.y + bounds!.height / 2 - 25);
  await expect(page.getByRole('dialog', { name: '证据' })).toBeVisible();
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(360);
  await page.getByRole('link', { name: '数据源', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Prometheus 指标' })).toBeVisible();
});
