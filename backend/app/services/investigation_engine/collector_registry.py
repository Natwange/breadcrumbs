"""Evidence collectors for investigations.

Only real GitHub/Render collectors are registered when backend credentials are
present. There are no hardcoded fake evidence collectors — missing credentials
mean that collector is simply unavailable and the plan step is skipped.
"""

from __future__ import annotations

from app.core.config import Settings, get_settings
from app.services.integrations.collector_interface import Collector
from app.services.integrations.github_client import GithubClient
from app.services.integrations.github_collector import GithubCollector
from app.services.integrations.render_client import RenderClient
from app.services.integrations.render_collector import RenderCollector
from app.services.investigation_engine.context_resolver import RESOLUTION_RESOLVED
from app.services.investigation_engine.knowledge_context_builder import InvestigationContext

GITHUB_COLLECTOR = "github_collector"
RENDER_COLLECTOR = "render_collector"


class CollectorRegistry:
    def __init__(self, settings: Settings | None = None) -> None:
        settings = settings or get_settings()
        self._by_name: dict[str, Collector] = {}
        self._github_credentials = bool(settings.github_token)
        self._render_credentials = bool(settings.render_api_key)

        github_client = GithubClient(settings)
        if github_client.enabled:
            self._by_name[GITHUB_COLLECTOR] = GithubCollector(
                github_client, default_repo=settings.github_default_repo
            )

        render_client = RenderClient(settings)
        if render_client.enabled:
            self._by_name[RENDER_COLLECTOR] = RenderCollector(render_client)

    def register(self, name: str, collector: Collector) -> None:
        """Override a collector by logical name (used in tests/wiring)."""
        self._by_name[name] = collector

    def get(self, name: str) -> Collector | None:
        return self._by_name.get(name)

    def unavailable_reason(self, name: str) -> str:
        """Explain why a planned collector cannot be attempted.

        Returns a stable reason only when the cause is known. Credential
        values are never included.
        """
        if self.get(name) is not None:
            return ""
        if name == GITHUB_COLLECTOR and not self._github_credentials:
            return "Missing integration credentials"
        if name == RENDER_COLLECTOR and not self._render_credentials:
            return "Missing integration credentials"
        if name not in {GITHUB_COLLECTOR, RENDER_COLLECTOR}:
            return "Unsupported collector"
        return "Integration disabled"

    def names(self) -> list[str]:
        return list(self._by_name.keys())

    def build_alert_context(
        self, context: InvestigationContext, alerts: list
    ) -> dict:
        resolution = context.resolution or {}
        repository = resolution.get("repository") or {}
        provider_service = resolution.get("provider_service") or {}
        provider_value = provider_service.get("value") if isinstance(provider_service.get("value"), dict) else {}
        repo_authorized = repository.get("status") == RESOLUTION_RESOLVED and bool(repository.get("value"))
        provider_authorized = (
            provider_service.get("status") == RESOLUTION_RESOLVED and bool(provider_value)
        )
        return {
            "affected_service": context.affected_service,
            "direct_dependencies": context.direct_dependencies,
            "alert_titles": [a.title for a in alerts],
            "external_providers": context.external_providers,
            "github_repo": repository.get("value") if repo_authorized else None,
            "github_repo_authorized": repo_authorized,
            "repository_status": repository.get("status"),
            "render_service_id": provider_value.get("id") if provider_authorized else None,
            "render_service_name": provider_value.get("name") if provider_authorized else None,
            "release": (resolution.get("release") or {}).get("value"),
            "collection_window": resolution.get("collection_window"),
        }
