#!/bin/sh
# Create .env from .env.example on first run, filling every __GENERATE__ with a
# fresh random value. Hex only, so values are safe inside connection URLs.
# Never overwrites an existing .env.
set -eu
cd "$(dirname "$0")/../.."
if [ -f .env ]; then
  exit 0
fi
umask 077
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    *__GENERATE__*)
      value=$(openssl rand -hex 24)
      printf '%s\n' "$(printf '%s' "$line" | sed "s/__GENERATE__/$value/")"
      ;;
    *) printf '%s\n' "$line" ;;
  esac
done < .env.example > .env
echo "Created .env with random local passwords (not committed)."
