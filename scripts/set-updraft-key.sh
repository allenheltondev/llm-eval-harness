#!/usr/bin/env bash
#
# Sets (or rotates) a stack's Updraft API key (#105) without the key ever being
# on a command line: it is read from stdin -- typed at a hidden prompt, or
# piped -- written to a 0600 temp file as {"apiKey": "..."}, and handed to
# `aws secretsmanager put-secret-value` as `--secret-string file://...`. So it
# is in no process's arguments, no `make -n` output and no shell history.
# The app's Settings screen does the same from a browser.
#
# Usage: scripts/set-updraft-key.sh STACK_NAME   (honours DEPLOY_REGION)
#        printf '%s' "$KEY" | scripts/set-updraft-key.sh STACK_NAME

set -euo pipefail

stack="${1:?usage: set-updraft-key.sh STACK_NAME}"
region_args=()
if [ -n "${DEPLOY_REGION:-}" ]; then region_args=(--region "$DEPLOY_REGION"); fi

secret=$(aws cloudformation describe-stacks --stack-name "$stack" "${region_args[@]}" \
  --query "Stacks[0].Outputs[?OutputKey=='UpdraftApiKeySecretArn'].OutputValue" \
  --output text)
if [ -z "$secret" ] || [ "$secret" = "None" ]; then
  echo "set-updraft-key: stack '$stack' has no UpdraftApiKeySecretArn output (is the server deployed?)" >&2
  exit 1
fi

if [ -t 0 ]; then
  printf 'Updraft API key (input hidden): ' >&2
  IFS= read -rs key
  printf '\n' >&2
else
  IFS= read -r key || true
fi

# The format Nimbus accepts (nimbus.agentjobs.updraft.KEY_PATTERN): also what makes
# the JSON below safe to write without escaping. The value is never echoed.
if ! [[ "$key" =~ ^[A-Za-z0-9_.~+/=-]{16,512}$ ]]; then
  echo "set-updraft-key: that is not an Updraft API key (16-512 letters, digits or _.~+/=-)" >&2
  exit 2
fi

umask 077
file=$(mktemp)
trap 'rm -f "$file"' EXIT
printf '{"apiKey":"%s"}' "$key" > "$file"
unset key

aws secretsmanager put-secret-value --secret-id "$secret" "${region_args[@]}" \
  --secret-string "file://$file" > /dev/null
echo "set-updraft-key: the key is set on $stack; servers use it within a minute"
