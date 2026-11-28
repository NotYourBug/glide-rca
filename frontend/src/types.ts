export type Entity = {
  environment_id: string;
  service_namespace: string;
  service_name: string;
};

export function entityKey(entity: Entity): string {
  return JSON.stringify([entity.environment_id, entity.service_namespace, entity.service_name]);
}

export function entityName(entity: Entity): string {
  return `${entity.service_namespace} / ${entity.service_name}`;
}

export type Window = {
  protocol: 'online' | 'known_onset';
  environment_id: string;
  incident_time_ns: string;
  baseline_start_ns: string;
  baseline_end_ns: string;
  anomaly_start_ns: string;
  as_of_ns: string;
  ready_at_ns: string;
};

export type RunState = 'queued' | 'collecting' | 'ranking' | 'completed' | 'partial' | 'failed' | 'cancelled' | 'interrupted';
export type Run = {
  id: string;
  incident_id: string;
  state: RunState;
  trigger: string;
  parent_run_id: string | null;
  window: Window;
  ready_at_ns: string;
  ready_at: string;
  reason: string | null;
  stop_pending: boolean;
  report_status: string | null;
  quality: unknown;
  elapsed_seconds: number | null;
  top_candidates: string[];
  snapshot_id: string | null;
};

export type Incident = {
  id: string;
  environment_id: string;
  source: string;
  incident_time_ns: string;
  incident_time: string;
  symptom: string | null;
  entry_entity: Entity | null;
  alert_state: string;
  resolved_at_ns: string | null;
};
export type IncidentSummary = Incident & { latest_run: Run | null };
export type IncidentDetails = Incident & { runs: Run[] };
export type Environment = { id: string; services: Entity[] };
export type Capability = { key: string; status: string; reason: string | null; checked_at_ns: string | null; data: unknown };
export type Snapshot = { snapshot_id: string; protocol: Window['protocol']; window: Window; environment_id: string };
export type ReceivedRun = { incident_id: string; run_id: string; window: Window; ready_at_ns: string; ready_at: string };
export type RunEvent = { sequence: number; created_at_ns: string; stage: string | null; event_code: string; details: unknown };
export type EventPage = { items: RunEvent[]; next_after: number | null };
export type Items<T> = { items: T[] };
export type Page<T> = Items<T> & { next_cursor: string | null };

export type Candidate = { entity: Entity; rank: number; score: number; evidence_ids: string[] };
export type Method = { status: string; ranking: Candidate[]; diagnostics: unknown; truncated_ties: Record<string, number> };
export type Quality = { source: string; modality: string; status: string; entity?: Entity | null; reason?: string | null; segment?: string | null };
export type Report = { status: string; evidence_count: number; quality: Quality[]; methods: Record<string, Method> };
export type Graph = {
  nodes: { entity: Entity; trace_completeness: string; completeness_reasons: string[] }[];
  edges: { caller: Entity; callee: Entity; relation_count: number }[];
};

export type Modality = 'metrics' | 'logs' | 'traces';
export type Evidence = {
  evidence_id: string;
  entity: Entity | null;
  modality: Modality;
  start_time_ns: string;
  end_time_ns: string;
  source_locator: Record<string, unknown>;
  transform_version: string;
  parent_ids: string[];
};
export type EvidenceDetails = {
  evidence: Pick<Evidence, 'evidence_id' | 'start_time_ns'> & Partial<Omit<Evidence, 'evidence_id' | 'start_time_ns'>>;
  modality: Modality;
  normalized: Record<string, unknown> | string | null;
  source: unknown;
  truncated: boolean;
};

export const isActive = (run: Run) => ['queued', 'collecting', 'ranking'].includes(run.state);
export const sourceLabel = (source: string) => ({ manual: '手工', replay: '快照重跑', poller: '规则告警', rule: '规则告警', webhook: 'Webhook 告警' }[source] ?? source);

export function formatNs(ns: string | null | undefined): string {
  if (!ns || !/^\d{1,19}$/.test(ns)) return '—';
  const value = BigInt(ns);
  const utc = new Date(Number(value / 1_000_000_000n) * 1000).toISOString();
  const fraction = String(value % 1_000_000_000n).padStart(9, '0').replace(/0+$/, '');
  return `${utc.slice(0, 19).replace('T', ' ')}${fraction ? `.${fraction}` : ''} UTC`;
}

export function inputNs(value: string): string {
  // The form explicitly uses UTC. Convert the browser's millisecond date with BigInt arithmetic.
  const ms = Date.parse(`${value}Z`);
  if (!Number.isSafeInteger(ms) || ms < 0) throw new Error('请输入有效的 UTC 时间。');
  return String(BigInt(ms) * 1_000_000n);
}
