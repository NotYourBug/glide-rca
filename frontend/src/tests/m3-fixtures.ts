import type { Analysis, AnalysisFact, Candidate, EvaluationDetail, ModelUsage, Run } from '../types';

export const stamp = '1700000000123456789';
export const entity = { environment_id: 'demo', service_namespace: 'mall', service_name: 'payment' };
export const proxy = { ...entity, service_name: 'frontend-proxy' };
export const factId = 'a'.repeat(64);
export const evidenceId = 'b'.repeat(64);
export const candidate: Candidate = { entity: proxy, rank: 1, score: 0.02, evidence_ids: [] };
export const usage: ModelUsage = {
  attempts: 4, charged_microusd: 180, unknown_microusd: 20, input_tokens: 290, output_tokens: 80, overshoot: false,
};
export const run: Run = {
  id: 'a'.repeat(32), incident_id: 'b'.repeat(32), state: 'completed', stop_pending: false, trigger: 'analyze',
  parent_run_id: 'c'.repeat(32), reason: null, ready_at_ns: stamp, ready_at: '2023-11-14T22:13:20.123456789Z',
  elapsed_seconds: 10, report_status: 'provisional', quality: null, top_candidates: ['frontend-proxy'], snapshot_id: 'd'.repeat(32),
  diagnosis_mode: 'agent', phase: 'terminal', model_status: 'success', model_usage: usage, mock: true,
  window: {
    environment_id: 'demo', protocol: 'online', incident_time_ns: stamp, baseline_start_ns: stamp,
    baseline_end_ns: stamp, anomaly_start_ns: stamp, as_of_ns: stamp, ready_at_ns: stamp,
  },
};
export const analysis: Analysis = {
  schema_version: 'glide.agent-report.v1', status: 'provisional', model_status: 'success', variant: 'full', partial: false,
  mock: true, usage, seeds: ['S002'], entities: { S001: entity, S002: proxy },
  ranking: [{ entity, alias: 'S001', rank: 1, score: 0.7, status: 'provisional', mechanism: 'server_errors',
    admission: 'observed_server_error', fact_ids: [factId], counter_fact_ids: [], gaps: [] }],
  branches: [{ seed: 'S002', visited: ['S002', 'S001'], stop_reason: 'neighbors_exhausted' }],
  observed_edges: [{ alias: 'G001', caller: 'S002', callee: 'S001', fact_id: factId }],
  impacts: [{ source: 'S001', target: 'S002', observed_caller: 'S002', observed_callee: 'S001', fact_ids: [factId] }],
  suggestions: [{ entity, category: 'mitigate', action: 'inspect_server_errors',
    precheck: 'Check server coverage.', verification: 'Verify recovery.', impact: 'Operator review only.', fact_ids: [factId] }],
  stages: [{ role: 'synthesis', status: 'success', reason: null }], conflict_fact_ids: [], gaps: [], quality: [],
};
export const fact: AnalysisFact = {
  fact_id: factId, alias: 'E00001', entity, kind: 'observed_server_error', start_time_ns: stamp, end_time_ns: stamp,
  parent_ids: [evidenceId], values: { count: 1 },
};
export const batch: EvaluationDetail = {
  batch_id: 'e'.repeat(32), suite: 're2-ob', status: 'incomplete', counts: { blocked_unattempted: 1 },
  mock: true, response_models: [], charged_microusd: 0,
  preflight: { cases: 60, model_slots: 360 }, next_cursor: null,
  items: [{ slot_id: 'slot', event_id: null, case_id: 'blind-case', variant: 'no_graph', repetition_id: 2,
    protocol: 'known_onset', status: 'blocked_unattempted', reason: 'budget_blocked', elapsed_seconds: null,
    model_status: null, usage: { ...usage, attempts: 0, charged_microusd: 0 } }],
};
