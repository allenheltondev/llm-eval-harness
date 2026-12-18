"""Compare independent binary review labels on the same anonymized patches.

Run with python -m nimbus.agentjobs.calibration reviews.json
"""

import json
import sys
from collections.abc import Mapping

from nimbus.agentjobs.compare import wilson


def agreement(reference: Mapping[str, bool], judge: Mapping[str, bool]) -> dict:
    if not reference or set(reference) != set(judge):
        raise ValueError("Provide the same nonempty set of patch IDs for both raters")
    if any(type(v) is not bool for labels in (reference, judge) for v in labels.values()):
        raise ValueError("Each label must be true (ready) or false (blocked)")
    n = len(reference)
    mismatches = sorted(k for k in reference if reference[k] != judge[k])
    matches = n - len(mismatches)
    a, b = sum(reference.values()), sum(judge.values())
    expected = a * b + (n - a) * (n - b)
    return {
        "patches": n,
        "agreement": matches / n,
        "interval": wilson(matches, n),
        "cohens_kappa": (matches * n - expected) / (n * n - expected)
        if expected != n * n
        else None,
        "false_approvals": sum(judge[k] for k in mismatches),
        "false_rejections": sum(reference[k] for k in mismatches),
        "disagreements": mismatches,
    }


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as source:
        labels = json.load(source)
    print(json.dumps(agreement(labels["reference"], labels["judge"]), indent=2))
