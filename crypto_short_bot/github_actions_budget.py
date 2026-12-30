from __future__ import annotations

import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


DEFAULT_BUDGET_USD = 9.0
LINUX_SLIM_USD_PER_MINUTE = 0.002
JOB_TIMEOUT_MINUTES = 8
GITHUB_API_VERSION = "2026-03-10"


def _request_json(
    url: str,
    token: str,
    *,
    method: str = "GET",
) -> tuple[dict[str, Any], int]:
    request = urllib.request.Request(
        url,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": "crypto-short-bot-research-budget-guard",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        body = response.read()
        return (json.loads(body) if body else {}), response.status


def _rolling_window_start(now: datetime) -> str:
    return (now.astimezone(timezone.utc) - timedelta(days=31)).isoformat().replace(
        "+00:00", "Z"
    )


def _run_minutes(
    runs: list[dict[str, Any]],
    *,
    now: datetime,
    current_run_id: str | None,
) -> int:
    total = 0
    current_time = now.astimezone(timezone.utc)
    for run in runs:
        if current_run_id and str(run.get("id")) == current_run_id:
            continue
        started = run.get("run_started_at")
        if not started:
            if run.get("status") in {"queued", "waiting", "pending"}:
                total += JOB_TIMEOUT_MINUTES
            continue
        try:
            start = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
            end_value = run.get("updated_at") if run.get("status") == "completed" else None
            end = (
                datetime.fromisoformat(str(end_value).replace("Z", "+00:00"))
                if end_value
                else current_time
            )
        except ValueError:
            total += JOB_TIMEOUT_MINUTES
            continue
        duration = max(0.0, (end - start).total_seconds())
        total += max(1, math.ceil(duration / 60.0))
    return total


def _list_month_runs(
    *,
    api_url: str,
    repository: str,
    token: str,
    now: datetime,
) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode(
        {"created": f">={_rolling_window_start(now)}", "per_page": 100}
    )
    base = f"{api_url.rstrip('/')}/repos/{repository}/actions/runs"
    runs: list[dict[str, Any]] = []
    page = 1
    while True:
        payload, _ = _request_json(
            f"{base}?{query}&page={page}",
            token,
        )
        batch = payload.get("workflow_runs", [])
        if not isinstance(batch, list):
            raise RuntimeError("GitHub Actions API returned an invalid runs list")
        runs.extend(batch)
        if len(batch) < 100:
            return runs
        page += 1


def _workflow_id(
    *,
    api_url: str,
    repository: str,
    token: str,
    workflow_file: str,
) -> str:
    payload, _ = _request_json(
        f"{api_url.rstrip('/')}/repos/{repository}/actions/workflows?per_page=100",
        token,
    )
    for workflow in payload.get("workflows", []):
        if str(workflow.get("path", "")).endswith(workflow_file):
            return str(workflow["id"])
    raise RuntimeError(f"workflow {workflow_file} is not registered in this repository")


def _write_output(value: str) -> None:
    output_path = os.getenv("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as output_file:
            output_file.write(f"continue={value}\n")


def _write_summary(text: str) -> None:
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary_file:
            summary_file.write(text.rstrip() + "\n")


def check_budget(
    *,
    repository: str,
    token: str,
    api_url: str,
    budget_usd: float,
    now: datetime,
    current_run_id: str | None,
    workflow_file: str = "research-collection.yml",
    request_json=_request_json,
    list_runs=_list_month_runs,
    find_workflow_id=_workflow_id,
) -> dict[str, Any]:
    runs = list_runs(
        api_url=api_url,
        repository=repository,
        token=token,
        now=now,
    )
    spent_minutes = _run_minutes(
        runs,
        now=now,
        current_run_id=current_run_id,
    )
    budget_minutes = int(budget_usd / LINUX_SLIM_USD_PER_MINUTE)
    continue_collection = spent_minutes + JOB_TIMEOUT_MINUTES < budget_minutes
    workflow_id = None
    disabled = False
    if not continue_collection:
        workflow_id = find_workflow_id(
            api_url=api_url,
            repository=repository,
            token=token,
            workflow_file=workflow_file,
        )
        _, status = request_json(
            f"{api_url.rstrip('/')}/repos/{repository}/actions/workflows/"
            f"{workflow_id}/disable",
            token,
            method="PUT",
        )
        if status != 204:
            raise RuntimeError("GitHub did not confirm disabling the research workflow")
        disabled = True
    return {
        "continue": continue_collection,
        "spent_minutes": spent_minutes,
        "budget_minutes": budget_minutes,
        "budget_usd": budget_usd,
        "disabled": disabled,
        "workflow_id": workflow_id,
    }


def main() -> None:
    repository = os.getenv("GITHUB_REPOSITORY")
    token = os.getenv("GITHUB_TOKEN")
    api_url = os.getenv("GITHUB_API_URL", "https://api.github.com")
    if not repository or not token:
        print("::error::The GitHub repository and token context are required.")
        _write_output("false")
        sys.exit(1)
    try:
        budget_usd = float(
            os.getenv("ACTIONS_RESEARCH_MONTHLY_BUDGET_USD", DEFAULT_BUDGET_USD)
        )
        if not math.isfinite(budget_usd) or budget_usd <= 0:
            raise ValueError
    except ValueError:
        print("::error::ACTIONS_RESEARCH_MONTHLY_BUDGET_USD must be positive.")
        _write_output("false")
        sys.exit(1)

    try:
        result = check_budget(
            repository=repository,
            token=token,
            api_url=api_url,
            budget_usd=budget_usd,
            now=datetime.now(timezone.utc),
            current_run_id=os.getenv("GITHUB_RUN_ID"),
        )
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        print(f"::error::Usage guard failed closed: {type(exc).__name__}: {exc}")
        _write_output("false")
        _write_summary(
            "## GitHub Actions budget guard\n\n"
            "Collection skipped because usage could not be verified. "
            "Check the Actions API permissions and run logs."
        )
        sys.exit(1)

    _write_output("true" if result["continue"] else "false")
    if result["continue"]:
        _write_summary(
            "## GitHub Actions budget guard\n\n"
            f"- Repository usage estimate: {result['spent_minutes']} Linux-slim "
            f"minutes in the rolling 31-day window.\n"
            f"- Stop threshold: ${result['budget_usd']:.2f} "
            f"({result['budget_minutes']} estimated minutes).\n"
            f"- Reserved for the current job: {JOB_TIMEOUT_MINUTES} minutes.\n"
        )
        print(
            f"Research collection allowed; estimated usage "
            f"{result['spent_minutes']}/{result['budget_minutes']} minutes."
        )
    else:
        _write_summary(
            "## GitHub Actions budget guard\n\n"
            f"Collection **stopped** at an estimated {result['spent_minutes']} "
            f"runner minutes against the ${result['budget_usd']:.2f} repository "
            f"budget. This workflow was disabled automatically; review usage "
            "before manually re-enabling it."
        )
        print(
            "::warning::Research workflow disabled before reaching its configured "
            "monthly repository budget."
        )


if __name__ == "__main__":
    main()
