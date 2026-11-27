"""Score completed diagnosis outputs against separately stored labels for six fixed cases."""

import json
import math
import os
import tempfile

from ..snapshot import _safe_path, canonical_bytes

METHODS = ("baro_engineering_v1", "strix_engineering_v1", "deterministic_rrf_v1", "baro_rcaeval_pinned")
DENOMINATOR = 6


def calculate_scores(reports: list[dict], labels: list[dict]) -> dict:
    by_case = {label["case_id"]: label for label in labels}
    if len(labels) != DENOMINATOR or len(by_case) != DENOMINATOR:
        raise ValueError("Independent scoring requires six uniquely labeled cases")
    reports_by_case = {}
    for report in reports:
        case_id = report.get("case_id")
        if case_id not in by_case:
            continue
        if case_id in reports_by_case and reports_by_case[case_id] != report:
            raise ValueError("Conflicting diagnosis reports for the same blind case")
        reports_by_case[case_id] = report

    positions = {method: [] for method in METHODS}
    diagnoses = []
    for case_id, label in sorted(by_case.items()):
        truth = (label["environment_id"], label.get("service_namespace", "default"), label["root_service"])
        report = reports_by_case.get(case_id)
        methods = report.get("methods", {}) if report is not None else {}
        row = {"case_id": case_id, "diagnosis_status": "missing" if report is None else report.get("status", "ok"),
               "methods": {}}
        diagnoses.append(row)
        for method in METHODS:
            result = methods.get(method, {})
            ranking = result.get("ranking", [])
            fallback_status = "missing"
            if result:
                fallback_status = "provisional" if ranking else "insufficient_evidence"
            status = result.get("status", fallback_status)
            if status != "provisional":
                ranking = []
            position = None
            for index, candidate in enumerate(ranking, 1):
                entity = candidate["entity"]
                key = (entity["environment_id"], entity["service_namespace"], entity["service_name"])
                if key == truth:
                    position = index
                    break
            if position is not None:
                positions[method].append(position)
            row["methods"][method] = {"position": position, "status": status}

    return {"schema_version": "glide.scores.v1", "denominator": DENOMINATOR, "cases": diagnoses,
            "methods": {method: {
                "ac_at_1": sum(pos == 1 for pos in found) / DENOMINATOR,
                "ac_at_3": sum(pos <= 3 for pos in found) / DENOMINATOR,
                "mrr": math.fsum(1 / pos for pos in found) / DENOMINATOR,
                "recall_at_6": sum(pos <= 6 for pos in found) / DENOMINATOR,
                "matched_cases": len(found),
            } for method, found in positions.items()}}


def score_reports(reports_root, labels_root, output):
    """Read score-side inputs only and publish one new score artifact."""
    reports_root, labels_root, output = map(_safe_path, (reports_root, labels_root, output))
    if reports_root.is_relative_to(labels_root) or labels_root.is_relative_to(reports_root):
        raise ValueError("Diagnosis reports and private labels need disjoint paths")
    labels_path = labels_root if labels_root.is_file() else _safe_path(labels_root / "labels.json")
    labels = json.loads(labels_path.read_bytes())
    if labels.get("schema_version") != "glide.labels.v1":
        raise ValueError("Unsupported private labels schema")
    if not reports_root.exists():
        raise FileNotFoundError("Diagnosis reports root does not exist")

    paths = [reports_root] if reports_root.is_file() else sorted(reports_root.rglob("report.json"))
    reports = []
    for path in paths:
        if any(part.startswith(".pending-") for part in path.relative_to(reports_root).parts):
            continue
        report = json.loads(_safe_path(path).read_bytes())
        if report.get("schema_version") != "glide.report.v1":
            raise ValueError("Unsupported diagnosis report schema")
        reports.append(report)
    scores = calculate_scores(reports, labels["cases"])
    preparation_path = labels_path.with_name("preparation.json")
    if preparation_path.exists():
        statuses = json.loads(_safe_path(preparation_path).read_bytes())
        by_case = {row["case_id"]: row for row in statuses["cases"]}
        for row in scores["cases"]:
            result = by_case.get(row["case_id"], {})
            row.update(acquisition_status=result.get("acquisition_status", "unknown"),
                       import_status=result.get("import_status", "unknown"))
    raw = canonical_bytes(scores)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".pending-score-", dir=output.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, _safe_path(output))
    finally:
        os.unlink(temporary)
    return output
