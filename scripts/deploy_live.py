"""Deploy a tested release to an explicitly configured existing live stack."""

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid


def load_target(root):
    root = root.resolve()
    target = json.loads((root / "target.json").read_text())
    for key in ("project", "database", "volume"):
        value = target[key]
        if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value):
            raise ValueError(f"Invalid deployment target: {key}")
    # This VPS was originally provisioned with the demo database name, but
    # its live project and volume contain the complete real SME registry.
    # Permit the collision only for that explicitly acknowledged exact tuple.
    legacy_live = (target.get("allow_legacy_demo_database") is True
                   and (target["project"], target["database"], target["volume"]) ==
                   ("factscope-live", "factscope_demo", "factscope-live_pgdata"))
    if (target["database"].endswith("_demo") and not legacy_live) or target["project"] == "factscope-public":
        raise ValueError("Production deployment must not target the demo stack")
    for key in ("env_file", "tender_input_dir", "msp_data_dir"):
        path = Path(target[key])
        if not path.is_absolute():
            raise ValueError(f"Deployment target requires an absolute path: {key}")
        path = path.resolve()
        if path.is_relative_to(root / "releases"):
            raise ValueError(f"Persistent path must be outside releases: {key}")
        if not (path.is_file() if key == "env_file" else path.is_dir()):
            raise ValueError(f"Missing persistent path: {key}")
        target[key] = str(path)
    if Path(target["env_file"]).stat().st_mode & 0o077:
        raise ValueError("Production env file must not be readable by group or others")
    if type(target["proxy"]) is not bool:
        raise ValueError("Explicitly configure whether this stack owns Caddy")
    return target


def deploy(release):
    release = release.resolve()
    root = Path.home() / "factscope-live"
    if release.parent != (root / "releases").resolve() or not re.fullmatch(r"[0-9a-f]{40}", release.name):
        raise ValueError("Invalid production release directory")
    target = load_target(root)
    with (root / "deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = root / "current"
        if current.exists() and not current.is_symlink():
            raise ValueError("Production current path must be a symlink")
        previous = current.resolve(strict=True) if current.is_symlink() else None
        if previous and (previous.parent != release.parent or not re.fullmatch(r"[a-f0-9]{40}", previous.name)):
            raise ValueError("Invalid previous release directory")
        backups = root / "backups"
        backups.mkdir(mode=0o700, exist_ok=True)
        release_backups = release / "backups"
        if not release_backups.exists() and not release_backups.is_symlink():
            release_backups.symlink_to(backups, target_is_directory=True)
        if release_backups.resolve() != backups.resolve():
            raise ValueError("Unexpected release backup location")
        env = os.environ.copy()
        env.update(COMPOSE_PROJECT_NAME=target["project"], POSTGRES_DB=target["database"],
                   TENDER_INPUT_DIR=target["tender_input_dir"], MSP_DATA_DIR=target["msp_data_dir"],
                   FACTSCOPE_DEMO_DATA="0")
        command = [sys.executable, str(release / "scripts/live_stack.py"),
                   "--env-file", target["env_file"], "--project", target["project"],
                   "--database", target["database"], "--volume", target["volume"],
                   "--release", release.name]
        if previous:
            command.extend(("--previous-release", str(previous)))
        if target["proxy"]:
            command.append("--proxy")
        subprocess.run(command, cwd=release, env=env, check=True)
        temporary = root / f".current-{uuid.uuid4().hex}"
        temporary.symlink_to(release, target_is_directory=True)
        temporary.replace(current)
        print(f"Production release: {release.name}")


if __name__ == "__main__":
    try:
        deploy(Path(__file__).resolve().parents[1])
    except (ValueError, KeyError, TypeError, OSError, subprocess.CalledProcessError):
        print("Production deployment stopped. Verify the target, logs and backups. Never remove the database volume.",
              file=sys.stderr)
        sys.exit(1)
