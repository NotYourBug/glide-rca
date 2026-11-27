"""Single-column adaptation of RCAEval BARO at 90b63a4. See THIRD_PARTY_NOTICES.md."""

import math

import numpy as np
from sklearn.preprocessing import RobustScaler

REVISION = "90b63a46ac1e969f1fa9015318b51e455c62f8c4"


def score_column(name: str, normal: list[float], anomaly: list[float]) -> tuple[float | None, list[str]]:
    """Apply the fixed non-None dataset branch to one already split bucket series."""
    if name in {"time", "time.1", "Time"}:
        return None, ["time_column"]

    dropped = []
    if all(value == normal[0] for value in normal):
        dropped.append("constant_baseline_column")
    if all(value == anomaly[0] for value in anomaly):
        dropped.append("constant_anomaly_column")
    if dropped:
        return None, dropped

    baseline_values = np.asarray(normal, dtype=float).reshape(-1, 1)
    anomaly_values = np.asarray(anomaly, dtype=float).reshape(-1, 1)
    if name.endswith("_mem"):
        baseline_values /= 1e6
        anomaly_values /= 1e6
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        scaled = RobustScaler().fit(baseline_values).transform(anomaly_values)[:, 0]
    if not all(map(math.isfinite, scaled)):
        return None, ["nonfinite_offset"]
    return float(max(scaled)), []
