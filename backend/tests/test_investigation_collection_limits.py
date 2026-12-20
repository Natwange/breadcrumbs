"""Characterization of investigation limits that this step did not change.

Silent collector skips are no longer current behavior. Unavailable collectors
are recorded by the transparency tests. These tests still lock the planner,
GitHub client, and Sentry extraction limits that later steps will address.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.services.integrations.github_client import GithubClient
from app.services.integrations.github_collector import GithubCollector
from app.services.investigation_engine.collector_registry import CollectorRegistry
from app.services.investigation_engine.investigation_planner import InvestigationPlanner
from app.services.investigation_engine.knowledge_context_builder import InvestigationContext
from app.services.sentry_diagnostics import extract_sentry_diagnostics


def test_planner_skips_render_when_service_name_is_unknown():
    context = InvestigationContext(affected_service=None)
    plan = InvestigationPlanner().create_plan(context)
    collectors = [step["collector"] for step in plan["steps"]]
    assert "github_collector" in collectors
    assert "render_collector" not in collectors
    assert plan["affected_service"] is None
    exclusions = plan.get("exclusions") or []
    assert any(
        item.get("collector") == "render_collector"
        and item.get("reason") == "Unresolved target service"
        for item in exclusions
    )


def test_render_step_is_not_planned_from_a_hardcoded_service_name():
    context = InvestigationContext(affected_service="focusflow-server")
    plan = InvestigationPlanner().create_plan(context)
    render_steps = [step for step in plan["steps"] if step["collector"] == "render_collector"]
    assert render_steps == []
    assert all(step.get("target_service") != "render" for step in plan["steps"])


def test_alert_context_does_not_carry_release_or_frames():
    context = InvestigationContext(affected_service="focusflow-server")

    class _Alert:
        title = "TypeError"

    alert_context = CollectorRegistry(settings=_empty_settings()).build_alert_context(
        context, [_Alert()]
    )
    assert alert_context["release"] is None
    assert alert_context["github_repo"] is None
    assert alert_context["github_repo_authorized"] is False
    assert "stack" not in alert_context


def test_github_collector_returns_nothing_without_a_repository_mapping():
    collector = GithubCollector(_disabled_github(), default_repo="")
    now = datetime.now(tz=timezone.utc)
    alert_context = {"release": "2d0559c308ae06e064ae59fa6c6334115014336c"}
    assert collector.skip_reason("focusflow-server", alert_context) == "Missing repository mapping"
    items = collector.collect(
        "focusflow-server",
        now,
        now,
        alert_context,
    )
    assert items == []
    assert not hasattr(GithubClient, "get_file")
    assert not hasattr(GithubClient, "get_commit")


def test_sentry_extraction_drops_surrounding_lines_and_request_body():
    body = {
        "data": {
            "event": {
                "release": "2d0559c308ae06e064ae59fa6c6334115014336c",
                "exception": {
                    "values": [
                        {
                            "type": "TypeError",
                            "value": "Cannot read properties of undefined (reading 'includes')",
                            "stacktrace": {
                                "frames": [
                                    {
                                        "filename": "server/src/lib/taskQueries.js",
                                        "function": "normalizePriority",
                                        "lineno": 61,
                                        "in_app": True,
                                        "pre_context": ["const key = priority;"],
                                        "context_line": "if (!allowed.includes(key)) {",
                                        "post_context": ["}"],
                                    }
                                ]
                            },
                        }
                    ]
                },
                "request": {
                    "method": "POST",
                    "url": "https://focusflow-server-y490.onrender.com/tasks",
                    "data": {"priority": "urgent"},
                },
            }
        }
    }
    extracted = extract_sentry_diagnostics(body)
    frame = extracted["exception_chain"][0]["frames"][0]
    assert frame["context_line"] == "if (!allowed.includes(key)) {"
    assert "pre_context" not in frame
    assert "post_context" not in frame
    assert extracted["request"] == {
        "method": "POST",
        "url": "https://focusflow-server-y490.onrender.com/tasks",
    }
    assert "suspect" not in extracted
    text = extracted["diagnostic_text"]
    assert "const key = priority" not in text
    assert "urgent" not in text


def _empty_settings():
    from app.core.config import Settings

    return Settings(
        database_url="sqlite://",
        github_token="",
        github_default_repo="",
        render_api_key="",
    )


def _disabled_github():
    client = GithubClient(_empty_settings())
    assert client.enabled is False
    return client
