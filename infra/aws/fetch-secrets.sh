#!/bin/sh
# Production boot step (SPEC §9.5): pull secrets from AWS Secrets Manager into
# /run/citecheck/secrets.env for `docker compose --env-file`. /run is a tmpfs on Ubuntu,
# so the file lives in memory only and disappears on reboot. Root-only permissions.
# Requires: awscli v2, jq. Uses the EC2 instance role; no keys on the host.
set -eu

REGION="${AWS_REGION:-eu-west-2}"
OUT_DIR=/run/citecheck
OUT="$OUT_DIR/secrets.env"

umask 077
mkdir -p "$OUT_DIR"
chmod 700 "$OUT_DIR"
tmp=$(mktemp "$OUT_DIR/.secrets.XXXXXX")
trap 'rm -f "$tmp"' EXIT

secret_json() {
  aws secretsmanager get-secret-value --region "$REGION" --secret-id "$1" \
    --query SecretString --output text
}

# citecheck/prod/app holds every KEY=value the compose files need (see README step 6).
secret_json citecheck/prod/app | jq -r 'to_entries[] | "\(.key)=\(.value)"' > "$tmp"

# Non-secret settings that live on the host, not in Git.
if [ -f /etc/citecheck/settings.env ]; then
  cat /etc/citecheck/settings.env >> "$tmp"
fi

chmod 600 "$tmp"
mv "$tmp" "$OUT"
trap - EXIT
echo "secrets written to $OUT"
