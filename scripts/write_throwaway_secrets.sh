#!/usr/bin/env bash
# Writes the secret files a throwaway test stack mounts into DIRECTORY, creating
# it, and prints the Compose variables that name them, one NAME=VALUE per line.
# Every value is fixed and test-only. The caller removes the directory, and reads
# the output into a variable before using it, so a failure here ends the caller.
# Usage: secrets_env="$(scripts/write_throwaway_secrets.sh DIRECTORY)"

set -euo pipefail

[[ $# -eq 1 ]] || { echo "usage: $0 DIRECTORY" >&2; exit 2; }
directory="$1"

mkdir -p "$directory"
echo e2e-ci-postgres-password > "$directory/postgres-password"
echo e2e-ci-session-secret-do-not-reuse-anywhere-else > "$directory/session-secret"
echo e2e-ci-internal-token > "$directory/internal-token"
echo e2e-ci-monitoring-token > "$directory/monitoring-token"
echo e2e-ci-client-secret > "$directory/keycloak-client-secret"
echo e2e-ci-gateway-key > "$directory/gateway-key"
echo e2e-ci-redis-app-password > "$directory/redis-app-password"
echo e2e-ci-redis-gpu-worker-password > "$directory/redis-gpu-worker-password"

# The users file Redis loads: each user of users.acl with its password, and no anonymous user.
# A password is read into a variable first, so a user without one ends the script.
while read -r rule; do
    read -r _ user _ <<<"$rule"
    password="$(<"$directory/redis-$user-password")"
    echo "$rule >$password"
done < "$(dirname "${BASH_SOURCE[0]}")/../docker/redis/users.acl" > "$directory/redis-users.acl"
echo "user default off" >> "$directory/redis-users.acl"

echo "SONGMAKER_SECRETS_DIR=$directory"
echo "KEYCLOAK_CLIENT_SECRET_FILE=$directory/keycloak-client-secret"
echo "GATEWAY_KEY_FILE=$directory/gateway-key"
