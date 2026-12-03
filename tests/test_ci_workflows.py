from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
RELEASE = (ROOT / ".github" / "workflows" / "release.yaml").read_text(encoding="utf-8")
SECURITY = (ROOT / ".github" / "workflows" / "security.yml").read_text(encoding="utf-8")
PRE_COMMIT = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
AGENT_INSTRUCTIONS = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
APT_MIRROR_SCRIPT = ROOT / ".github" / "scripts" / "prefer-ubuntu-archive.awk"


def test_ci_jobs_have_explicit_time_limits() -> None:
    jobs = re.split(r"^  [\w-]+:\n", CI.split("\njobs:\n", maxsplit=1)[1], flags=re.M)[
        1:
    ]
    assert jobs
    for job in jobs:
        assert re.search(r"^    timeout-minutes: [1-9]\d*$", job, re.M), (
            job.splitlines()[0]
        )


def test_ci_pins_actions_to_full_commit_shas() -> None:
    actions = re.findall(r"^\s*(?:-\s+)?uses:\s*(\S+)", CI, re.M)
    assert actions
    for action in actions:
        assert re.fullmatch(r"[^@]+@[a-f0-9]{40}", action), action


def test_ci_configures_apt_on_both_browser_jobs() -> None:
    assert CI.count("&configure-dashboard-apt") == 1
    assert CI.count("*configure-dashboard-apt") == 1
    assert (
        'mirrors=/etc/apt/apt-mirrors.txt\n          if [ -f "$mirrors" ]; then' in CI
    )
    assert 'sudo install -m 0644 "$candidate" "$mirrors"' in CI
    assert 'cat "$mirrors"' in CI
    assert "/etc/apt/apt.conf.d/99ci" in CI
    assert 'Acquire::Retries "3";' in CI
    assert 'Acquire::http::Timeout "20";' in CI
    assert 'Acquire::https::Timeout "20";' in CI


def test_ci_apt_mirror_priorities_handle_azure_and_other_layouts() -> None:
    awk = shutil.which("awk")
    if awk is None:
        pytest.skip("awk is required to exercise the GitHub runner mirror script")

    azure = "https://azure.archive.ubuntu.com/ubuntu\tpriority:17  "
    archive = "https://archive.ubuntu.com/ubuntu/\tpriority:21"
    security = "https://security.ubuntu.com/ubuntu/\tpriority:38"
    mirrors = f"# Ubuntu mirrors\n{azure}\n{archive}\n{security}\n"

    def rewrite(input_text: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - Run the checked-in mirror script.
            [awk, "-f", str(APT_MIRROR_SCRIPT)],
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )

    updated = rewrite(mirrors)
    assert updated.returncode == 0
    assert updated.stdout == (
        "# Ubuntu mirrors\n"
        "https://azure.archive.ubuntu.com/ubuntu\tpriority:2\n"
        "https://archive.ubuntu.com/ubuntu/\tpriority:1\n"
        "https://security.ubuntu.com/ubuntu/\tpriority:3\n"
    )

    aws = azure.replace("azure.archive", "us-west-2.ec2.archive")
    for other in (
        mirrors.replace(azure, aws),
        mirrors.replace(azure, azure + "\n" + azure),
    ):
        skipped = rewrite(other)
        assert skipped.returncode == 1
        assert skipped.stdout == ""


def test_ci_and_release_run_static_quality_gates_once_via_pre_commit() -> None:
    step_name = "Run file hygiene, Ruff format/check, and ty once via pre-commit"
    pre_commit_command = "uv run pre-commit run --all-files --show-diff-on-failure"
    duplicate_commands = (
        "uv run ruff format --check .",
        "uv run ruff check .",
        "uv run ty check",
    )

    for workflow in (CI, RELEASE):
        assert workflow.count(step_name) == 1
        assert workflow.count(pre_commit_command) == 1
        assert not any(command in workflow for command in duplicate_commands)

    assert PRE_COMMIT.count("- id: ruff-check") == 1
    assert PRE_COMMIT.count("- id: ruff-format") == 1
    assert PRE_COMMIT.count("- id: ty") == 1
    for reproducible_command in (
        "uv run pre-commit run --all-files",
        "uv run ruff format --check .",
        "uv run ruff check .",
        "uv run ty check",
    ):
        assert reproducible_command in AGENT_INSTRUCTIONS


def test_ci_keeps_compatibility_postgresql_build_and_minimal_smoke_coverage() -> None:
    assert "postgres:" in CI
    assert 'python-version: ["3.11", "3.12", "3.13", "3.14"]' in CI
    assert "minimum-server-stack:" in CI
    assert 'python-version: "3.11"' in CI
    assert "--python 3.11" in CI
    assert "fastapi==0.115.0" in CI
    assert CI.count("uv build") == 1
    assert CI.count("Smoke test the minimal wheel") == 1


def test_ci_builds_and_verifies_the_locked_typescript_workspace() -> None:
    job = CI.split("  typescript-workspace:\n", maxsplit=1)[1].split(
        "  quality:\n", maxsplit=1
    )[0]

    assert "persist-credentials: false" in job
    assert "actions/setup-node@820762786026740c76f36085b0efc47a31fe5020" in job
    assert "node-version-file: .node-version" in job
    assert "cache: npm" in job
    assert "npm ci" in job
    assert "npm run verify" in job
    assert "npm audit --audit-level=high" in job


def test_ci_builds_and_tests_the_persistent_dashboard_in_a_browser() -> None:
    job = CI.split("  persistent-dashboard:\n", maxsplit=1)[1].split(
        "  quality:\n", maxsplit=1
    )[0]

    assert "persist-credentials: false" in job
    assert "actions/setup-node@820762786026740c76f36085b0efc47a31fe5020" in job
    assert "node-version-file: .node-version" in job
    assert 'NEXT_TELEMETRY_DISABLED: "1"' in job
    assert "npm ci" in job
    assert "      - &configure-dashboard-apt\n" in job
    assert job.count("playwright install --with-deps chromium") == 1
    assert (
        "- name: Install the pinned Chromium browser\n"
        "        timeout-minutes: 5\n"
        "        run: npx --no playwright install --with-deps chromium --only-shell\n"
    ) in job
    assert "npm run build:web:source" in job
    assert "python3 tools/build_web_runtime.py --check" in job
    assert "npx playwright test -c apps/web/playwright.config.ts" in job


def test_ci_opens_generated_dashboards_in_an_offline_browser() -> None:
    job = CI.split("  offline-dashboard:\n", maxsplit=1)[1].split(
        "  compatibility:\n", maxsplit=1
    )[0]

    assert "persist-credentials: false" in job
    assert "uv sync --locked --all-groups --all-extras" in job
    assert "      - *configure-dashboard-apt\n" in job
    assert job.count("playwright install --with-deps chromium") == 1
    install = "uv run --no-sync playwright install --with-deps chromium --only-shell"
    assert (
        "- name: Install the pinned Chromium browser\n"
        "        timeout-minutes: 5\n"
        f"        run: {install}\n"
    ) in job
    assert 'CLI_CONSUMPTION_BROWSER_GATE: "1"' in job
    assert "uv run pytest tests/test_offline_dashboard.py" in job


def test_release_keeps_tests_build_and_minimal_wheel_smoke_test() -> None:
    assert RELEASE.count("uv run pytest --cov --cov-report=term-missing") == 1
    assert RELEASE.count("uv build") == 1
    assert RELEASE.count("Smoke test the minimal wheel") == 1
    assert "Upload distributions" in RELEASE
    assert "Publish distributions to PyPI" in RELEASE


def test_release_publishes_built_distributions_on_github_after_pypi() -> None:
    publish = RELEASE.index("  publish:\n")
    github_release = RELEASE.index("  github-release:\n")
    assert publish < github_release

    job = RELEASE[github_release:]
    assert "needs: [detect-version, build, tag, publish]" in job
    assert "contents: write" in job
    assert "actions/download-artifact@" in job
    assert "GH_REPO: ${{ github.repository }}" in job
    assert 'gh release create "${tag}" --draft --verify-tag' in job
    assert "wheels=(dist/*.whl)" in job
    assert "sdists=(dist/*.tar.gz)" in job
    assert '[[ "${#wheels[@]}" -ne 1 || "${#sdists[@]}" -ne 1 ]]' in job
    assert 'artifacts=("${wheels[@]}" "${sdists[@]}")' in job
    assert 'gh release upload "${tag}" "${artifact}"' in job
    assert '[[ "${actual_assets}" != "${expected_assets}" ]]' in job
    assert 'gh release edit "${tag}" --draft=false --latest --verify-tag' in job


def test_security_audits_locked_dependencies_without_the_editable_project() -> None:
    step = SECURITY.split(
        "      - name: Audit installed locked dependencies\n", maxsplit=1
    )[1].split("      - name:", maxsplit=1)[0]
    run_script = step.split("        run: |\n", maxsplit=1)[1]
    commands: list[str] = []
    command = ""
    for line in run_script.splitlines():
        part = line.strip()
        command = f"{command} {part}".strip()
        if part.endswith("\\"):
            command = command[:-1].rstrip()
        else:
            commands.append(command)
            command = ""

    assert commands == [
        "uv export --locked --all-extras --all-groups --no-emit-project "
        '--no-hashes --output-file "${RUNNER_TEMP}/locked-requirements.txt"',
        "uv run pip-audit --strict "
        '--requirement "${RUNNER_TEMP}/locked-requirements.txt"',
    ]
