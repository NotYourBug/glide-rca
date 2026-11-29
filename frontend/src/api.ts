import { useEffect, useRef, useState } from 'react';

export const endpoint = (path: string) => `/api/v1${path}`;
export const runPath = (id: string) => `/runs/${encodeURIComponent(id)}`;
export const incidentPath = (id: string) => `/incidents/${encodeURIComponent(id)}`;

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string, public requestId?: string, public details?: Record<string, unknown>) {
    super(message);
  }
}

const errorMessages: Record<string, string> = {
  invalid_request: '提交内容或查询条件有误，请检查表单后重试。',
  unknown_entry_entity: '所选入口服务不可用于该事故时间。',
  incident_not_found: '找不到该事故。', run_not_found: '找不到该运行。',
  snapshot_not_found: '找不到该盲快照。', evidence_not_found: '在本次运行的快照中找不到该证据。',
  active_run: '该事故已有运行在排队或执行。', run_not_retryable: '当前运行尚未结束。',
  refresh_not_supported: '该事故无法刷新诊断。', cutoff_not_advanced: '截止时间尚未推进。请稍后重试，或指定合法的历史截止。',
  idempotency_conflict: '请求标识已关联到另一份提交内容。',
  artifact_corrupt: '产物完整性校验失败，请检查本机数据。', not_ready: '本次运行尚无可读取的产物。',
  backend_unavailable: '本机 API 暂不可用，请稍后重试。', database_not_initialized: '本机工作台数据库尚未初始化。',
  origin_denied: '本机 API 拒绝了当前来源。', host_denied: '本机 API 拒绝了当前访问地址。',
  analysis_not_ready: '本次运行暂无已登记的智能分析。',
  fact_not_found: '在本次分析中找不到该派生事实。',
  evaluation_not_found: '找不到该评测批次。',
  model_disabled: '付费智能分析未启用。仍可运行确定性基线。',
  model_not_authorized: '智能分析尚未获得本机授权。',
  model_source_unverified: '该快照缺少可核验的出站来源收据。',
  model_source_not_authorized: '该快照的来源未获本机出站授权。',
  model_price_expired: '本机模型价格档案已过期。',
  model_profile_unavailable: '本机模型档案不可用。',
};

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const timeout = AbortSignal.timeout(12_000);
  const signal = init.signal ? AbortSignal.any([init.signal, timeout]) : timeout;
  let response: Response;
  let body: string;
  try {
    response = await fetch(endpoint(path), { ...init, signal, cache: 'no-store' });
    body = await response.text();
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new ApiError(0, timeout.aborted ? 'timeout' : 'offline', timeout.aborted ? '请求超时，可以重试。' : '连接中断，请检查本机 API。');
  }
  let data;
  try {
    data = JSON.parse(body);
  } catch {
    throw new ApiError(response.status, 'invalid_response', response.status >= 500 ? '本机 API 暂不可用，请稍后重试。' : '本机 API 返回了不可读取的响应。');
  }
  if (!response.ok) {
    const code = data?.code ?? 'http_error';
    throw new ApiError(response.status, code, errorMessages[code] ?? data?.message ?? '请求失败。', data?.request_id, data?.details);
  }
  return data as T;
}

export function useMutation() {
  const keys = useRef(new Map<string, string>());
  const inFlight = useRef(false);
  const [busy, setBusy] = useState(false);
  async function post<T>(path: string, payload?: object, idempotent = true): Promise<T | undefined> {
    if (inFlight.current) return;
    const body = payload === undefined ? undefined : JSON.stringify(payload);
    const identity = `${path}\n${body ?? ''}`;
    const headers: Record<string, string> = {};
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (idempotent) {
      const key = keys.current.get(identity) ?? crypto.randomUUID();
      keys.current.set(identity, key);
      headers['Idempotency-Key'] = key;
    }
    inFlight.current = true;
    setBusy(true);
    try {
      const result = await api<T>(path, { method: 'POST', body, headers });
      keys.current.delete(identity);
      return result;
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  return { busy, post };
}

export function useVisiblePoll(poll: (signal: AbortSignal) => Promise<number | null>, key: string) {
  const callback = useRef(poll);
  useEffect(() => { callback.current = poll; }, [poll]);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    setError(null);
    if (!key) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let request: AbortController | undefined;
    let delay = 1000;

    async function tick() {
      if (document.hidden) return;
      const controller = new AbortController();
      request = controller;
      let interval: number | null;
      try {
        interval = await callback.current(controller.signal);
        if (controller.signal.aborted) return;
        setError(null);
        delay = 1000;
      } catch (reason) {
        if (controller.signal.aborted) return;
        controller.abort();
        setError(reason);
        delay = Math.min(delay * 2, 30_000);
        interval = delay;
      }
      if (interval !== null) timer = setTimeout(tick, interval);
    }

    function syncVisibility() {
      clearTimeout(timer);
      request?.abort();
      if (!document.hidden) void tick();
    }

    void tick();
    document.addEventListener('visibilitychange', syncVisibility);
    return () => {
      document.removeEventListener('visibilitychange', syncVisibility);
      clearTimeout(timer);
      request?.abort();
    };
  }, [key]);
  return error;
}
