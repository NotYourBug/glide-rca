"""Run the four bounded model roles over verified M1 data."""

import json
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor

from pydantic import ValidationError

from gala.identity import entity_key
from gala.snapshot import _digest, canonical_bytes

from .evidence import FUSION_METHOD, LOCAL_ANOMALIES, MECHANISMS, METRIC_METHOD, TRACE_METHOD, build_evidence
from .schemas import (
    FACT_VERSION, OUTBOUND_VERSION, PROMPT_VERSION, SCHEMA_VERSION, SELECTOR_VERSION,
    Consolidation, Investigation, Remediation, Synthesis,
)

POSITIVE = LOCAL_ANOMALIES | {"observed_server_error"}
CRITICAL_GAPS = {"scope_uncertain", "identity_conflict", "timing_uncertain", "counterevidence_unresolved"}
BUDGET_ERRORS = {"model_budget_overshoot", "model_concurrency_limit", "model_run_attempt_limit",
                 "model_run_token_limit", "model_day_budget_limit", "model_batch_budget_limit",
                 "model_total_budget_limit"}
STOP_ERRORS = {"provider_bad_request", "provider_unauthorized", "provider_insufficient_balance", "provider_tls",
               "credentials_unavailable", "model_key_missing", "model_provider_blocked", "model_disabled",
               "model_price_expired", "model_profile_unavailable", "model_not_authorized",
               "model_source_unverified", "model_source_not_authorized", "model_source_conflict",
               "model_profile_mismatch", "model_release_changed", "model_batch_unavailable",
               "cancelled", "interrupted"}
ERRORS = STOP_ERRORS | {"budget_blocked", "provider_unavailable", "deadline_exceeded", "invalid_response",
                        "provider_rate_limited", "model_invalid_response", "model_invalid_json",
                        "model_invalid_schema", "model_usage_invalid", "model_truncated", "model_input_limit",
                        "model_retry_limit", "provider_timeout", "provider_transport"}
PAYLOAD_BYTES = 4650
SUGGESTIONS = {
    "inspect_resources": ("Confirm resource units and the affected window.",
                          "Compare resource and service indicators in a matched window.", "Operator review only."),
    "inspect_server_errors": ("Check the service and server-span coverage.",
                              "Confirm whether server errors recur in a comparable window.", "Operator review only."),
    "inspect_dependencies": ("Verify the observed caller and callee relationship.",
                             "Compare both services in a matched window.", "Operator review only."),
    "review_capacity": ("Check normal load and current resource allocation.",
                        "Validate headroom and service indicators in an isolated test.", "Requires a change review."),
    "reproduce_in_test": ("Confirm the test environment is isolated.",
                          "Check that the failure and recovery can both be reproduced.", "Test environment only."),
    "improve_monitoring": ("Identify missing metrics, spans, or log coverage.",
                           "Check that a matched test window preserves the relevant signals.", "Requires a change review."),
    "add_regression_test": ("Confirm a reproducible signal and a healthy control.",
                            "Verify that the test distinguishes failure and recovery.", "Test environment only."),
    "collect_evidence": ("Check data freshness, coverage, units, and entity mapping.",
                         "Compare an adequately sampled normal window with the affected window.", "Operator review only."),
}


def _call(invoke, role, payload, schema, validate):
    for repair in (False, True):
        try:
            value = invoke(role, dict(payload, repair_code="invalid_output") if repair else payload, schema, repair)
            return validate(schema.model_validate(value)), None
        except (ValidationError, ValueError, TypeError):
            if repair:
                return None, "invalid_response"
        except RuntimeError as error:
            reason = getattr(error, "code", str(error))
            if isinstance(reason, str) and reason in BUDGET_ERRORS:
                reason = "budget_blocked"
            if reason == "model_deadline":
                reason = "deadline_exceeded"
            if reason in {"model_execution_revoked", "execution_revoked"}:
                reason = "interrupted"
            return None, reason if isinstance(reason, str) and reason in ERRORS else "provider_unavailable"


def _ids(refs, allowed):
    if len(refs) != len(set(refs)) or not set(refs) <= allowed:
        raise ValueError("Role returned duplicate or invisible references")


def _local_refs(evidence, alias, refs, allowed, kinds):
    _ids(refs, allowed)
    if any(evidence.by_alias[ref]["entity"] != evidence.entities[alias]
           or evidence.by_alias[ref]["kind"] not in kinds for ref in refs):
        raise ValueError("Reference does not describe the claimed entity or observation")


def _check_mechanism(evidence, refs, mechanism):
    if mechanism not in MECHANISMS:
        return
    semantic = MECHANISMS[mechanism]
    for ref in refs:
        fact = evidence.by_alias[ref]
        if fact["values"].get("semantic") == semantic:
            return
        if mechanism == "server_errors" and (fact["kind"] == "observed_server_error"
                or "error_ratio" in fact["values"].get("basis", ())):
            return
        if mechanism == "server_latency" and "p95_latency" in fact["values"].get("basis", ()):
            return
    raise ValueError("Mechanism lacks matching local observations")


def _checked_findings(evidence, alias, support, counter, mechanism, claim, visible):
    _local_refs(evidence, alias, support, visible, POSITIVE)
    _local_refs(evidence, alias, counter, visible, {"resource_measurement"})
    _check_mechanism(evidence, support, mechanism)
    if claim is None:
        if counter:
            raise ValueError("Counterevidence requires a matching threshold claim")
        return support, [], False
    if claim.fact_id not in support:
        raise ValueError("Threshold claim requires a cited observation")
    fact = evidence.by_alias[claim.fact_id]
    if fact["kind"] != "metric_anomaly" or fact["values"]["lineage"] != "resource":
        raise ValueError("Threshold claim requires a confirmed resource measurement")
    matches = [row["alias"] for row in evidence.entity_facts(alias)
               if row["kind"] == "resource_measurement" and row["values"]["series"] == fact["values"]["series"]
               and row["values"]["maximum"] <= claim.value]
    if not set(counter) <= set(matches):
        raise ValueError("Counterevidence disagrees with the claimed measurement")
    if matches:
        return [ref for ref in support if ref != claim.fact_id], matches, True
    if fact["values"]["highest_bucket"] <= claim.value:
        raise ValueError("Claimed threshold has no verified exceedance")
    return support, [], False


def _strength(evidence, refs, gaps):
    facts = [evidence.by_alias[ref] for ref in refs]
    independent = (any(fact["kind"] == "metric_anomaly" and fact["values"]["lineage"] == "resource" for fact in facts)
                   and any(fact["kind"] == "server_anomaly" for fact in facts))
    return "supported" if independent and not CRITICAL_GAPS.intersection(gaps) else "provisional"


def _payload(evidence, role, body, facts, *, mandatory=()):
    payload = {"schema_version": OUTBOUND_VERSION, "role": role,
               "window_ms": {key.removesuffix("_ns"): evidence._relative(evidence.window[key])
                             for key in ("baseline_start_ns", "baseline_end_ns", "anomaly_start_ns", "as_of_ns")},
               **body, "facts": []}
    visible = set()
    for fact in [*mandatory, *facts]:
        alias = fact["alias"]
        if alias in visible:
            continue
        payload["facts"].append(evidence.outbound(fact))
        if len(json.dumps(canonical_bytes(payload).decode(), ensure_ascii=False).encode()) > PAYLOAD_BYTES:
            payload["facts"].pop()
            payload["context_truncated"] = True
        else:
            visible.add(alias)
    for row in payload.get("candidates", []):
        row["fact_ids"] = [ref for ref in row["fact_ids"] if ref in visible]
        if "counter_fact_ids" in row:
            row["counter_fact_ids"] = [ref for ref in row["counter_fact_ids"] if ref in visible]
    return payload, visible


def _seed_rows(evidence, baseline):
    methods = baseline["methods"]
    rows = {}
    for field, method in (("metric_rank", METRIC_METHOD), ("trace_rank", TRACE_METHOD)):
        for row in methods[method]["ranking"][:6]:
            alias = evidence.alias(row["entity"])
            candidate = rows.setdefault(alias, {"entity": alias, "fact_ids": [
                fact["alias"] for fact in evidence.entity_facts(alias) if fact["kind"] in LOCAL_ANOMALIES][:8]})
            candidate[field] = row["rank"]
    ordered = sorted(rows.values(), key=lambda row: (
        -sum(1 / (60 + row[field]) for field in ("metric_rank", "trace_rank") if field in row), row["entity"]))
    return ordered


def _stage(stages, role, status, reason=None, **fields):
    stages.append({"role": role, "status": status, "reason": reason, **fields})


def _consolidate(evidence, invoke, rows, stages):
    facts = [evidence.by_alias[ref] for row in rows for ref in row["fact_ids"]]
    firsts = [evidence.by_alias[row["fact_ids"][0]] for row in rows if row["fact_ids"]]
    by_entity = {row["entity"]: row for row in rows}
    payload, visible = _payload(evidence, "consolidation", {"candidates": [dict(row) for row in rows]},
                                facts, mandatory=firsts)

    def validate(value):
        ordered = [row.entity for row in value.candidates]
        _ids(ordered, set(by_entity))
        for row in value.candidates:
            _local_refs(evidence, row.entity, row.fact_ids, visible, LOCAL_ANOMALIES)
            _check_mechanism(evidence, row.fact_ids, row.mechanism)
        return ordered

    model_order, failure = _call(invoke, "consolidation", payload, Consolidation, validate)
    _stage(stages, "consolidation", "failed" if failure else "success", failure,
           context_truncated=payload.get("context_truncated", False))
    return list(dict.fromkeys([*(model_order or []), *by_entity]))[:6]


def _investigation(evidence, invoke, alias, initial):
    local = evidence.entity_facts(alias)
    priority = {"resource_measurement": 0, "metric_anomaly": 1, "server_anomaly": 1, "observed_server_error": 2,
                "log_group": 3, "metric_samples": 4, "server_span_sample": 5}
    facts = sorted(local, key=lambda row: (priority[row["kind"]], row["start_time_ns"], row["alias"]))
    edges = sorted(evidence.incident_edges(alias), key=lambda edge: (
        not evidence.by_alias[edge["alias"]]["values"]["anomaly_intervals"], edge["alias"]))
    gaps = sorted(evidence.gaps[alias] | ({"edges_truncated"} if len(edges) > 8 else set()))
    observed = [evidence.by_alias[edge["alias"]] for edge in edges[:8]]
    payload, visible = _payload(evidence, "investigator", {"entity": alias, "initial_candidate": alias in initial,
                                                           "gaps": gaps}, facts, mandatory=[
        *[fact for fact in facts if fact["kind"] in POSITIVE | {"resource_measurement"}], *observed])

    def validate(value):
        if value.entity != alias:
            raise ValueError("Investigator returned a different entity")
        support, counter, contradicted = _checked_findings(
            evidence, alias, value.support_ids, value.counter_fact_ids, value.mechanism, value.threshold, visible)
        return {"entity": alias, "mechanism": "unknown" if contradicted else value.mechanism,
                "score": value.score, "fact_ids": support, "counter_fact_ids": counter,
                "gaps": sorted(set(gaps) | set(value.gaps)), "contradicted": contradicted,
                "removed_fact_id": value.threshold.fact_id if contradicted else None}

    result, error = _call(invoke, "investigator", payload, Investigation, validate)
    return result, error, payload.get("context_truncated", False)


def _investigate(evidence, invoke, seeds, initial, seed, stages):
    results = {}
    branches = {alias: {"seed": alias, "visited": [], "stop_reason": None} for alias in seeds}
    pending = deque()

    def early_stop(alias):
        result, _, _ = results[alias]
        return (result and result["score"] >= 0.6
                and _strength(evidence, result["fact_ids"], result["gaps"]) == "supported")

    with ThreadPoolExecutor(max_workers=3) as pool:
        def dispatch(aliases):
            futures = [(alias, pool.submit(_investigation, evidence, invoke, alias, initial)) for alias in aliases]
            for alias, future in futures:
                results[alias] = future.result()

        for index in range(0, len(seeds), 3):
            dispatch(seeds[index:index + 3])

        for alias in seeds:
            branch = branches[alias]
            result, error, _ = results[alias]
            if result:
                branch["visited"].append(alias)
            if error in STOP_ERRORS | {"budget_blocked", "deadline_exceeded"}:
                branch["stop_reason"] = error
            elif early_stop(alias):
                branch["stop_reason"] = "supported_early_stop"
            else:
                neighbors = sorted(evidence.neighbors(alias), key=lambda key: _digest(
                    [seed, alias, entity_key(evidence.entities[key])]))
                if neighbors:
                    pending.append((alias, deque(neighbors)))
                else:
                    branch["stop_reason"] = "no_observed_edge"

        while pending:
            selected = []
            dispatch_next = []
            for _ in range(min(2, len(pending))):
                branch, neighbors = pending.popleft()
                alias = neighbors.popleft()
                if alias not in results and alias not in dispatch_next:
                    if len(results) + len(dispatch_next) >= 14:
                        branches[branch]["stop_reason"] = "entity_limit"
                        continue
                    dispatch_next.append(alias)
                selected.append((branch, neighbors, alias))
            dispatch(dispatch_next)
            for branch, neighbors, alias in selected:
                result, error, _ = results[alias]
                if result:
                    branches[branch]["visited"].append(alias)
                if error in STOP_ERRORS | {"budget_blocked", "deadline_exceeded"}:
                    branches[branch]["stop_reason"] = error
                elif early_stop(alias):
                    branches[branch]["stop_reason"] = "supported_early_stop"
                elif neighbors:
                    pending.append((branch, neighbors))
                else:
                    branches[branch]["stop_reason"] = "neighbors_exhausted"

    failures = [{"entity": alias, "reason": error} for alias, (_, error, _) in results.items() if error]
    _stage(stages, "investigator", "failed" if len(failures) == len(results) else "partial" if failures else "success",
           failures[0]["reason"] if failures else None, failures=failures, attempted=list(results),
           context_truncated=any(truncated for _, _, truncated in results.values()))
    return {alias: result for alias, (result, _, _) in results.items() if result}, list(branches.values())


def _candidates(evidence, ordered, investigations):
    candidates = {}
    for alias in dict.fromkeys([*ordered, *investigations]):
        result = investigations.get(alias, {})
        local = [fact["alias"] for fact in evidence.entity_facts(alias) if fact["kind"] in LOCAL_ANOMALIES
                 and fact["alias"] != result.get("removed_fact_id")]
        support = result.get("fact_ids", [])
        eligibility = "local_anomaly"
        if not local:
            if alias in ordered:
                continue
            local = [ref for ref in support if evidence.by_alias[ref]["kind"] == "observed_server_error"]
            if not local:
                continue
            eligibility = "observed_server_error"
        refs = list(dict.fromkeys([*local, *support]))[:10]
        candidates[alias] = {"entity": alias, "fact_ids": refs,
                             "counter_fact_ids": result.get("counter_fact_ids", []),
                             "gaps": sorted(evidence.gaps[alias] | set(result.get("gaps", []))),
                             "admission": eligibility}
        if result:
            candidates[alias].update(investigation_score=result["score"], investigation_mechanism=result["mechanism"])
    return candidates


def _synthesis(evidence, invoke, candidates, edges, stages):
    rows = list(candidates.values())
    primary = [evidence.by_alias[row["fact_ids"][0]] for row in rows]
    extras = [evidence.by_alias[ref] for row in rows for ref in row["fact_ids"][1:] + row["counter_fact_ids"]]
    payload, visible = _payload(evidence, "synthesis", {"candidates": [dict(row) for row in rows]},
                                [*extras, *(evidence.by_alias[key] for key in edges)], mandatory=primary)
    included = {row["entity"]: row for row in payload["candidates"] if row["fact_ids"]}
    payload["candidates"] = list(included.values())

    def validate(value):
        _ids([row.entity for row in value.candidates], set(included))
        valid_counter = {ref for row in included.values() for ref in row["counter_fact_ids"]}
        _ids(value.conflicts, valid_counter)
        ordered = []
        for row in value.candidates:
            item = included[row.entity]
            visible_for_candidate = set(item["fact_ids"] + item["counter_fact_ids"])
            # A verified complete measurement can answer a numeric claim even if it was never cited.
            support, counter, contradicted = _checked_findings(
                evidence, row.entity, row.fact_ids, row.counter_fact_ids, row.mechanism, row.threshold, visible_for_candidate)
            minimum = LOCAL_ANOMALIES if item["admission"] == "local_anomaly" else {"observed_server_error"}
            if not any(evidence.by_alias[ref]["kind"] in minimum for ref in support):
                if not contradicted:
                    raise ValueError("Final candidate lacks a valid local anomaly")
                continue
            gaps = sorted(set(item["gaps"]) | set(row.gaps) | set(value.gaps))
            ordered.append({**item, "fact_ids": support,
                            "counter_fact_ids": sorted(set(item["counter_fact_ids"] + counter)),
                            "gaps": gaps, "score": row.score, "status": _strength(evidence, support, gaps),
                            "mechanism": "unknown" if contradicted else row.mechanism})
        impacts, dropped = _impacts(evidence, value.impacts, ordered, visible)
        return (ordered, impacts, value.conflicts, sorted(set(value.gaps) | ({"impact_timing_unresolved"} if dropped else set())))

    result, failure = _call(invoke, "synthesis", payload, Synthesis, validate)
    _stage(stages, "synthesis", "failed" if failure else "success", failure,
           context_truncated=payload.get("context_truncated", False))
    return result


def _impacts(evidence, impacts, rows, visible):
    found = {row["entity"]: row for row in rows}
    output = []
    dropped = False
    seen = set()
    for impact in impacts:
        _ids([impact.edge], visible & evidence.edges.keys())
        edge = evidence.edges[impact.edge]
        direction = (impact.source, impact.target)
        if set(direction) != {edge["caller"], edge["callee"]} or (*direction, impact.edge) in seen:
            raise ValueError("Impact does not match an observed edge")
        seen.add((*direction, impact.edge))
        if not set(direction) <= found.keys():
            dropped = True
            continue
        onset = [min(evidence.by_alias[ref]["start_time_ns"] for ref in found[alias]["fact_ids"])
                 for alias in direction]
        intervals = evidence.by_alias[impact.edge]["values"]["anomaly_intervals"]
        if onset[0] > onset[1] or not any(left <= onset[1] and onset[0] <= right for left, right in intervals):
            dropped = True
            continue
        output.append({"source": impact.source, "target": impact.target,
                       "observed_caller": edge["caller"], "observed_callee": edge["callee"],
                       "fact_ids": [edge["fact_id"]], "status": "hypothesis"})
    return output, dropped


def _fallback(evidence, baseline):
    rows = []
    for item in baseline["methods"][FUSION_METHOD]["ranking"]:
        alias = evidence.alias(item["entity"])
        support = [fact["alias"] for fact in evidence.entity_facts(alias) if fact["kind"] in LOCAL_ANOMALIES]
        if support:
            rows.append({"entity": alias, "fact_ids": support, "counter_fact_ids": [], "score": item["score"],
                         "admission": "baseline", "status": "provisional", "mechanism": "unknown",
                         "gaps": sorted(evidence.gaps[alias])})
    return rows


def _recommend(evidence, invoke, rows, stages):
    if not rows:
        _stage(stages, "remediation", "skipped", "insufficient_evidence")
        return [_recommendation(None, "mitigate", "collect_evidence", [])]
    candidates = [{"entity": row["entity"], "status": row["status"], "mechanism": row["mechanism"],
                   "fact_ids": list(row["fact_ids"])} for row in rows[:6]]
    facts = [evidence.by_alias[ref] for row in candidates for ref in row["fact_ids"]]
    payload, _ = _payload(evidence, "remediation", {"candidates": candidates}, facts)
    allowed = {row["entity"]: set(row["fact_ids"]) for row in candidates}

    def validate(value):
        if any(count > 3 for count in Counter(row.category for row in value.suggestions).values()):
            raise ValueError("Remediation category limit exceeded")
        unique = {(row.entity, row.category, row.action) for row in value.suggestions}
        if len(unique) != len(value.suggestions):
            raise ValueError("Duplicate remediation actions")
        output = []
        for row in value.suggestions:
            _ids(row.fact_ids, allowed.get(row.entity, set()))
            output.append(_recommendation(evidence.entities[row.entity], row.category, row.action,
                                          [evidence.by_alias[ref]["fact_id"] for ref in row.fact_ids]))
        return output

    suggestions, failure = _call(invoke, "remediation", payload, Remediation, validate)
    _stage(stages, "remediation", "failed" if failure else "success", failure,
           context_truncated=payload.get("context_truncated", False))
    return suggestions or [_recommendation(None, "mitigate", "collect_evidence", [])]


def _recommendation(entity, category, action, refs):
    precheck, verification, impact = SUGGESTIONS[action]
    return {"entity": entity, "category": category, "action": action, "precheck": precheck,
            "verification": verification, "impact": impact, "fact_ids": refs}


def analyze(snapshot, baseline, graph, invoke, *, variant="full", seed=11):
    if variant not in {"full", "no_graph"} or type(seed) is not int:
        raise ValueError("Unsupported analysis variant or seed")
    evidence = build_evidence(snapshot, baseline, graph)
    rows = _seed_rows(evidence, baseline)
    stages, branches, impacts, conflicts, gaps = [], [], [], [], []
    ranking = []
    if not rows:
        for role in ("consolidation", "investigator", "synthesis", "remediation"):
            _stage(stages, role, "skipped", "no_candidates")
        model_status = "no_candidates"
        suggestions = [_recommendation(None, "mitigate", "collect_evidence", [])]
    else:
        seeds = _consolidate(evidence, invoke, rows, stages)
        initial = {row["entity"] for row in rows}
        investigations = {}
        if variant == "full" and stages[-1]["reason"] not in STOP_ERRORS | {"budget_blocked", "deadline_exceeded"}:
            investigations, branches = _investigate(evidence, invoke, seeds, initial, seed, stages)
        else:
            _stage(stages, "investigator", "skipped", "ablation" if variant == "no_graph" else stages[-1]["reason"])
        candidates = _candidates(evidence, [*seeds, *(row["entity"] for row in rows)], investigations)
        edge_scope = {edge["alias"]: edge for alias in investigations for edge in evidence.incident_edges(alias)
                      if edge["caller"] in candidates and edge["callee"] in candidates}
        stop = next((attempt["reason"] for stage in stages for attempt in [stage, *stage.get("failures", [])]
                     if attempt["reason"] in STOP_ERRORS), None)
        if stop:
            _stage(stages, "synthesis", "skipped", stop)
            synthesis = None
        else:
            synthesis = _synthesis(evidence, invoke, candidates, edge_scope, stages)
        if synthesis is None:
            ranking = _fallback(evidence, baseline)
            model_status = "budget_blocked" if any(stage["reason"] == "budget_blocked" for stage in stages
                                                   ) else "baseline_fallback"
            _stage(stages, "remediation", "skipped", "baseline_fallback")
            suggestions = [_recommendation(None, "mitigate", "collect_evidence", [])]
        else:
            ranking, impacts, conflicts, gaps = synthesis
            model_status = "success"
            suggestions = _recommend(evidence, invoke, ranking, stages)

    refs = {alias: fact["fact_id"] for alias, fact in evidence.by_alias.items()}
    for i, row in enumerate(ranking, 1):
        alias = row["entity"]
        ranking[i - 1] = {**row, "entity": evidence.entities[alias], "alias": alias, "rank": i,
                          "fact_ids": [refs[ref] for ref in row["fact_ids"]],
                          "counter_fact_ids": [refs[ref] for ref in row["counter_fact_ids"]]}
    observed_edges = {edge["alias"]: edge for branch in branches for alias in branch["visited"]
                      for edge in sorted(evidence.incident_edges(alias), key=lambda row: row["alias"])[:8]}
    # Impact evidence must remain visible even when the display cap hid that edge.
    used_edges = {fact_id for impact in impacts for fact_id in impact["fact_ids"]}
    observed_edges.update({key: edge for key, edge in evidence.edges.items() if edge["fact_id"] in used_edges})
    status = ranking[0]["status"] if ranking else "insufficient_evidence"
    partial = any(stage["status"] in {"partial", "failed"} for stage in stages)
    if rows and not ranking and model_status == "success":
        gaps = sorted(set(gaps) | {"no_qualified_final_candidate"})
    quality = Counter((row["modality"], row["status"]) for row in snapshot.get("quality", [])
                      if row.get("modality") in {"metrics", "spans", "logs"}
                      and row.get("status") in {"partial", "error", "skipped", "available", "complete", "ok"})
    return {
        "schema_version": SCHEMA_VERSION, "snapshot_id": snapshot["snapshot_id"], "window": snapshot["window"],
        "variant": variant, "seed": seed, "status": status, "model_status": model_status, "partial": partial,
        "seeds": seeds if rows else [], "entities": evidence.entities, "ranking": ranking, "branches": branches,
        "investigations": [{**item, "fact_ids": [refs[ref] for ref in item["fact_ids"]],
                            "removed_fact_id": refs.get(item["removed_fact_id"]),
                            "counter_fact_ids": [refs[ref] for ref in item["counter_fact_ids"]]}
                           for item in investigations.values()] if rows else [],
        "suggestions": suggestions, "observed_edges": list(observed_edges.values()),
        "impacts": impacts, "conflict_fact_ids": [refs[ref] for ref in conflicts], "gaps": gaps, "stages": stages,
        "quality": [{"modality": modality, "status": state, "count": count}
                    for (modality, state), count in sorted(quality.items())],
        "facts": list(evidence.by_alias.values()), "versions": {
            "facts": FACT_VERSION, "prompt": PROMPT_VERSION, "selector": SELECTOR_VERSION, "outbound": OUTBOUND_VERSION,
        },
    }
