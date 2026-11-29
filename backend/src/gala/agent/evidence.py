"""Local M1 evidence selection and the narrow projection passed to model roles."""

from collections import defaultdict

from gala.identity import entity_key
from gala.normalize import metric_view
from gala.ranking import _status_conflicts, _trace_admission
from gala.snapshot import _digest, _evidence_id, _evidence_payload, canonical_bytes
from gala.time_policy import BUCKET_NS
from gala.topology import span_index, span_phase

from .schemas import FACT_VERSION, SELECTOR_VERSION

METRIC_METHOD = "baro_engineering_v1"
TRACE_METHOD = "strix_engineering_v1"
FUSION_METHOD = "deterministic_rrf_v1"
LOCAL_ANOMALIES = {"metric_anomaly", "server_anomaly"}
MECHANISMS = {"cpu_saturation": "cpu", "memory_pressure": "memory",
              "server_errors": "error_ratio", "server_latency": "latency"}
TRACE_GAPS = {"conflicting_span": "identity_conflict", "unknown_entity_or_kind": "identity_conflict",
              "unfinished_span": "timing_uncertain", "unverified_instrumentation": "scope_uncertain"}
RESOURCE_UNITS = {"cpu": ("percent", {"ns", "percent", "ratio"}), "memory": ("bytes", {"bytes"})}
RESOURCE_QUERIES = {"cpu": "cpu_percent", "memory": "memory_bytes"}
LOG_CATEGORIES = {"timeouterror": "timeout", "deadlineexceeded": "timeout",
                  "connectionerror": "connection", "connectionrefusederror": "connection",
                  "memoryerror": "resource", "outofmemoryerror": "resource"}


def _entity(entity):
    return {key: entity[key] for key in ("environment_id", "service_namespace", "service_name")}


def _lineage(series):
    kind, unit = series["semantic_type"], series["unit"]
    if kind in {"error_ratio", "latency", "throughput"}:
        # Unknown RED ancestry can never contribute independent support.
        return "span"
    confirmed = RESOURCE_UNITS.get(kind)
    if (confirmed and confirmed[0] == unit and series["source_unit"] in confirmed[1]
            and series.get("conversion_version") == "glide.prometheus.v1"
            and series.get("source_query") == RESOURCE_QUERIES[kind]):
        return "resource"
    return "unknown"


def _metric_admitted(bucket, diagnostic):
    if diagnostic["basis"] == "absolute_threshold":
        return bucket["value"] > diagnostic["absolute_threshold"] and (bucket["request_count"] or 0) >= 20
    delta = bucket["value"] - diagnostic["baseline_median"]
    return delta >= diagnostic["min_delta"] and delta / diagnostic["baseline_iqr"] >= 3


def _complete_run(buckets):
    ordered = sorted(buckets)
    return [time for time in ordered if ((time - BUCKET_NS in buckets and time + BUCKET_NS in buckets)
            or time + BUCKET_NS in buckets and time + 2 * BUCKET_NS in buckets
            or time - BUCKET_NS in buckets and time - 2 * BUCKET_NS in buckets)]


def _status_conflict(span):
    codes = {"http.response.status_code", "http.status_code", "rpc.grpc.status_code", "grpc.status_code"}
    attributes = {key: int(value) if isinstance(value, str) and value.isascii() and value.isdecimal()
                  and len(value) <= 3 else value for key, value in span["attributes"].items() if key in codes}
    return bool(_status_conflicts([dict(span, attributes=attributes)]))


class Evidence:
    def __init__(self, snapshot, baseline, graph):
        self.snapshot = snapshot
        self.window = snapshot["window"]
        self.tau = self.window["incident_time_ns"]
        rows = [*snapshot["entities"], *(node["entity"] for node in graph["nodes"])]
        entities = {entity_key(row): _entity(row) for row in rows}
        self.aliases = {key: f"S{i:03}" for i, key in enumerate(sorted(entities), 1)}
        self.entities = {self.aliases[key]: entity for key, entity in entities.items()}
        self.registered = {ref["evidence_id"]: ref for ref in snapshot["evidence"]}
        if len(self.registered) != len(snapshot["evidence"]):
            raise ValueError("Duplicate source evidence")
        self.by_alias = {}
        self._local = defaultdict(list)
        self.gaps = defaultdict(set)
        self.edges = {}
        self._neighbors = defaultdict(set)
        self._metrics(baseline["methods"][METRIC_METHOD]["diagnostics"]["series"], snapshot["metrics"])
        spans, _ = span_index(snapshot)
        valid_spans = {span["evidence_id"]: span for span in spans.values()
                       if self._valid(span, span.get("entity"), span["start_time_ns"], span["end_time_ns"])}
        self._traces(baseline["methods"][TRACE_METHOD]["diagnostics"]["admission"], graph["nodes"], valid_spans)
        self._logs(snapshot["logs"])
        self._edges(graph["edges"], valid_spans)

    def alias(self, entity):
        return self.aliases[entity_key(entity)]

    def entity_facts(self, alias):
        return self._local.get(alias, [])

    def neighbors(self, alias):
        return self._neighbors.get(alias, set())

    def incident_edges(self, alias):
        return [edge for edge in self.edges.values() if alias in (edge["caller"], edge["callee"])]

    def _valid(self, row, entity, start, end):
        ref = self.registered.get(row.get("evidence_id"))
        return (entity is not None and ref is not None and not ref.get("parent_ids")
                and self.window["baseline_start_ns"] <= start <= end <= self.window["as_of_ns"]
                and ref["entity"] == entity and ref["start_time_ns"] == start and ref["end_time_ns"] == end
                and ref["payload_digest"] == _digest(_evidence_payload(row))
                and ref["evidence_id"] == _evidence_id(self.snapshot["snapshot_id"], ref["source_locator"],
                                                       ref["payload_digest"]))

    def _fact(self, alias, kind, parents, values, *, edge_alias=None):
        ids = sorted(set(parents))
        refs = [self.registered[parent] for parent in ids]
        if not refs:
            return
        entity = self.entities[alias]
        fact = {"schema_version": FACT_VERSION, "entity": entity, "kind": kind,
                "start_time_ns": min(ref["start_time_ns"] for ref in refs),
                "end_time_ns": max(ref["end_time_ns"] for ref in refs), "parent_ids": ids, "values": values}
        fact["fact_id"] = _digest([self.snapshot["snapshot_id"], self.snapshot["content_digest"],
                                   SELECTOR_VERSION, fact])
        fact["alias"] = edge_alias or f"E{len(self.by_alias) + 1:05}"
        self.by_alias[fact["alias"]] = fact
        if edge_alias is None:
            self._local[alias].append(fact)
        return fact

    def _metrics(self, diagnostics, series_rows):
        grades = {row["series_id"]: row for row in diagnostics}
        groups = defaultdict(list)
        for series in series_rows:
            if series["entity"] is not None:
                groups[self.alias(series["entity"])].append(series)
        for alias, series in sorted(groups.items()):
            ordered = sorted(series, key=lambda row: (
                "basis" not in grades.get(row["series_id"], {}), _lineage(row) != "resource",
                -grades.get(row["series_id"], {}).get("score", 0), row["series_id"]))
            if len(ordered) > 6:
                self.gaps[alias].add("metric_groups_truncated")
            for row in ordered[:6]:
                self._metric(alias, row, grades.get(row["series_id"]))

    def _metric(self, alias, series, grade):
        available = {point["evidence_id"]: point for point in series["points"]
                     if self._valid(point, series["entity"], point["timestamp_ns"], point["timestamp_ns"])}
        view = metric_view(series, self.window)
        anomaly = view["anomaly"]
        values = {"semantic": series["semantic_type"], "unit": series["unit"], "lineage": _lineage(series),
                  "series": _digest(series["series_id"]),
                  "baseline_buckets": len(view["baseline"]), "anomaly_buckets": len(anomaly),
                  "baseline_coverage": view["coverage"]}
        qualified = {}
        if (grade and "basis" in grade and grade["entity"] == series["entity"]
                and grade["semantic_type"] == values["semantic"] and grade["unit"] == values["unit"]
                and len(view["baseline"]) >= 20 and view["baseline_observations"] >= 20
                and (view["coverage"] or 0) >= 0.8):
            allowed = set(grade["evidence_ids"])
            qualified = {time: bucket for time, bucket in anomaly.items()
                         if _metric_admitted(bucket, grade) and bucket["evidence_ids"]
                         and all(ref in allowed and ref in available for ref in bucket["evidence_ids"])}
            run = _complete_run(qualified)
            if run:
                self._fact(alias, "metric_anomaly", [ref for time in run for ref in qualified[time]["evidence_ids"]],
                           dict(values, basis=grade["basis"], highest_bucket=max(qualified[t]["value"] for t in run),
                                qualified_buckets=len(run)))

        anomaly_ids = {ref for bucket in anomaly.values() for ref in bucket["evidence_ids"]}
        first_bucket = -(-self.window["anomaly_start_ns"] // BUCKET_NS) * BUCKET_NS
        expected = len(range(first_bucket, self.window["as_of_ns"] - BUCKET_NS + 1, BUCKET_NS))
        cadence = series.get("native_cadence_ns")
        if (values["lineage"] == "resource" and expected >= 3 and len(anomaly) == expected
                and anomaly_ids and anomaly_ids <= available.keys() and cadence):
            # Match all actual native slots before treating coverage as evidence of a low reading.
            first = -(-self.window["anomaly_start_ns"] // cadence)
            stop = self.window["as_of_ns"] // cadence
            seen = {stamp // cadence for ref in anomaly_ids for stamp in available[ref]["source_timestamps"]
                    if first <= stamp // cadence < stop}
            if stop > first and len(seen) == stop - first:
                self._fact(alias, "resource_measurement", anomaly_ids,
                           dict(values, maximum=max(available[ref]["value"] for ref in anomaly_ids)))

        anomalous = sorted(anomaly_ids & available.keys(),
                           key=lambda ref: (available[ref]["timestamp_ns"], ref))
        healthy = sorted({ref for bucket in view["baseline"].values() for ref in bucket["evidence_ids"]}
                         & available.keys(), key=lambda ref: (-available[ref]["timestamp_ns"], ref))
        significant = sorted(anomalous, key=lambda ref: (-available[ref]["value"], ref))
        selected = list(dict.fromkeys(anomalous[:2] + significant[:8] + healthy[:2]))
        if selected:
            points = [{"parent": ref, "timestamp_ns": available[ref]["timestamp_ns"],
                       "value": available[ref]["value"]} for ref in selected]
            self._fact(alias, "metric_samples", selected, dict(values, points=points))
        if len(anomalous) + len(healthy) > len(selected):
            self.gaps[alias].add("metric_points_sampled")

    def _traces(self, admissions, nodes, spans):
        by_entity = defaultdict(list)
        for span in spans.values():
            if span["kind"] == "SERVER" and span_phase(span, self.window) == "anomaly":
                by_entity[self.alias(span["entity"])].append(span)
        admitted = {self.alias(row["entity"]): row for row in admissions}
        for node in nodes:
            alias = self.alias(node["entity"])
            self.gaps[alias].update(TRACE_GAPS[reason] for reason in node["completeness_reasons"]
                                    if reason in TRACE_GAPS)
            local = sorted(by_entity[alias], key=lambda row: (row["start_time_ns"], row["evidence_id"]))
            complete = [row for row in local if row["trace_complete"] and row["instrumentation_verified"]
                        and not row.get("control_span_excluded") and not _status_conflict(row)]
            if any(_status_conflict(row) for row in local):
                self.gaps[alias].add("counterevidence_unresolved")
            admission = admitted.get(alias)
            if admission and admission["admitted"] and complete and len(complete) == len(local):
                qualified = _trace_admission(complete, admission["exclusion_reasons"])
                if qualified["admitted"]:
                    ids = set(admission["evidence_ids"]) & set(qualified["evidence_ids"])
                    if ids == set(qualified["evidence_ids"]):
                        self._fact(alias, "server_anomaly", ids,
                                   {"lineage": "span", "basis": qualified["basis"],
                                    "buckets": qualified["consecutive_buckets"], "span_count": len(ids)})
            errors = [row for row in complete if row["status_encoding"] == "otlp" and row["status_code"] == 2]
            for row in errors[:6]:
                self._fact(alias, "observed_server_error", [row["evidence_id"]], {"lineage": "span"})
            other = [row for row in complete if row not in errors[:6]]
            other.sort(key=lambda row: (-(row["end_time_ns"] - row["start_time_ns"]), row["evidence_id"]))
            for row in other[:12 - min(len(errors), 6)]:
                status = ("error" if row["status_code"] == 2 else "ok" if row["status_code"] == 1 else "unknown"
                          ) if row["status_encoding"] == "otlp" else "unknown"
                self._fact(alias, "server_span_sample", [row["evidence_id"]],
                           {"lineage": "span", "status": status,
                            "duration_ms": (row["end_time_ns"] - row["start_time_ns"]) / 1e6})
            if len(complete) > 12:
                self.gaps[alias].add("server_spans_sampled")
            if not complete:
                self.gaps[alias].add("insufficient_traces")

    def _logs(self, logs):
        groups = defaultdict(list)
        for row in logs:
            time = row["event_time_ns"]
            if not self._valid(row, row["entity"], time, time):
                continue
            raw_level = row.get("severity")
            raw_level = raw_level.get("text") if isinstance(raw_level, dict) else raw_level
            level = str(raw_level).upper()
            level = level if level in {"ERROR", "WARN", "FATAL", "INFO", "DEBUG", "TRACE"} else "UNKNOWN"
            error_type = row["attributes"].get("exception.type", row["attributes"].get("error.type", ""))
            category = LOG_CATEGORIES.get(str(error_type).rsplit(".", 1)[-1].lower(), "unknown")
            alias = self.alias(row["entity"])
            groups[alias, level, category].append(row)
        counts = defaultdict(int)
        for alias, level, category in sorted(groups, key=lambda item: (
                item[0], item[1] not in {"ERROR", "FATAL", "WARN"}, item[2] == "unknown", item)):
            rows = sorted(groups[alias, level, category], key=lambda row: (row["event_time_ns"], row["evidence_id"]))
            counts[alias] += 1
            if counts[alias] > 8:
                self.gaps[alias].add("log_groups_truncated")
                continue
            sample = rows[:2] + rows[-1:]
            self._fact(alias, "log_group", [row["evidence_id"] for row in sample],
                       {"lineage": "log", "severity": level, "category": category, "count": len(rows)})

    def _edges(self, edges, spans):
        ordered = sorted(edges, key=lambda row: (self.alias(row["caller"]), self.alias(row["callee"])))
        for row in ordered:
            caller, callee = self.alias(row["caller"]), self.alias(row["callee"])
            if caller == callee:
                continue
            sides = defaultdict(lambda: defaultdict(list))
            selected = []
            for ref in row["evidence_ids"]:
                span = spans.get(ref)
                if not span or span.get("control_span_excluded") or span_phase(span, self.window) is None:
                    continue
                alias = self.alias(span["entity"])
                if alias not in {caller, callee}:
                    continue
                sides[span["trace_id"]][alias].append(span)
                if ("client_peer" in row["observed_relation"] and alias == caller and span["kind"] == "CLIENT"
                        and span.get("peer_verified") and span.get("peer_entity")
                        and self.alias(span["peer_entity"]) == callee):
                    selected.append([span])
            if "parent_child" in row["observed_relation"]:
                for group in sides.values():
                    if caller in group and callee in group:
                        selected.append([min(group[side], key=lambda span: (span["start_time_ns"], span["evidence_id"]))
                                         for side in (caller, callee)])
            if not selected:
                continue
            selected.sort(key=lambda group: (min(span["start_time_ns"] for span in group),
                                             sorted(span["evidence_id"] for span in group)))
            anomalous = [group for group in selected if all(span_phase(span, self.window) == "anomaly"
                                                            for span in group)]
            sample = anomalous[:4] + selected[:1] + selected[-1:]
            edge_alias = f"G{len(self.edges) + 1:03}"
            fact = self._fact(caller, "observed_edge", [span["evidence_id"] for group in sample for span in group],
                              {"caller": caller, "callee": callee, "observations": len(selected),
                               "anomaly_intervals": [[min(span["start_time_ns"] for span in group),
                                                      max(span["end_time_ns"] for span in group)]
                                                     for group in anomalous[:4]]}, edge_alias=edge_alias)
            edge = {"alias": edge_alias, "caller": caller, "callee": callee, "fact_id": fact["fact_id"]}
            self.edges[edge_alias] = edge
            self._neighbors[caller].add(callee)
            self._neighbors[callee].add(caller)

    def outbound(self, fact):
        # Only these constructors can add values, and they contain no free text.
        values = {key: value for key, value in fact["values"].items()
                  if key not in {"points", "anomaly_intervals", "series"}}
        if "points" in fact["values"]:
            values["points"] = [[self._relative(point["timestamp_ns"]), point["value"]]
                                for point in fact["values"]["points"]]
        if "anomaly_intervals" in fact["values"]:
            values["anomaly_intervals"] = [[self._relative(left), self._relative(right)]
                                          for left, right in fact["values"]["anomaly_intervals"]]
        return {"id": fact["alias"], "kind": fact["kind"], "values": values,
                "start_ms": self._relative(fact["start_time_ns"]), "end_ms": self._relative(fact["end_time_ns"])}

    def _relative(self, ns):
        return (ns - self.tau) / 1e6


def build_evidence(snapshot, baseline, graph):
    if (snapshot["snapshot_id"] != baseline["snapshot_id"] or snapshot["content_digest"] != baseline["content_digest"]
            or canonical_bytes(snapshot["window"]) != canonical_bytes(baseline["window"])):
        raise ValueError("Baseline does not belong to the verified snapshot")
    return Evidence(snapshot, baseline, graph)
