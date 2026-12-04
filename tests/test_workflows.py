"""Guards on the production GitHub Actions workflows.

Manual dispatches must be dry runs unless publish=true: every step that
pushes to the website branch, or re-dispatches the workflow, has to carry the
publish guard, and self-chains must keep passing publish=true.
"""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
PUBLISHING = ["daily-crawler.yml", "backlog-processor.yml", "backfill-archive.yml"]
SELF_CHAINING = ["backlog-processor.yml", "backfill-archive.yml"]
GUARD = "github.event_name == 'schedule' || inputs.publish"


def _load(name):
    with open(WORKFLOWS / name) as fh:
        wf = yaml.safe_load(fh)
    # PyYAML (YAML 1.1) parses the bare `on:` key as boolean True.
    triggers = wf.get("on", wf.get(True))
    (job,) = wf["jobs"].values()
    return triggers, job["steps"]


def _touches_website(step):
    run = step.get("run", "")
    with_ = step.get("with") or {}
    return (
        with_.get("ref") == "website"
        or "website-deploy" in run
        or step.get("working-directory", "").endswith("website-deploy")
        or "git push" in run
        or "/dispatches" in run
        or "gh workflow run" in run
    )


@pytest.mark.parametrize("name", PUBLISHING)
def test_publish_input_is_boolean_default_false(name):
    triggers, _ = _load(name)
    publish = triggers["workflow_dispatch"]["inputs"]["publish"]
    assert publish["type"] == "boolean"
    assert publish["default"] is False


@pytest.mark.parametrize("name", PUBLISHING)
def test_every_publishing_step_is_guarded(name):
    _, steps = _load(name)
    guarded = [s for s in steps if _touches_website(s)]
    assert guarded, "expected publish steps"
    for step in guarded:
        assert step.get("if") == GUARD, f"{name}: step {step['name']!r} lacks publish guard"
    # Never the string-typed event payload: 'false' would be truthy.
    for step in steps:
        assert "github.event.inputs.publish" not in str(step.get("if", ""))


@pytest.mark.parametrize("name", SELF_CHAINING)
def test_self_chain_keeps_publishing(name):
    _, steps = _load(name)
    (dispatch,) = [s for s in steps if "/dispatches" in s.get("run", "")]
    assert '\\"publish\\": \\"true\\"' in dispatch["run"]


@pytest.mark.parametrize("name", PUBLISHING)
def test_publish_hygiene(name):
    _, steps = _load(name)
    runs = "\n".join(s.get("run", "") for s in steps)
    assert "pagefind@latest" not in runs
    assert "pagefind@1." in runs
    assert "touch website-deploy/docs/.nojekyll" in runs
    assert "rm -rf website-deploy/docs/pagefind" in runs
    assert "website-deploy/output" not in runs


def _dispatch_step(name):
    _, steps = _load(name)
    (dispatch,) = [s for s in steps if "/dispatches" in s.get("run", "")]
    return dispatch["run"]


@pytest.mark.parametrize("name", SELF_CHAINING)
def test_self_chain_yields_to_pending_daily_crawl(name):
    # One pending run per concurrency group: a chain link dispatched while a
    # daily crawl is waiting would cancel it.
    run = _dispatch_step(name)
    check = run.index("--workflow daily-crawler.yml")
    assert "website-publish" in (WORKFLOWS / "daily-crawler.yml").read_text()
    assert check < run.index("/dispatches")
    assert 'select(.status != "completed")' in run


def test_backlog_chain_stays_out_of_mst_workday():
    run = _dispatch_step("backlog-processor.yml")
    assert "date -u +%H" in run
    assert run.index("date -u +%H") < run.index("/dispatches")


def test_daily_crawler_ignore_health_input_defaults_off():
    triggers, steps = _load("daily-crawler.yml")
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["ignore_health"]["type"] == "boolean"
    assert inputs["ignore_health"]["default"] is False
    values = [s["env"]["CRAWLER_IGNORE_HEALTH"] for s in steps if "CRAWLER_IGNORE_HEALTH" in (s.get("env") or {})]
    # Scheduled runs have empty inputs -> 'false'.
    assert values == ["${{ inputs.ignore_health && 'true' || 'false' }}"]
