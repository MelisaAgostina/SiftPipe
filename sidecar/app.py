import hmac
import os

from docker_ops import (
    compose_down_services,
    compose_recreate_service,
    compose_restart_service,
    compose_up_services,
    delete_host_file,
    truncate_host_file,
    wipe_host_dir,
)
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

app = FastAPI()


class SiftpipeResetRequest(BaseModel):
    confirm: str


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"required env var {name} is not set")
    return value


def _env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def require_shared_secret(x_sidecar_secret: str = Header(default="")) -> None:
    """
    Every route below runs a real `docker compose` command via the host's
    docker.sock - added after an automated security review flagged that
    none of them had any authentication at all, so anything able to reach
    this service's port on control-net (which siftpipe-api already can, by
    design) could trigger a reset. Read fresh per-request, not cached at
    import time, so a misconfigured deploy fails loudly on the very first
    request rather than only if the process happens to restart.
    hmac.compare_digest() - not `==` - so a wrong guess can't be narrowed
    down via response-time differences (a timing side-channel), the same
    reasoning blocks/auth.py's own password check already uses for the
    UI's login gate.
    """
    expected = _env("SIDECAR_SHARED_SECRET")
    if not hmac.compare_digest(x_sidecar_secret, expected):
        raise HTTPException(status_code=401, detail="missing or invalid X-Sidecar-Secret header")


@app.get("/health")
def health():
    # Deliberately unauthenticated: docker/sidecar/Dockerfile's own
    # HEALTHCHECK calls this with no header at all, from inside the
    # container - it must keep working regardless of the shared secret.
    return {"status": "ok"}


@app.post("/mattermost/reset", dependencies=[Depends(require_shared_secret)])
def mattermost_reset():
    repo_root = _env("SIDECAR_REPO_ROOT")
    compose_files = _env_list("MATTERMOST_COMPOSE_FILES")
    services = _env_list("MATTERMOST_COMPOSE_SERVICES")
    volume_dirs = _env_list("MATTERMOST_VOLUME_DIRS")

    compose_down_services(repo_root, compose_files, services)
    for path in volume_dirs:
        wipe_host_dir(path)
    compose_up_services(repo_root, compose_files, services)
    return {"status": "reset", "target": "mattermost"}


@app.post("/naviq/reset", dependencies=[Depends(require_shared_secret)])
def naviq_reset():
    repo_root = _env("SIDECAR_REPO_ROOT")
    db_path = _env("NAVIQ_DB_PATH")
    compose_files = _env_list("NAVIQ_COMPOSE_FILES")
    service = _env("NAVIQ_COMPOSE_SERVICE")

    delete_host_file(db_path)
    compose_restart_service(repo_root, compose_files, service)
    return {"status": "reset", "target": "naviq"}


@app.post("/juiceshop/reset", dependencies=[Depends(require_shared_secret)])
def juiceshop_reset():
    """
    Recreates the juiceshop container (--force-recreate, not restart - its
    state lives only in its own container layer, no bind-mounted volume by
    production-safety design, so a plain restart would keep stale state).
    --profile juiceshop is required: compose won't manage a profile-gated
    service without it. No volume wipe step at all, unlike mattermost/naviq
    - there is nothing bind-mounted to wipe.
    """
    repo_root = _env("SIDECAR_REPO_ROOT")
    compose_files = _env_list("JUICESHOP_COMPOSE_FILES")
    service = _env("JUICESHOP_COMPOSE_SERVICE")

    compose_recreate_service(repo_root, compose_files, service, profile="juiceshop")
    return {"status": "reset", "target": "juiceshop"}


@app.post("/siftpipe/reset-history", dependencies=[Depends(require_shared_secret)])
def siftpipe_reset_history(body: SiftpipeResetRequest):
    if body.confirm != "RESET":
        raise HTTPException(status_code=400, detail="confirm must be exactly 'RESET'")

    repo_root = _env("SIDECAR_REPO_ROOT")
    db_path = _env("SIFTPIPE_HISTORY_DB_PATH")
    compose_files = _env_list("SIFTPIPE_COMPOSE_FILES")
    service = _env("SIFTPIPE_COMPOSE_SERVICE")

    truncate_host_file(db_path)

    if os.environ.get("SIFTPIPE_RESET_ALSO_CLEAR_ARTIFACTS", "false").lower() == "true":
        wipe_host_dir(_env("SIFTPIPE_RESULTS_DIR"))
        wipe_host_dir(_env("SIFTPIPE_EVIDENCE_DIR"))

    compose_restart_service(repo_root, compose_files, service)
    return {"status": "reset", "target": "siftpipe-history"}
