"""Deterministic reports depend only on a verified blind snapshot."""

import importlib.metadata
import json
import os
import time
import uuid
import sys

from .ranking import fuse, rank_metrics, rank_traces
from .snapshot import _safe_path, _write, canonical_bytes, load_snapshot
from .topology import build_graph


def _process_peak():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize",
                "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        api = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
        api.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        api.restype = wintypes.BOOL
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        if not api(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return counters.PeakWorkingSetSize
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def diagnose_snapshot(snapshot_path, output_path):
    started = time.monotonic()
    deadline = started + 60
    output = _safe_path(output_path)
    if output.exists():
        raise FileExistsError("report output already exists")
    data = load_snapshot(snapshot_path)
    graph = build_graph(data)
    metric = rank_metrics(data)
    trace = rank_traces(data, graph)
    fusion = fuse(metric, trace)
    methods = {result["method"]: result for result in (metric, trace, fusion)}
    reference = metric.pop("reference", None)
    if reference is not None:
        methods[reference["method"]] = reference
    evidence = {row["evidence_id"] for row in data["evidence"]}

    def check_references(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "evidence_ids" and any(eid not in evidence for eid in child):
                    raise ValueError("report references evidence outside the snapshot")
                check_references(child)
        elif isinstance(value, list):
            for child in value:
                check_references(child)

    check_references([graph, methods])
    versions = {name: importlib.metadata.version(name) for name in
                ("glide-rca", "numpy", "pandas", "scikit-learn", "networkx", "scipy", "pydantic")}
    report = {"schema_version": "glide.report.v1", "case_id": data["incident"]["incident_id"],
              "snapshot_id": data["snapshot_id"], "content_digest": data["content_digest"],
              "status": "provisional" if fusion["ranking"] else "insufficient_evidence",
              "incident": data["incident"], "window": data["window"], "methods": methods,
              "quality": data["quality"], "policy": data["policy"], "versions": versions,
              "evidence_count": len(evidence)}
    text = ["# GLIDE RCA deterministic baseline", "", f"Status: {report['status']}", "",
            f"Snapshot: `{data['snapshot_id']}`", "", "RRF scores are ranks, not probabilities.", ""]
    for method, result in methods.items():
        text.extend([f"## {method}", "", f"Method status: {result['status']}", ""])
        for position, item in enumerate(result["ranking"], 1):
            name = item["entity"]["service_name"]
            refs = ", ".join(f"`{eid}`" for eid in item.get("evidence_ids", []))
            text.append(f"{position}. {name}: {item['score']:.8g}; evidence: {refs or 'unavailable'}")
        if not result["ranking"]:
            text.append("No eligible anomaly ranking; inspect JSON diagnostics and data quality.")
        text.append("")
    text.extend(["## Data quality", "", "```json", json.dumps(data["quality"], ensure_ascii=False, indent=2), "```", ""])
    if time.monotonic() >= deadline:
        raise TimeoutError("diagnosis deadline exceeded")
    output.parent.mkdir(parents=True, exist_ok=True)
    pending = output.with_name(".pending-" + uuid.uuid4().hex)
    pending.mkdir()
    _write(pending / "graph.json", canonical_bytes(graph))
    _write(pending / "report.json", canonical_bytes(report))
    _write(pending / "report.md", "\n".join(text).encode("utf-8"))
    peak = _process_peak()
    _write(pending / "run.json", canonical_bytes({"run_id": uuid.uuid4().hex,
           "elapsed_seconds": time.monotonic() - started, "peak_process_bytes": peak,
           "memory_scope": "process peak working set; cumulative for process; excludes Docker"}))
    if time.monotonic() >= deadline:
        raise TimeoutError("diagnosis publication deadline exceeded")
    os.rename(pending, output)
    return output / "report.json"
