#!/usr/bin/env bash
set -euo pipefail

SIFTPIPE_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export SIFTPIPE_REPO_ROOT
export NAVIQ_SRC_PATH="${NAVIQ_SRC_PATH:-$SIFTPIPE_REPO_ROOT/naviq-src/naviq}"

# mattermost/docker-compose.yml must stay first: Compose resolves every relative path against it.
COMPOSE_FILES=(-f "$SIFTPIPE_REPO_ROOT/mattermost/docker-compose.yml" -f "$SIFTPIPE_REPO_ROOT/docker-compose.yml" -f "$SIFTPIPE_REPO_ROOT/docker-compose.override.yml")
# Explicit --env-file overrides Compose's implicit .env, so both are listed (later wins).
ENV_FILES=(--env-file "$SIFTPIPE_REPO_ROOT/mattermost/.env" --env-file "$SIFTPIPE_REPO_ROOT/.env")
PROJECT=(-p siftpipe)

# juiceshop is compose-profile-gated (docker-compose.yml): --profile juiceshop
# only gets passed when .env's JUICESHOP_ENABLED is exactly "true", so a
# deploy that forgets to set it never even creates the container - same
# "hidden unless enabled" guarantee JUICESHOP_ENABLED gives at the Python/UI
# layer (blocks/targets.py). Read directly from .env (not sourced into this
# shell) since Compose's own --env-file above only reaches the containers,
# not this script's own conditionals.
PROFILE_ARGS=()
if [ "$(grep -E '^JUICESHOP_ENABLED=' "$SIFTPIPE_REPO_ROOT/.env" 2>/dev/null | tail -1 | cut -d= -f2)" = "true" ]; then
  PROFILE_ARGS=(--profile juiceshop)
fi

compose() {
  docker compose "${PROJECT[@]}" "${ENV_FILES[@]}" "${COMPOSE_FILES[@]}" "${PROFILE_ARGS[@]}" "$@"
}

sidecar_post() {
  # Reads SIDECAR_SHARED_SECRET from the sidecar container's OWN environment
  # (set by docker-compose.yml's sidecar service, same as every other var
  # that service already reads) - the request runs inside that container
  # (`compose exec`), so it needs the secret the sidecar itself expects on
  # every route now (sidecar/app.py::require_shared_secret), added after an
  # automated security review flagged those routes as unauthenticated.
  compose exec -T sidecar python -c "
import os, urllib.request
req = urllib.request.Request(
    'http://localhost:8080$1',
    method='POST',
    headers={'X-Sidecar-Secret': os.environ['SIDECAR_SHARED_SECRET']},
)
print(urllib.request.urlopen(req, timeout=120).read())
"
}

preflight() {
  [ -f "$SIFTPIPE_REPO_ROOT/.env" ] || { echo "Missing $SIFTPIPE_REPO_ROOT/.env" >&2; exit 1; }
  [ -d "$NAVIQ_SRC_PATH" ] || { echo "NAVIQ_SRC_PATH is not a directory: $NAVIQ_SRC_PATH" >&2; exit 1; }
}

cmd="${1:-}"
shift || true

case "$cmd" in
  up)
    preflight
    compose up -d --build
    ;;
  down)
    compose down
    ;;
  config|ps|exec|logs)
    # Thin passthroughs (used by the CI docker-smoke job and useful for local
    # debugging) - kept as an explicit whitelist rather than forwarding any
    # unrecognized "$cmd", so a typo still hits the usage error below instead
    # of a confusing raw docker-compose one. "logs" no longer hardcodes -f
    # (follow) as of the CI docker-smoke job - CI needs `logs` to actually
    # exit so it can dump output on failure; pass -f yourself for the old
    # follow behavior, same as plain `docker compose logs -f`.
    compose "$cmd" "$@"
    ;;
  reset)
    target="${1:-}"
    case "$target" in
      mattermost)
        sidecar_post /mattermost/reset
        ;;
      naviq)
        sidecar_post /naviq/reset
        ;;
      juiceshop)
        sidecar_post /juiceshop/reset
        ;;
      history)
        if [ "${2:-}" != "RESET" ]; then
          echo "This permanently deletes SiftPipe's run history. Re-run as: $0 reset history RESET" >&2
          exit 1
        fi
        compose exec -T sidecar python -c "
import json, os, urllib.request
req = urllib.request.Request(
    'http://localhost:8080/siftpipe/reset-history',
    data=json.dumps({'confirm': 'RESET'}).encode(),
    headers={
        'Content-Type': 'application/json',
        'X-Sidecar-Secret': os.environ['SIDECAR_SHARED_SECRET'],
    },
    method='POST',
)
print(urllib.request.urlopen(req, timeout=120).read())
"
        ;;
      *)
        echo "Usage: $0 reset {mattermost|naviq|juiceshop|history RESET}" >&2
        exit 1
        ;;
    esac
    ;;
  *)
    echo "Usage: $0 {up|down|logs|reset|config|ps|exec}" >&2
    exit 1
    ;;
esac
