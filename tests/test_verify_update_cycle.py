"""The guards and the verdict of `packaging/verify_update_cycle.py`.

The cycle itself needs two built archives and a machine nobody is using, so it runs in
`release.yml`. What is tested here is what would hurt if it were wrong: that it cannot
start beside somebody's app, and that it cannot call a failed update a success.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from swe_mux.config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "verify_update_cycle", REPO_ROOT / "packaging" / "verify_update_cycle.py"
)
assert _spec and _spec.loader
cycle = importlib.util.module_from_spec(_spec)
sys.modules["verify_update_cycle"] = cycle
_spec.loader.exec_module(cycle)


def test_it_refuses_a_machine_that_did_not_opt_in_or_runs_the_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    allowed = {cycle.ALLOW_VARIABLE: "1"}
    assert "throwaway runner" in cycle.refusal({}, [])
    assert "already running" in cycle.refusal(allowed, [(42, "swe-mux.exe")])
    assert cycle.refusal(allowed, []) == ""

    monkeypatch.delenv(cycle.ALLOW_VARIABLE, raising=False)
    monkeypatch.setattr(cycle, "run_cycle", lambda *_: pytest.fail("it started anyway"))
    argv = ["--old", "a.zip", "--new", "b.zip", "--work", str(tmp_path)]
    assert cycle.main(argv) == 2
    assert "REFUSED" in capsys.readouterr().err


def test_only_a_recorded_success_serving_the_new_version_passes() -> None:
    good = {"outcome": "succeeded"}
    assert cycle.problems(0, good, "0.5.1", "0.5.1") == []
    assert cycle.problems(1, good, "0.5.1", "0.5.1")
    assert cycle.problems(0, {}, "0.5.1", "0.5.1")
    assert cycle.problems(0, {"outcome": "rolled_back"}, "0.5.0", "0.5.1")
    assert cycle.problems(0, good, "0.5.0", "0.5.1")
    assert cycle.problems(0, good, "", "0.5.1")


def test_its_config_names_a_preset_and_stays_off_the_default_ports(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(cycle.config_text(tmp_path), encoding="utf-8")
    config = load_config(path)
    assert config.keymap_preset == "swemux"
    assert (config.port, config.terminal_gateway_port) == (8811, 8812)
    assert not config.tailnet_enabled and not config.reconcile_external_history


def test_nothing_is_published_before_an_installed_copy_has_updated() -> None:
    text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "packaging/verify_update_cycle.py" in text
    for job in ("publish-testpypi", "publish-pypi"):
        assert f"  {job}:\n    needs: [build, build-desktop]\n" in text
    # A condition here would skip the test on the rehearsal, and skip what waits for it.
    assert "  build-desktop:\n    runs-on: windows-latest\n" in text
