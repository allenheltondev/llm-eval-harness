#!/usr/bin/env bash
#
# Sets (or rotates) the GitHub token a stack's bench validator reads the grading
# remote with (validate_bench; docs/agent-jobs.md), the way set-updraft-key.sh sets
# the Updraft key: from stdin, through a 0600 file, never on a command line.
#
# Use a fine-grained token with read-only Contents on exactly two repositories: the
# grading repository and the benchmark repository.
#
# Usage: scripts/set-grading-credential.sh STACK_NAME   (honours DEPLOY_REGION)
#        printf '%s' "$TOKEN" | scripts/set-grading-credential.sh STACK_NAME

set -euo pipefail

stack="${1:?usage: set-grading-credential.sh STACK_NAME}"
region_args=()
if [ -n "${DEPLOY_REGION:-}" ]; then region_args=(--region "$DEPLOY_REGION"); fi

secret=$(aws cloudformation describe-stacks --stack-name "$stack" "${region_args[@]}" \
  --query "Stacks[0].Outputs[?OutputKey=='GradingCredentialSecretArn'].OutputValue" \
  --output text)
if [ -z "$secret" ] || [ "$secret" = "None" ]; then
  echo "set-grading-credential: stack '$stack' has no GradingCredentialSecretArn output (is the server deployed?)" >&2
  exit 1
fi

if [ -t 0 ]; then
  printf 'GitHub token (input hidden): ' >&2
  IFS= read -rs key
  printf '\n' >&2
else
  IFS= read -r key || true
fi

# What the validator accepts (nimbus.worker.bench_validator.TOKEN): also what makes the
# JSON below safe to write without escaping. The value is never echoed.
if ! [[ "$key" =~ ^[A-Za-z0-9_.-]{20,1000}$ ]]; then
  echo "set-grading-credential: that is not a GitHub token (20-1000 letters, digits or _.-)" >&2
  exit 2
fi

umask 077
file=$(mktemp)
trap 'rm -f "$file"' EXIT
printf '{"token":"%s"}' "$key" > "$file"
unset key

aws secretsmanager put-secret-value --secret-id "$secret" "${region_args[@]}" \
  --secret-string "file://$file" > /dev/null
echo "set-grading-credential: the token is set on $stack; the next validation uses it"
