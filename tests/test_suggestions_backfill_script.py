"""Exercise the Bash launcher from outside the checkout with a fake Docker CLI."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from test_rebuild_script import shell_path


BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(not BASH, reason="Bash required to test the backfill launcher")


@pytest.fixture
def launch(tmp_path):
    root = tmp_path / "my deployment" / "makerspace-gamification"
    (root / "scripts").mkdir(parents=True)
    script = root / "scripts" / "suggestions-backfill.sh"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts" / script.name, script)
    # A Compose env file is data and must never be executed as shell code.
    (root / ".env").write_text("exit 23\n")
    stub = tmp_path / "docker-stub.sh"
    stub.write_text("""docker() {
    printf '%s\\n' "$PWD" "$@" > "$DOCKER_LOG"
    printf '%s\\n' '{"run_id":"example","queued":5}'
    return "$DOCKER_EXIT"
}
""", encoding="utf-8", newline="\n")
    log = tmp_path / "calls"

    def run(*args, code=0):
        env = dict(os.environ, BASH_ENV=shell_path(stub), DOCKER_LOG=shell_path(log), DOCKER_EXIT=str(code))
        result = subprocess.run([BASH, shell_path(script), *args], cwd=tmp_path, capture_output=True,
                                text=True, env=env, timeout=20)
        return result, log.read_text().splitlines() if log.exists() else [], shell_path(root)
    return run


@pytest.mark.parametrize("args", [[], ["--run-id", "retry-01"], ["--run-id=retry-01"]])
def test_backfill_launcher_finds_its_checkout_and_forwards_the_run_id(launch, args):
    result, call, root = launch(*args)
    assert result.returncode == 0, result.stderr
    assert call == [root, "compose", "--project-directory", root, "exec", "-T", "ledger-suggestions",
                    "ledger", "suggestions-backfill", *args]
    assert json.loads(result.stdout) == {"run_id": "example", "queued": 5}


@pytest.mark.parametrize("args,code", [(["--help"], 0), (["--run-id"], 2), (["--member", "x"], 2)])
def test_help_and_invalid_arguments_never_start_a_run(launch, args, code):
    result, call, _ = launch(*args)
    assert result.returncode == code and not call


def test_launcher_propagates_worker_failure(launch):
    result, _, _ = launch(code=19)
    assert result.returncode == 19
