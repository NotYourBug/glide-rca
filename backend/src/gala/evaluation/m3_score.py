"""Read sealed blind inputs and private labels in a separate scoring process."""

from collections import Counter, defaultdict
import math

from ..identity import entity_key
from ..snapshot import _digest, _safe_path
from ..time_policy import SECOND, parse_ns
from .alert_replay import event_order
from .m3_batch import SEALED_SCHEMA, SLOT_STATUSES, matrix, validate_manifest
from .m3_prepare import LABELS_SCHEMA, load_protocol, publish_json, read_json
from .prepare import _disjoint
from .score import METHODS

FUSION = "deterministic_rrf_v1"
FAULT_MECHANISMS = {"cpu": "cpu_saturation", "mem": "memory_pressure", "ad_cpu": "cpu_saturation",
                    "payment_internal": "server_errors", "checkout_unreachable": "dependency_impact"}


def associate_firings(events, injection_ns, horizon_seconds=300):
    start = parse_ns(injection_ns) if injection_ns is not None else None
    chosen, annotated = None, []
    for event in sorted(events, key=event_order):
        tick = parse_ns(event["firing_tick_ns"])
        if start is None:
            disposition = "unlabeled"
        elif tick < start:
            disposition = "false_positive"
        elif tick - start > horizon_seconds * SECOND:
            disposition = "outside_association_window"
        elif chosen is not None:
            disposition = "duplicate_firing"
        else:
            chosen, disposition = event, "associated"
        annotated.append(event | {"disposition": disposition})
    return chosen, annotated


def _truth(label):
    return entity_key(label | {"service_name": label["root_service"]}) if label.get("root_service") else None


def _rank(ranking, truth):
    return next((i for i, row in enumerate(ranking, 1) if entity_key(row["entity"]) == truth), None)


def _assess(result, label, slot, *, ranking_source=None, available=True):
    ranking = result.get("ranking", [])
    truth = _truth(label)
    initial = [{"entity": entity} for entity in result["initial_ranking"]] if "initial_ranking" in result else ranking
    status = slot.get("status", "source_unavailable")
    position = _rank(ranking, truth)
    expected_mechanism = FAULT_MECHANISMS.get(label.get("fault_type"))
    compare_fault = expected_mechanism is not None and ranking_source == "agent"
    refs = result.get("references", 0)
    return {"position": position, "initial_position": _rank(initial, truth), "ranked": bool(ranking),
            "status": status, "diagnosis_status": result.get("status"), "ranking_source": ranking_source,
            "abstained": available and not ranking,
            "fault_type_match": (position is not None and ranking[position - 1].get("mechanism") == expected_mechanism)
                                if compare_fault else None,
            "references": refs, "resolved_references": result.get("resolved_references",
                                                                   result.get("verified_references", 0)),
            "verified_references": result.get("verified_references", 0),
            "stages": result.get("stages", []), "usage": slot.get("usage", {}),
            "source_partial": slot.get("source_partial"),
            "elapsed_seconds": slot.get("elapsed_seconds"), "reason": slot.get("reason")}


def _case_results(key, slots, protocol, label):
    baseline = slots.get((*key, "baseline", 0), {})
    result = {}
    for method in METHODS:
        outcome = baseline.get("baseline", {}).get(method, {})
        result[method] = _assess(outcome, label, baseline, ranking_source="baseline" if outcome else None,
                                 available=bool(outcome))
    for method in protocol["paired_model_variants"]:
        for repeat in protocol["model_repetitions"]:
            repetition = repeat["repetition_id"]
            slot = slots.get((*key, method, repetition), {})
            status = slot.get("status")
            model = slot.get("analysis", {})
            outcome, source = {}, None
            if status == "executed_agent" and model.get("model_status") == "success":
                outcome, source = model, "agent"
            elif status == "executed_fallback":
                outcome = (slot.get("baseline", {}).get(FUSION) or baseline.get("baseline", {}).get(FUSION) or {})
                source = "fallback" if outcome else None
                if outcome and "initial_ranking" in model:
                    outcome = outcome | {"initial_ranking": model["initial_ranking"]}
            elif status == "legal_empty":
                outcome, source = model, "legal_empty"
            once = _assess(outcome, label, slot, ranking_source=source, available=source is not None)
            if "initial_ranking" in model:
                once["initial_position"] = _rank([{"entity": entity} for entity in model["initial_ranking"]], _truth(label))
            result[f"{method}.{repetition}"] = once
    return result


def _metrics(rows, *, model_only=False):
    denominator = len(rows)
    selected = [row for row in rows if not model_only or row["ranking_source"] == "agent"]
    positions = [row["position"] for row in selected if row["position"] is not None]
    refs = sum(row["references"] for row in selected)
    resolved = sum(row["resolved_references"] for row in selected)
    checked = sum(row["verified_references"] for row in selected)
    comparable = [row["fault_type_match"] for row in selected if row["fault_type_match"] is not None]
    initial_hits = sum(row["initial_position"] is not None and row["initial_position"] <= 6 for row in selected)
    stages = defaultdict(Counter)
    for row in rows:
        for stage in row["stages"]:
            stages[stage["role"]][stage["status"]] += 1
            stages[stage["role"]]["elapsed_ms"] += stage.get("elapsed_ms") or 0
    return {"denominator": denominator, "ac_at_1": sum(pos == 1 for pos in positions) / denominator if denominator else None,
            "ac_at_3": sum(pos <= 3 for pos in positions) / denominator if denominator else None,
            "mrr": math.fsum(1 / pos for pos in positions) / denominator if denominator else None,
            "initial_recall_at_6": initial_hits / denominator if denominator else None,
            "matched_cases": len(positions), "displayable_rankings": sum(row["ranked"] for row in selected),
            "legal_agent_outputs": sum(row["ranking_source"] == "agent" for row in selected),
            "legal_agent_output_coverage": sum(row["ranking_source"] == "agent" for row in selected) / denominator
            if denominator else None,
            "fallbacks": sum(row["ranking_source"] == "fallback" for row in rows),
            "abstentions": sum(row["abstained"] for row in selected),
            "statuses": dict(Counter(row["status"] for row in rows)),
            "references": refs, "resolved_references": resolved, "verified_references": checked,
            "reference_resolution_rate": resolved / refs if refs else None,
            "reference_verification_rate": checked / refs if refs else None,
            "fault_type_matches": sum(comparable), "fault_type_comparable": len(comparable),
            "cost_microusd": sum(row["usage"].get("charged_microusd", 0) for row in rows),
            "physical_attempts": sum(row["usage"].get("attempts", 0) for row in rows),
            "unknown_attempts": sum(row["usage"].get("unknown", 0) for row in rows),
            "source_partial_slots": sum(row["source_partial"] is True for row in rows),
            "elapsed_seconds": math.fsum(row["elapsed_seconds"] or 0 for row in rows),
            "stages": dict(stages)}


def _all_methods(rows, protocol):
    names = [*METHODS, *(f"{method}.{r['repetition_id']}" for method in protocol["paired_model_variants"]
                         for r in protocol["model_repetitions"])]
    table = {name: _metrics([row[name] for row in rows]) for name in names}
    model_only = {name: _metrics([row[name] for row in rows], model_only=True) for name in names if name not in METHODS}
    return {"end_to_end": table, "legal_model_only": model_only}


def _paired(rows, protocol):
    comparisons = {}
    for repetition in protocol["model_repetitions"]:
        slot = repetition["repetition_id"]
        for left, right in ((f"full.{slot}", FUSION), (f"no_graph.{slot}", FUSION), (f"full.{slot}", f"no_graph.{slot}")):
            found = Counter()
            for row in rows:
                pos1, pos2 = row[left]["position"], row[right]["position"]
                rank1, rank2 = (1 / pos1 if pos1 else 0), (1 / pos2 if pos2 else 0)
                found["left_better" if rank1 > rank2 else "right_better" if rank1 < rank2 else "tied"] += 1
            comparisons[f"{left} / {right}"] = {"pairs": len(rows), **dict(found)}
    return comparisons


def _healthy(rows, protocol):
    methods = [*METHODS, *(f"{method}.{r['repetition_id']}" for method in protocol["paired_model_variants"]
                           for r in protocol["model_repetitions"])]
    return {name: {"denominator": len(rows), "displayable_false_positive": sum(row[name]["ranked"] for row in rows),
                   "refused": sum(row[name]["abstained"] for row in rows),
                   "statuses": dict(Counter(row[name]["status"] for row in rows))} for name in methods}


def _verify_matrix(sealed, protocol):
    manifest = validate_manifest(sealed["manifest"], protocol)
    if (sealed.get("schema_version") != SEALED_SCHEMA or sealed.get("manifest_hash") != _digest(manifest)
            or not isinstance(sealed.get("items"), list)):
        raise ValueError("invalid_sealed_evaluation")
    expected = {row["id"]: row for row in matrix(manifest, protocol, sealed["batch_id"])}
    slots = {}
    for item in sealed["items"]:
        row = expected.pop(item.get("slot_id"), None)
        if (not row or item["status"] not in SLOT_STATUSES or item["status"] in {"queued", "running"}
                or any(item[field] != row[field] for field in ("case_id", "variant", "repetition_id"))
                or any(item[field] != row["data"][field] for field in ("event_id", "snapshot_id", "content_digest"))
                or item["protocol"] != row["data"]["observation_protocol"]):
            raise ValueError("invalid_sealed_matrix_slot")
        key = (item["case_id"], item["protocol"], item["event_id"], item["variant"], item["repetition_id"])
        slots[key] = item
    if expected:
        raise ValueError("incomplete_sealed_matrix")
    return manifest, slots


def calculate_m3_scores(sealed, labels, protocol=None):
    protocol = protocol or load_protocol()
    manifest, slots = _verify_matrix(sealed, protocol)
    if (labels.get("schema_version") != LABELS_SCHEMA or labels.get("manifest_hash") != sealed["manifest_hash"]
            or labels.get("suite") != manifest["suite"] or not isinstance(labels.get("cases"), list)):
        raise ValueError("private_labels_do_not_match_sealed_manifest")
    truth = {label["case_id"]: label for label in labels["cases"]}
    if len(truth) != len(labels["cases"]) or set(truth) != {case["case_id"] for case in manifest["cases"]}:
        raise ValueError("incomplete_private_labels")
    results = {"schema_version": "glide.m3.scores.v1", "batch_id": sealed["batch_id"], "suite": manifest["suite"],
               "manifest_hash": sealed["manifest_hash"], "sealed_hash": _digest(sealed), "mock": sealed["mock"],
               "response_models": sealed["response_models"], "model_release_changed": sealed["model_release_changed"],
               "model_fingerprints": sealed["model_fingerprints"],
               "cases": [], "preflight": sealed["preflight"]}
    rows, replay, replay_conditional, healthy, supplement = [], [], [], [], []
    coverage = Counter()
    for case in sorted(manifest["cases"], key=lambda value: value["case_id"]):
        case_id, label = case["case_id"], truth[case["case_id"]]
        row = {"case_id": case_id}
        results["cases"].append(row)
        if manifest["suite"] == "re2-ob":
            known = _case_results((case_id, "known_onset", None), slots, protocol, label)
            rows.append(known)
            coverage[case["alert_replay"]["status"]] += 1
            chosen, annotated = associate_firings(case["alert_replay"]["events"], label.get("injection_ns"),
                                                    protocol["alert_association_seconds"])
            replay_result = _case_results((case_id, "alert_replay", chosen["event_id"] if chosen else None), slots,
                                          protocol, label)
            replay.append(replay_result)
            for item in annotated:
                coverage[item["disposition"]] += 1
                item["methods"] = _case_results((case_id, "alert_replay", item["event_id"]), slots, protocol, label)
            if chosen:
                replay_conditional.append(replay_result)
                coverage["associated_valid_snapshot"] += chosen["status"] == "ok"
            row.update(known_onset=known, acquisition_status=case["acquisition_status"],
                       alert_replay={"status": case["alert_replay"]["status"],
                                     "reasons": case["alert_replay"].get("reasons", []), "events": annotated})
        else:
            kind = label.get("fault_type")
            if case["window_kind"] == "main" and kind not in {"payment_internal", "ad_cpu", "checkout_unreachable", "healthy"}:
                raise ValueError("invalid_demo_label")
            chosen_protocol = "demo" if case["window_kind"] == "main" else "demo_natural_alert"
            result = _case_results((case_id, chosen_protocol, None), slots, protocol, label)
            if chosen_protocol == "demo_natural_alert":
                supplement.append(result)
            elif kind == "healthy":
                healthy.append(result)
            else:
                rows.append(result)
            row["methods"] = result
    if manifest["suite"] == "re2-ob":
        results.update(known_onset=_all_methods(rows, protocol), known_onset_paired=_paired(rows, protocol),
                       alert_replay={"denominator": protocol["source_cases"], "coverage": dict(coverage),
                                     "end_to_end": _all_methods(replay, protocol),
                                     "paired": _paired(replay, protocol),
                                     "trigger_conditional": _all_methods(replay_conditional, protocol)
                                     if replay_conditional else None})
    else:
        if len(healthy) != 5 or len(rows) != 9:
            raise ValueError("invalid_demo_label_denominators")
        healthy_bounds = [(parse_ns(item["coverage_start_ns"]), parse_ns(item["coverage_end_ns"]))
                          for item in labels["cases"] if item.get("coverage_start_ns") is not None]
        false_alerts = sum(any(start <= parse_ns(item["firing_tick_ns"]) <= stop for start, stop in healthy_bounds)
                           for item in labels["cases"] if "firing_tick_ns" in item)
        results.update(demo_faults=_all_methods(rows, protocol), demo_paired=_paired(rows, protocol),
                       demo_healthy=_healthy(healthy, protocol), natural_alerts={"denominator": len(supplement),
                                      "healthy_false_firings": false_alerts, "covered_healthy_windows": len(healthy_bounds),
                                      "baseline_methods": {method: _metrics([row[method] for row in supplement])
                                                           for method in METHODS}})
    return results


def score_m3(sealed_path, labels_root, output):
    sealed_path, labels_root, output = map(_safe_path, (sealed_path, labels_root, output))
    _disjoint(sealed_path.parent, labels_root)
    if output in (sealed_path, labels_root):
        raise ValueError("evaluation_output_conflict")
    result = calculate_m3_scores(read_json(sealed_path), read_json(labels_root / "labels.json"))
    return publish_json(output, result)
