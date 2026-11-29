import { useEffect, useRef } from 'react';
import { ApiError } from './api';
import { CreateIncident } from './pages/CreateIncident';
import { IncidentDetail } from './pages/IncidentDetail';
import { Incidents } from './pages/Incidents';
import { Evaluations } from './pages/Evaluations';
import { Sources } from './pages/Sources';
import { formatNs } from './types';

export function ErrorMessage({ error, focus = false }: { error: unknown; focus?: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => { if (focus && error) ref.current?.focus(); }, [focus, error]);
  if (!error) return null;
  return <div className="notice error" ref={ref} role="alert" tabIndex={-1}>
    <strong>{error instanceof ApiError && error.status === 404 ? '未找到资源' : '请求未完成'}</strong>
    <div>{error instanceof Error ? error.message : '操作失败，请重试。'}</div>
    {error instanceof ApiError && error.details && typeof error.details.reason === 'string' &&
      <div>原因 <code>{error.details.reason}</code></div>}
    {error instanceof ApiError && typeof error.details?.retry_at_ns === 'string' && <div>可重试时间 {formatNs(error.details.retry_at_ns)}</div>}
    {error instanceof ApiError && error.requestId && <small>请求 ID <code>{error.requestId}</code></small>}
  </div>;
}

export function App() {
  const path = window.location.pathname.replace(/\/$/, '') || '/';
  const incidentId = /^\/incidents\/([^/]+)$/.exec(path)?.[1];
  let detail;
  try { detail = incidentId && decodeURIComponent(incidentId); } catch { detail = null; }
  return <>
    <a className="skip-link" href="#main">跳到主要内容</a>
    <header className="site-header">
      <div className="frame header-inner">
        <a href="/" className="brand"><span className="brand-mark" aria-hidden="true">↗</span>GLIDE RCA</a>
        <nav aria-label="主导航">
          <a href="/" aria-current={path !== '/sources' && path !== '/evaluations' ? 'page' : undefined}>事故</a>
          <a href="/sources" aria-current={path === '/sources' ? 'page' : undefined}>数据源</a>
          <a href="/evaluations" aria-current={path === '/evaluations' ? 'page' : undefined}>评测</a>
        </nav>
      </div>
    </header>
    <main id="main" className="frame main" tabIndex={-1}>
      {path === '/' ? <Incidents /> : path === '/new' ? <CreateIncident /> : path === '/sources' ? <Sources />
        : path === '/evaluations' ? <Evaluations /> : detail ? <IncidentDetail id={detail} /> : <>
        <h1>页面不存在</h1><a href="/">返回事故列表</a>
      </>}
    </main>
  </>;
}
