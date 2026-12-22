"""The validator's process in a MicroVM: a run on stdin, its report on the descriptor named.

stdout is the log. The descriptor is this process's alone: what it starts does not inherit it.
"""

from __future__ import annotations

import json
import logging
import os
import sys

from nimbus.worker import bench_validator


def main(descriptor: int) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
    os.set_inheritable(descriptor, False)
    report = bench_validator.given(json.load(sys.stdin))
    with os.fdopen(descriptor, "w", encoding="utf-8") as out:
        json.dump(report, out)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(int(sys.argv[1])))
