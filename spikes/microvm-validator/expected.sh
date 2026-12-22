#!/usr/bin/env bash
#
# Rewrites image/spike/expected.json: what the gates answer for each case under real docker,
# the grading container as it runs today. Needs docker and the spike's image, built locally:
#
#   ./spike.sh context /tmp/ctx && docker build -t nimbus-spike /tmp/ctx && ./expected.sh
#
# The gate code comes from that image, so both sides of the comparison run the same code and
# git; only the container runtime differs. The host's /tmp is shared because the daemon is
# the host's: it mounts the checkouts by their path there.

set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
image="$(cat "$here/grading-image")"
docker image inspect "$image" >/dev/null 2>&1 || docker pull -q "$image"
cases="$(docker run --rm --user 1000:1000 --group-add "$(stat -c %g /var/run/docker.sock)" \
  -v /tmp:/tmp -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$(command -v docker):/usr/local/bin/docker:ro" \
  -v "$here/image/spike:/opt/spike-now:ro" \
  -e PYTHONPATH=/opt/nimbus/lib -e HOME=/tmp -e PATH=/usr/local/bin:/usr/bin:/bin \
  --entrypoint python3.12 nimbus-spike /opt/spike-now/cases.py "$image")"
python3 - "$image" "$cases" > "$here/image/spike/expected.json.new" <<'PY'
import json, sys
print(json.dumps({"image": sys.argv[1], "cases": json.loads(sys.argv[2])}, indent=2, sort_keys=True))
PY
mv "$here/image/spike/expected.json.new" "$here/image/spike/expected.json"
