import os
import subprocess


def _compose_base_cmd(compose_files: list[str], profile: str | None = None) -> list[str]:
    cmd = ["docker", "compose"]
    for f in compose_files:
        cmd += ["-f", f]
    if profile:
        cmd += ["--profile", profile]
    return cmd


def compose_down_services(repo_root: str, compose_files: list[str], services: list[str]) -> None:
    cmd = _compose_base_cmd(compose_files) + ["rm", "-f", "-s", "-v"] + services
    subprocess.run(cmd, cwd=repo_root, check=True, capture_output=True, text=True)


def compose_up_services(repo_root: str, compose_files: list[str], services: list[str]) -> None:
    cmd = _compose_base_cmd(compose_files) + ["up", "-d"] + services
    subprocess.run(cmd, cwd=repo_root, check=True, capture_output=True, text=True)


def compose_restart_service(repo_root: str, compose_files: list[str], service: str) -> None:
    cmd = _compose_base_cmd(compose_files) + ["restart", service]
    subprocess.run(cmd, cwd=repo_root, check=True, capture_output=True, text=True)


def compose_recreate_service(
    repo_root: str, compose_files: list[str], service: str, profile: str | None = None
) -> None:
    """
    Unlike compose_restart_service() (same container, same writable layer -
    fine for naviq, which keeps its state in a bind-mounted db.sqlite3
    outside that layer), this is for a service whose state lives ONLY in
    its own container layer (Juice Shop: no bind-mounted data volume, by
    production-safety design) - restarting it would leave old state in
    place; `--force-recreate` discards the container and starts a fresh one
    from the image. `profile` is required for a compose-profile-gated
    service (e.g. "juiceshop") - without --profile <name>, compose doesn't
    manage that service at all, profiled-out by default.
    """
    cmd = _compose_base_cmd(compose_files, profile=profile) + ["up", "-d", "--force-recreate", service]
    subprocess.run(cmd, cwd=repo_root, check=True, capture_output=True, text=True)


def wipe_host_dir(host_path: str) -> None:
    cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{host_path}:/target",
        "alpine:3.20",
        "sh",
        "-c",
        "rm -rf /target/* /target/..?* /target/.[!.]* 2>/dev/null; true",
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def truncate_host_file(host_path: str) -> None:
    # For files bind-mounted directly into a container: deleting the source would make the
    # container's next start fail (mount source gone), so empty it in place instead. Fails if
    # missing rather than creating a root-owned file the app's UID couldn't write.
    parent_dir = os.path.dirname(host_path)
    filename = os.path.basename(host_path)
    cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{parent_dir}:/target",
        "alpine:3.20",
        "sh",
        "-c",
        f"test -f /target/{filename} && : > /target/{filename}",
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def delete_host_file(host_path: str) -> None:
    # Bind-mounting the file itself and rm-ing that exact path fails with
    # EBUSY (can't unlink an active mount point) — mount the parent dir
    # instead and delete by basename.
    parent_dir = os.path.dirname(host_path)
    filename = os.path.basename(host_path)
    cmd = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{parent_dir}:/target",
        "alpine:3.20",
        "sh",
        "-c",
        f"rm -f /target/{filename}",
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
