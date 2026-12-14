"""Exercise CI overlay selection with a local receiver and no hosted workflow."""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

WRAPPER = Path(__file__).resolve().parents[2] / "scripts" / "github-ci-run"


@pytest.fixture
def overlay_repo(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    receiver = tmp_path / "receiver.git"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for alias, name in [("gsed", "sed"), ("ggrep", "grep")]:
        tool = shutil.which(alias) or shutil.which(name)
        if not tool:
            pytest.skip(f"CI wrapper requires {alias} or {name}")
        (bin_dir / alias).symlink_to(tool)
        (bin_dir / name).symlink_to(tool)
    for tool in (
        "bash",
        "git",
        "uname",
        "true",
        "tr",
        "mktemp",
        "rm",
        "mkdir",
        "env",
        "dirname",
    ):
        executable = shutil.which(tool)
        if not executable:
            pytest.skip(f"CI wrapper requires {tool}")
        (bin_dir / tool).symlink_to(executable)

    def executable(name, body):
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return path

    executable("gtimeout", 'shift; exec "$@"')
    # Exercise the uv path without fetching packages. JSON workflow fixtures
    # are valid YAML and need only the safe_load interface here.
    (tmp_path / "yaml.py").write_text("from json import loads as safe_load\n")
    executable("python3", "exit 1")
    executable(
        "uv",
        "test \"$*\" = 'run --quiet --no-project --with pyyaml python3 -' || exit 2\n"
        f"exec {shlex.quote(sys.executable)} -",
    )

    # Keep workstation startup files and host credentials out of the fixture.
    env = {
        "PATH": str(bin_dir),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PYTHONPATH": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "file",
        "GITHUB_CI_REMOTE": "origin",
    }

    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=checkout, env=env, text=True
        ).strip()

    git("init", "--bare", str(receiver))
    git("init", "-b", "main")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "user.name", "Fixture")
    git("remote", "add", "origin", str(receiver))
    script = checkout / "scripts/github-ci-run"
    script.parent.mkdir()
    shutil.copy2(WRAPPER, script)
    workflow = checkout / ".github/workflows/linux-ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: original\n")
    workflow.with_name("any-push.yml").write_text('{"on":{"push":null}}\n')
    workflow.with_name("release.yml").write_text(
        '{"on":{"push":{"branches":["sudo-main"],"tags":["v*-sudo.*"]}}}\n'
    )
    git("add", ".")
    git("commit", "-m", "original workflow")
    target = git("rev-parse", "HEAD")
    git("branch", "ci/base", target)
    return git, receiver, bin_dir, env, script, workflow, target


@pytest.mark.parametrize(
    ("relationship", "expected_workflow"),
    [("behind", "remote"), ("ahead", "local"), ("diverged", "local")],
)
def test_overlay_pins_the_selected_base(
    overlay_repo, tmp_path, relationship, expected_workflow
):
    git, receiver, _, env, script, workflow, target = overlay_repo
    workflow.write_text("name: remote\n")
    git("commit", "-am", "remote workflow")
    git("push", "origin", "HEAD:refs/heads/ci/base")
    git("fetch", "origin", "ci/base")
    if relationship != "behind":
        start = "HEAD" if relationship == "ahead" else target
        git("switch", "-c", "local-workflow", start)
        workflow.write_text("name: local\n")
        git("commit", "-am", "local workflow")
        git("branch", "-f", "ci/base", "HEAD")
    local_base = git("rev-parse", "ci/base")

    result = subprocess.run(
        ["bash", script, "--no-wait", target],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    branch = f"ci/run/{target}-{target[:8]}"
    ref = f"refs/heads/{branch}"
    receiver_git = ("--git-dir", str(receiver))
    overlay = git(*receiver_git, "rev-parse", ref)
    assert (
        f"overlay {overlay} for {target} -> origin {branch}"
        in result.stdout.splitlines()
    )
    assert git(*receiver_git, "rev-parse", f"{overlay}^") == target
    assert git(*receiver_git, "show", f"{overlay}:.ci-target-sha") == target
    assert (
        git(*receiver_git, "show", f"{overlay}:.github/workflows/linux-ci.yml")
        == f"name: {expected_workflow}"
    )
    assert git(
        *receiver_git, "ls-tree", "-r", "--name-only", overlay, ".github"
    ).splitlines() == [
        ".github/workflows/linux-ci.yml",
        ".github/workflows/release.yml",
    ]
    assert git("rev-parse", "ci/base") == local_base


def test_overlay_refuses_to_push_without_a_working_timeout(overlay_repo, tmp_path):
    git, receiver, bin_dir, env, script, _, target = overlay_repo
    (bin_dir / "gtimeout").write_text("#!/bin/sh\nexit 1\n")
    result = subprocess.run(
        ["bash", script, "--no-wait", target],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2
    assert "a working timeout or gtimeout is required" in result.stderr
    assert not git("--git-dir", str(receiver), "for-each-ref", "refs/heads/ci/run")
