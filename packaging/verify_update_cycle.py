"""Install one release, update it to another, and require a healthy app at the end.

The in-app update is the one thing every installed copy does with a release, and
nothing executed it before publishing one. From 0.2.4 to 0.5.0 the updater crashed on
startup for anyone who had chosen a keyboard preset, and every gate was green: the unit
tests run from a source tree, and the bundle smoke test ran against an empty config.
This runs the real thing: the published archive as the installed copy, and the archive
about to be published as the update, handed over the way the daemon hands it over
(`update_install.prepare_applier`, `redeploy_launch.spawn_applier`).

**It must never run beside an app somebody is using.** The swap stops every
`swe-mux.exe` on the machine by image name, whichever install it belongs to. So it
refuses without `SWE_MUX_UPDATE_CYCLE=1`, which only `release.yml` sets, and refuses
anyway when such a process is already running.

    uv run python packaging/verify_update_cycle.py --old <zip> --new <zip> --work <dir>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from swe_mux import bundle_apply  # noqa: E402
from swe_mux.bundle_archive import ARCHIVE_ROOTS, extract_roots  # noqa: E402
from swe_mux.config import load_config  # noqa: E402
from swe_mux.keymaps import DEFAULT_PRESET  # noqa: E402
from swe_mux.redeploy_launch import claim_redeploy_lock, spawn_applier  # noqa: E402
from swe_mux.update_install import prepare_applier  # noqa: E402

ALLOW_VARIABLE = "SWE_MUX_UPDATE_CYCLE"
START_SECONDS = 240.0
UPDATE_SECONDS = 900.0
#: Not the defaults, so a mistake in the guards cannot reach a real daemon's port.
PORT = 8811
GATEWAY_PORT = 8812


def refusal(environment: dict[str, str], running: list[tuple[int, str]]) -> str:
    """Why this may not run here, or an empty string."""
    if environment.get(ALLOW_VARIABLE) != "1":
        return (
            f"{ALLOW_VARIABLE}=1 is not set. The update stops every swe-mux on this machine, "
            "so this runs only on a throwaway runner."
        )
    if running:
        return f"swe-mux is already running here (pid {running[0][0]}), and this would stop it."
    return ""


def config_text(data_dir: Path) -> str:
    """A config that names a keymap preset, which is the one that broke."""
    return (
        f'data_dir = "{data_dir.as_posix()}"\n'
        f"port = {PORT}\n"
        f"terminal_gateway_port = {GATEWAY_PORT}\n"
        f'keymap_preset = "{DEFAULT_PRESET}"\n'
        "tailnet_enabled = false\n"
        "reconcile_external_history = false\n"
        "update_check_enabled = false\n"
    )


def problems(exit_code: int, result: dict[str, Any], served: str, wanted: str) -> list[str]:
    """Everything wrong with how the update ended. Empty means it shipped."""
    found = []
    if exit_code != 0:
        found.append(f"the updater exited {exit_code}")
    if result.get("outcome") != bundle_apply.OUTCOME_SUCCEEDED:
        found.append(
            f"it recorded {result.get('outcome', 'no outcome')!r}: {result.get('detail', '')}"
        )
    if served != wanted:
        found.append(f"the app serves {served or 'nothing'}, not {wanted}")
    return found


def print_log(path: Path, lines: int) -> None:
    print(f"--- {path.name}", flush=True)
    if path.is_file():
        tail = path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
        # The runner's console is cp1252, and a log line must not end the run.
        print("\n".join(tail).encode("ascii", "replace").decode("ascii"), flush=True)


def archive_version(archive: Path) -> str:
    with zipfile.ZipFile(archive) as bundle:
        return str(json.loads(bundle.read("swe-mux/bundle.json"))["version"])


def run_cycle(old: Path, new: Path, work: Path) -> list[str]:
    data_dir, install_root = work / "data", work / "install"
    data_dir.mkdir(parents=True)
    install_root.mkdir()
    # The relaunch passes no config path, so the app has to find this one by itself.
    os.environ["MUX_DATA_DIR"] = str(data_dir)
    config_path = data_dir / "config.toml"
    config_path.write_text(config_text(data_dir), encoding="utf-8")
    config = load_config(config_path)
    layout = bundle_apply.Layout(install_root)
    before, wanted = archive_version(old), archive_version(new)

    extract_roots(old, install_root, ARCHIVE_ROOTS)
    print(f"installed {before} from {old.name}", flush=True)
    try:
        launched = bundle_apply.launch_app(config, layout, hidden=True)
        started = bundle_apply.wait_healthy(config, START_SECONDS, process=launched)
        if started is None or started.get("version") != before:
            print_log(data_dir / "desktop-daemon.log", 60)
            return [f"{before} did not start, so there was nothing to update"]
        print(f"{before} is running; updating it to {wanted} with {new.name}", flush=True)

        applier = prepare_applier(new, data_dir / "updates" / "applier-cycle", layout)
        if applier is None:
            return [f"{new.name} carries no updater"]
        log_path = data_dir / "redeploy.log"
        process = spawn_applier(
            config,
            applier=applier,
            archive=new,
            sha256=hashlib.sha256(new.read_bytes()).hexdigest(),
            install_root=install_root,
            mode=bundle_apply.MODE_SWAP,
            lock_path=claim_redeploy_lock(config),
            log_path=log_path,
        )
        try:
            exit_code = process.wait(timeout=UPDATE_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=30)
            exit_code = -1
        print_log(log_path, 80)
        try:
            result = json.loads((data_dir / "redeploy-result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = {}
        served = str((bundle_apply.health(config, timeout=5.0) or {}).get("version", ""))
        found = problems(exit_code, result, served, wanted)
        if found:
            print_log(data_dir / "desktop-daemon.log", 60)
        return found
    finally:
        bundle_apply.stop_everything(config)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--old", type=Path, required=True, help="the published archive to install")
    parser.add_argument("--new", type=Path, required=True, help="the archive to update it with")
    parser.add_argument("--work", type=Path, required=True, help="an empty directory to work in")
    args = parser.parse_args(argv)
    why = refusal(dict(os.environ), bundle_apply.processes_by_image(bundle_apply.APP_IMAGE_NAMES))
    if why:
        print(f"REFUSED: {why}", file=sys.stderr)
        return 2
    found = run_cycle(args.old.resolve(), args.new.resolve(), args.work.resolve())
    for problem in found:
        print(f"FAIL: {problem}", file=sys.stderr)
    if not found:
        print("the update installed and the new version is healthy")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
