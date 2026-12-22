#!/usr/bin/env bash
#
# The MicroVM spike of issue #150 (README.md). From AWS CloudShell:
#
#   ./spike.sh            create the stack, build the image, run it once, print the result
#   ./spike.sh run        run the built image again
#   ./spike.sh clean      delete everything the spike made
#   ./spike.sh context DIR  only write the image's build context (for a local docker build)
#
# AWS_REGION (us-east-1), IMAGE_ARCH (X86_64 or ARM_64), IMAGE_MEMORY_MIB (2048),
# BASE_IMAGE_VERSION (Lambda's latest) and GRADING_IMAGE can be set in the environment.

set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
export AWS_REGION="${AWS_REGION:-us-east-1}" AWS_PAGER=""
export AWS_DEFAULT_REGION="$AWS_REGION"
name=nimbus-validator-spike
arch="${IMAGE_ARCH:-X86_64}"
memory="${IMAGE_MEMORY_MIB:-2048}"
grading_image="${GRADING_IMAGE:-$(cat "$here/grading-image")}"

say() { printf '==> %s\n' "$*" >&2; }
die() { printf 'spike: %s\n' "$*" >&2; exit 1; }
case "$arch" in X86_64|ARM_64) ;; *) die "IMAGE_ARCH must be X86_64 or ARM_64" ;; esac
case "$memory" in ''|*[!0-9]*) die "IMAGE_MEMORY_MIB must be a number" ;; esac
case "$grading_image" in *[!A-Za-z0-9._/:@-]*|'') die "GRADING_IMAGE is not an image name" ;; esac

work=""
microvm=""
finish() {
  if [ -n "$microvm" ]; then
    aws lambda-microvms terminate-microvm --microvm-identifier "$microvm" >/dev/null 2>&1 \
      || say "could not stop $microvm; its 30 minute limit will"
  fi
  if [ -n "$work" ]; then rm -rf "$work"; fi
}
trap finish EXIT

context() {
  mkdir -p "$1/server"
  cp -R "$here/image/." "$1/"
  cp "$root/server/pyproject.toml" "$root/server/uv.lock" "$root/server/README.md" "$1/server/"
  cp -R "$root/server/nimbus" "$1/server/nimbus"
  find "$1" -name __pycache__ -type d -prune -exec rm -rf {} +
}

output() {
  aws cloudformation describe-stacks --stack-name "$name" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

build() {
  aws lambda-microvms run-microvm --generate-cli-skeleton >/dev/null 2>&1 \
    || die "this AWS CLI has no lambda-microvms commands; update it (aws --version)"
  say "stack $name in $AWS_REGION"
  aws cloudformation deploy --stack-name "$name" --template-file "$here/template.yaml" \
    --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
    --parameter-overrides "ImageName=$name" >&2

  local bucket key version state="" waited=0 base_version=""
  bucket="$(output Bucket)"
  key="image/$(date -u +%Y%m%dT%H%M%SZ).zip"
  work="$(mktemp -d)"
  context "$work/context"
  (cd "$work/context" && zip -q -r "$work/context.zip" .)
  aws s3 cp "$work/context.zip" "s3://$bucket/$key" --only-show-errors

  if [ -n "${BASE_IMAGE_VERSION:-}" ]; then
    base_version="\"baseImageVersion\": \"$BASE_IMAGE_VERSION\","
  fi
  local partition
  partition="$(output BuildRoleArn | cut -d: -f2)"
  local common
  common=$(cat <<JSON
  "baseImageArn": "arn:$partition:lambda:$AWS_REGION:aws:microvm-image:al2023-1",
  $base_version
  "buildRoleArn": "$(output BuildRoleArn)",
  "codeArtifact": { "uri": "s3://$bucket/$key" },
  "description": "Nimbus validator spike",
  "cpuConfigurations": [ { "architecture": "$arch" } ],
  "resources": [ { "minimumMemoryInMiB": $memory } ],
  "logging": { "cloudWatch": { "logGroup": "$(output LogGroup)" } },
  "additionalOsCapabilities": [ "ALL" ],
  "hooks": {
    "port": 9000,
    "microvmImageHooks": { "ready": "ENABLED", "readyTimeoutInSeconds": 300 },
    "microvmHooks": { "run": "ENABLED", "runTimeoutInSeconds": 60 }
  }
JSON
)
  if aws lambda-microvms get-microvm-image --image-identifier "$name" >/dev/null 2>"$work/error"; then
    printf '{ "imageIdentifier": "%s", %s }' "$name" "$common" > "$work/request.json"
    version="$(aws lambda-microvms update-microvm-image --cli-input-json "file://$work/request.json" \
      --query imageVersion --output text)"
  elif grep -q ResourceNotFound "$work/error"; then
    printf '{ "name": "%s", %s }' "$name" "$common" > "$work/request.json"
    version="$(aws lambda-microvms create-microvm-image --cli-input-json "file://$work/request.json" \
      --query imageVersion --output text)"
  else
    cat "$work/error" >&2
    die "could not look the image up"
  fi
  say "building image version $version ($arch)"
  while [ "$state" != SUCCESSFUL ]; do
    [ "$waited" -lt 2400 ] || die "the image is still ${state:-building} after 40 minutes"
    sleep 15
    waited=$((waited + 15))
    state="$(aws lambda-microvms get-microvm-image-version --image-identifier "$name" \
      --image-version "$version" --query state --output text 2>/dev/null || echo UNKNOWN)"
    if [ "$state" = FAILED ]; then
      aws lambda-microvms get-microvm-image-version --image-identifier "$name" \
        --image-version "$version" --query stateReason --output text >&2 || true
      die "the image did not build; its log: aws logs tail /aws/lambda-microvms/$name --since 1h"
    fi
  done
  say "built in about ${waited}s"
}

run() {
  local role partition account group stream started line="" state waited=0
  role="$(output ExecutionRoleArn)"
  partition="$(echo "$role" | cut -d: -f2)"
  account="$(echo "$role" | cut -d: -f5)"
  group="$(output LogGroup)"
  stream="run/$(date -u +%Y%m%dT%H%M%SZ)"
  [ -n "$work" ] || work="$(mktemp -d)"
  local connector="arn:$partition:lambda:$AWS_REGION:aws:network-connector:aws-network-connector"
  cat > "$work/run.json" <<JSON
{
  "imageIdentifier": "arn:$partition:lambda:$AWS_REGION:$account:microvm-image:$name",
  "executionRoleArn": "$role",
  "ingressNetworkConnectors": [ "$connector:NO_INGRESS" ],
  "egressNetworkConnectors": [ "$connector:INTERNET_EGRESS" ],
  "maximumDurationInSeconds": 1800,
  "idlePolicy": { "maxIdleDurationSeconds": 1800, "suspendedDurationSeconds": 0, "autoResumeEnabled": false },
  "logging": { "cloudWatch": { "logGroup": "$group", "logStream": "$stream" } },
  "runHookPayload": "{\"image\": \"$grading_image\"}"
}
JSON
  started="$(date +%s)"
  microvm="$(aws lambda-microvms run-microvm --cli-input-json "file://$work/run.json" \
    --query microvmId --output text)"
  say "microVM $microvm (log stream $stream)"
  while [ -z "$line" ]; do
    [ "$waited" -lt 1800 ] || die "no result after 30 minutes; see the log stream"
    sleep 10
    waited=$((waited + 10))
    # The state first: one that ended may still have reported.
    state="$(aws lambda-microvms get-microvm --microvm-identifier "$microvm" --query state \
      --output text 2>/dev/null || echo UNKNOWN)"
    line="$(aws logs filter-log-events --log-group-name "$group" --log-stream-names "$stream" \
      --filter-pattern '"SPIKE RESULT"' --query 'events[].message | [0]' --output text 2>/dev/null || true)"
    case "$line" in None|'') line="" ;; esac
    if [ -z "$line" ] && [ "$state" = TERMINATED ]; then
      microvm=""
      die "the microVM ended without a result: aws logs tail $group --log-stream-names $stream --since 1h"
    fi
  done
  say "result after $(($(date +%s) - started))s"
  printf '%s\n' "${line#*SPIKE RESULT }" | python3 -m json.tool
  case "$line" in *'SPIKE RESULT {"ok": true,'*) say "PASSED" ;; *) die "FAILED: see \"failed\" above" ;; esac
}

clean() {
  local bucket
  aws lambda-microvms delete-microvm-image --image-identifier "$name" >/dev/null \
    || say "the MicroVM image was not deleted (none, or still in use: try again in a minute)"
  bucket="$(output Bucket 2>/dev/null || true)"
  if [ -n "$bucket" ] && [ "$bucket" != None ]; then
    aws s3 rm "s3://$bucket" --recursive --only-show-errors
  fi
  aws cloudformation delete-stack --stack-name "$name"
  aws cloudformation wait stack-delete-complete --stack-name "$name"
  say "deleted"
}

case "${1:-all}" in
  all) build; run ;;
  build) build ;;
  run) run ;;
  clean) clean ;;
  context) context "${2:?usage: spike.sh context DIR}" ;;
  *) sed -n '3,13p' "$0"; exit 2 ;;
esac
