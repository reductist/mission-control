"""Minimal HTTP server and browser shell for Mission Control."""

from __future__ import annotations

import argparse
import html
import json
import re
import secrets
from collections.abc import Iterable
from dataclasses import asdict
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import unquote, urlsplit

from mission_control import __version__
from mission_control.agenda import (
    AgendaContribution,
    SourceRef,
    agenda_to_list,
    aggregate_agenda,
    project_core_tasks,
    validate_agenda_attribution,
    validate_agenda_capabilities,
)
from mission_control.attribution import AttributionCatalog
from mission_control.annotations import (
    AnnotationCommandHandler,
    AnnotationLifecycleCommandHandler,
    AnnotationRepository,
)
from mission_control.application_config import (
    ApplicationConfigError,
    load_application_config,
    prepare_application_plugins,
)
from mission_control.commands import (
    CommandContext,
    CommandContractError,
    CommandRouter,
    CommandStatus,
    CommandTargetState,
    CoreTaskCommandOwner,
    EntityTypeCommandOwner,
    StateOnlyCommandOwner,
    outcome_to_dict,
    parse_command,
)
from mission_control.closed_items import (
    ClosedItemsContribution,
    aggregate_closed_items,
    closed_items_to_list,
    project_core_closed_items,
    validate_closed_items_capabilities,
)
from mission_control.contacts import ContactRepository, StaleContactRevisionError
from mission_control.database import Database
from mission_control.entity_details import (
    compose_entity_detail,
    entity_detail_to_dict,
    validate_entity_detail_capabilities,
)
from mission_control.migrations import MigrationRunner
from mission_control.plugin_runtime import PluginJobSupervisor
from mission_control.plugin_lifecycle import (
    PreparedPlugin,
    activate_agenda_plugins_isolated,
    require_agenda_plugins,
)
from mission_control.plugins import (
    Capability,
    EntityCapability,
    PluginId,
    StandardEntityCapability,
    entity_type_registration,
)
from mission_control.tasks import (
    CLOSED_TASK_STATES,
    TASK_STATES,
    StaleTaskRevisionError,
    Task,
    TaskRepository,
    UnfinishedChildrenError,
)
from mission_control.task_metadata import TASK_TAG_CATALOG, validate_task_request
from mission_control.sync_metrics import prometheus_sync_metrics, read_sync_metrics

MAX_REQUEST_BYTES = 64 * 1024
_TASK_PATH = re.compile(r"^/api/tasks/([^/]+)$")
_CONTACT_PATH = re.compile(r"^/api/contacts/([^/]+)$")
_ENTITY_PATH = re.compile(r"^/api/entities/([^/]+)/([^/]+)/([^/]+)$")
_STATIC_ASSETS = {
    "/app.webmanifest": (
        "app.webmanifest",
        "application/manifest+json; charset=utf-8",
    ),
    "/assets/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/assets/icon-192.png": ("icon-192.png", "image/png"),
    "/assets/icon-512.png": ("icon-512.png", "image/png"),
    "/assets/icon-maskable-192.png": ("icon-maskable-192.png", "image/png"),
    "/assets/icon-maskable-512.png": ("icon-maskable-512.png", "image/png"),
    "/assets/styles.css": ("styles.css", "text/css; charset=utf-8"),
}
_DEMO_TASKS = (
    (
        "Compare two home purchase scenarios",
        "Capture the trade-offs that matter before discussing individual listings.",
        "in-progress",
    ),
)


def _entity_detail_command_state(
    provider: object, target: SourceRef
) -> CommandTargetState | None:
    """Project plugin detail state for commands implemented by core."""

    project = getattr(provider, "entity_detail")
    detail = project(target)
    if detail is None or detail.revision is None:
        return None
    return CommandTargetState(detail.revision, detail.affordances)


class ApiError(Exception):
    """An expected client-facing HTTP error."""

    def __init__(self, status: HTTPStatus, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


class MissionControlApplication:
    """Application shell shared by the HTTP adapter and tests."""

    def __init__(
        self,
        database: Database,
        *,
        demo: bool = False,
        write_token: str | None = None,
        agenda_contributions: Iterable[AgendaContribution] = (),
        builtin_plugins: Iterable[PreparedPlugin] = (),
        plugin_failures: Mapping[str, tuple[str, str]] | None = None,
        attribution_catalog: AttributionCatalog | None = None,
        sync_metrics_path: Path | None = None,
    ) -> None:
        MigrationRunner(database).apply()
        self.repository = TaskRepository(database)
        self.contact_repository = ContactRepository(database)
        self.annotation_repository = AnnotationRepository(database)
        self.demo = demo
        self.sync_metrics_path = sync_metrics_path
        self.write_token = write_token or secrets.token_urlsafe(24)
        self.agenda_contributions = tuple(agenda_contributions)
        self.attribution_catalog = attribution_catalog or AttributionCatalog()
        for contribution in self.agenda_contributions:
            validate_agenda_attribution(contribution, self.attribution_catalog)
        self.builtin_plugins = tuple(builtin_plugins)
        self.plugin_activations = activate_agenda_plugins_isolated(
            database, self.builtin_plugins
        )
        self.active_plugins = tuple(
            (activation.plugin, activation.provider)
            for activation in self.plugin_activations
            if activation.provider is not None
        )
        self.failed_plugin_activations = {
            activation.plugin.registration.plugin_id.value: activation.failure
            for activation in self.plugin_activations
            if activation.failure is not None
        }
        self.initial_plugin_failures = dict(plugin_failures or {})
        self.agenda_providers = tuple(provider for _, provider in self.active_plugins)
        self.registrations = {
            plugin.registration.plugin_id.value: plugin.registration
            for plugin in self.builtin_plugins
        }
        self.entity_detail_providers = {
            provider.plugin_id.value: provider
            for plugin, provider in self.active_plugins
            if Capability.ENTITY_DETAILS in plugin.registration.capabilities
        }
        command_owners = {
            "core": EntityTypeCommandOwner(
                {
                    "task": CoreTaskCommandOwner(self.repository),
                    "annotation": AnnotationLifecycleCommandHandler(
                        self.annotation_repository
                    ),
                }
            )
        }
        command_owners.update(
            {
                provider.plugin_id.value: provider.command_owner
                for provider in self.agenda_providers
                if provider.command_owner is not None
            }
        )
        for plugin_id, provider in self.entity_detail_providers.items():
            if plugin_id in command_owners:
                continue
            command_owners[plugin_id] = StateOnlyCommandOwner(
                lambda target, provider=provider: _entity_detail_command_state(
                    provider, target
                )
            )
        self.command_router = CommandRouter(
            command_owners,
            registrations=self.registrations,
            capability_handlers={
                "entity.annotate": AnnotationCommandHandler(self.annotation_repository)
            },
            entity_type_capabilities={
                ("core", "annotation"): (
                    EntityCapability(StandardEntityCapability.LIFECYCLE_DISMISS.value),
                    EntityCapability(StandardEntityCapability.LIFECYCLE_REOPEN.value),
                )
            },
        )
        self._last_agenda_contributions: dict[str, AgendaContribution] = {}
        self._last_closed_contributions: dict[str, ClosedItemsContribution] = {}
        self._provider_runtime_failures: dict[
            str, dict[str, tuple[str, str]]
        ] = {}
        jobs = []
        for plugin, provider in self.active_plugins:
            if Capability.JOBS not in plugin.registration.capabilities:
                continue
            plugin_id = plugin.registration.plugin_id.value
            try:
                jobs.extend(provider.jobs())
            except Exception:
                self._set_provider_failure(
                    plugin_id,
                    "jobs",
                    "jobs-read-failed",
                    "Provider jobs could not be initialized safely.",
                )
        self.job_supervisor = PluginJobSupervisor(jobs)
        self._demo_fixture = _load_demo_fixture() if demo else None
        if demo:
            _seed_demo_tasks(self.repository)

    def start(self) -> None:
        """Start provider jobs only after every plugin has initialized."""

        self.job_supervisor.start()

    def stop(self) -> None:
        """Stop provider jobs before the application is discarded."""

        self.job_supervisor.stop()
        for provider in reversed(self.agenda_providers):
            stop = getattr(provider, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    # Shutdown is best-effort and must continue for other providers.
                    continue

    def health(self) -> dict[str, object]:
        plugins = self._plugin_health()
        degraded = any(item["state"] in {"degraded", "failed"} for item in plugins)
        return {
            "status": "degraded" if degraded else "ok",
            "version": __version__,
            "plugins": plugins,
        }

    def dashboard(self) -> dict[str, object]:
        tasks = self.repository.list()
        active = [task for task in tasks if task.state not in CLOSED_TASK_STATES]
        generated_at = datetime.now(UTC)
        builtin_contributions = self._agenda_contributions(generated_at)

        closed_contributions = [
            project_core_closed_items(tasks, generated_at=generated_at)
        ]
        for plugin, provider in self.active_plugins:
            if Capability.CLOSED_ITEMS not in plugin.registration.capabilities:
                continue
            project_closed = getattr(provider, "closed_items", None)
            if not callable(project_closed):
                continue
            plugin_id = plugin.registration.plugin_id.value
            try:
                contribution = project_closed(generated_at=generated_at)
                validate_closed_items_capabilities(plugin.registration, contribution)
            except Exception:
                self._set_provider_failure(
                    plugin_id,
                    "closed-items",
                    "closed-items-read-failed",
                    "Provider history failed; the last available view was retained.",
                )
                if plugin_id in self._last_closed_contributions:
                    closed_contributions.append(
                        self._last_closed_contributions[plugin_id]
                    )
            else:
                self._clear_provider_failure(plugin_id, "closed-items")
                self._last_closed_contributions[plugin_id] = contribution
                closed_contributions.append(contribution)
        closed_items = aggregate_closed_items(closed_contributions)

        agenda = aggregate_agenda(
            (
                project_core_tasks(tasks, generated_at=generated_at),
                *self.agenda_contributions,
                *builtin_contributions,
            )
        )
        return {
            "version": __version__,
            "generated_at": generated_at.isoformat(),
            "mode": "demo" if self.demo else "live",
            "summary": {
                "open": len(active),
                "in_progress": sum(task.state == "in-progress" for task in tasks),
                "blocked": sum(task.blocked for task in active),
                "completed": len(closed_items.items),
            },
            "tasks": [
                _task_to_dict(task, repository=self.repository)
                for task in _sort_tasks(tasks)
            ],
            "contacts": self.contact_repository.list(),
            "task_hierarchy": {
                "schema_version": "mission-control.tasks/v1",
                "max_depth": 2,
                "ordering": "presentation-only",
                "completion": "explicit-parent",
                "dates_and_tags_inherit": False,
            },
            "task_tag_catalog": _task_tag_catalog(tasks),
            "agenda": agenda_to_list(agenda),
            "closed_items": closed_items_to_list(closed_items),
            "providers": self._provider_documents(),
            "attribution_catalog": self.attribution_catalog.to_dict(),
            "demo": self._demo_fixture,
        }

    def _agenda_contributions(
        self, generated_at: datetime
    ) -> tuple[AgendaContribution, ...]:
        contributions: list[AgendaContribution] = []
        for plugin, provider in self.active_plugins:
            plugin_id = plugin.registration.plugin_id.value
            try:
                contribution = provider.contribution(generated_at=generated_at)
                validate_agenda_capabilities(plugin.registration, contribution)
                validate_agenda_attribution(contribution, self.attribution_catalog)
            except Exception:
                self._set_provider_failure(
                    plugin_id,
                    "agenda",
                    "agenda-read-failed",
                    "Provider agenda failed; the last available view was retained.",
                )
                if plugin_id in self._last_agenda_contributions:
                    contributions.append(self._last_agenda_contributions[plugin_id])
            else:
                self._last_agenda_contributions[plugin_id] = contribution
                self._clear_provider_failure(plugin_id, "agenda")
                contributions.append(contribution)
        return tuple(contributions)

    def _set_provider_failure(
        self, plugin_id: str, surface: str, code: str, detail: str
    ) -> None:
        self._provider_runtime_failures.setdefault(plugin_id, {})[surface] = (
            code,
            detail,
        )

    def _clear_provider_failure(self, plugin_id: str, surface: str) -> None:
        failures = self._provider_runtime_failures.get(plugin_id)
        if failures is None:
            return
        failures.pop(surface, None)
        if not failures:
            self._provider_runtime_failures.pop(plugin_id, None)

    def _plugin_health(self) -> list[dict[str, object]]:
        documents: list[dict[str, object]] = [
            self._failed_plugin_health(plugin_id, code, detail)
            for plugin_id, (code, detail) in sorted(
                self.initial_plugin_failures.items()
            )
        ] + [
            self._failed_plugin_health(
                plugin_id,
                failure.code,
                failure.detail,
            )
            for plugin_id, failure in sorted(self.failed_plugin_activations.items())
        ]
        for plugin, provider in self.active_plugins:
            plugin_id = plugin.registration.plugin_id.value
            if plugin_id in self._provider_runtime_failures:
                code, detail = next(
                    iter(self._provider_runtime_failures[plugin_id].values())
                )
                documents.append(self._failed_plugin_health(plugin_id, code, detail))
                continue
            if Capability.HEALTH not in plugin.registration.capabilities:
                continue
            try:
                document = provider.health().to_dict()
                if document.get("plugin_id") != plugin_id:
                    raise ValueError(
                        "provider health identity does not match registration"
                    )
            except Exception:
                document = self._failed_plugin_health(
                    plugin_id,
                    "health-read-failed",
                    "Provider health could not be read safely.",
                )
            documents.append(document)
        return documents

    @staticmethod
    def _failed_plugin_health(
        plugin_id: str, code: str, detail: str
    ) -> dict[str, object]:
        return {
            "plugin_id": plugin_id,
            "state": "failed",
            "code": code,
            "detail": detail,
            "checked_at": datetime.now(UTC).isoformat(),
        }

    def _provider_documents(self) -> list[dict[str, object]]:
        health = {item["plugin_id"]: item for item in self._plugin_health()}
        documents = [
            {
                "id": registration.plugin_id.value,
                "name": registration.name,
                "capabilities": [item.value for item in registration.capabilities],
                **(
                    {"health": health[registration.plugin_id.value]}
                    if registration.plugin_id.value in health
                    else {}
                ),
            }
            for registration in sorted(
                self.registrations.values(), key=lambda item: item.plugin_id.value
            )
        ]
        registered = set(self.registrations)
        documents.extend(
            {
                "id": plugin_id,
                "name": plugin_id,
                "capabilities": [],
                "health": health[plugin_id],
            }
            for plugin_id in sorted(set(health) - registered)
        )
        return documents

    def create_task(self, document: object) -> dict[str, object]:
        payload = _object_payload(
            document,
            allowed={"title", "description", "deadline", "tags", "parent_id"},
        )
        try:
            validate_task_request(document, "create")
        except ValueError as error:
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid-task", str(error)) from error
        title = payload.get("title")
        description = payload.get("description", "")
        if not isinstance(title, str):
            raise ApiError(
                HTTPStatus.BAD_REQUEST, "invalid-title", "title must be a string"
            )
        if not isinstance(description, str):
            raise ApiError(
                HTTPStatus.BAD_REQUEST,
                "invalid-description",
                "description must be a string",
            )
        try:
            return _task_to_dict(
                self.repository.create(
                    title,
                    description,
                    deadline=payload.get("deadline"),
                    tags=payload.get("tags", []),
                    parent_id=payload.get("parent_id"),
                ),
                repository=self.repository,
            )
        except (TypeError, ValueError) as error:
            raise ApiError(
                HTTPStatus.BAD_REQUEST, "invalid-task", str(error)
            ) from error

    def update_task(self, task_id: str, document: object) -> dict[str, object]:
        payload = _object_payload(
            document,
            allowed={
                "title",
                "description",
                "state",
                "blocked",
                "waiting_on",
                "review_after",
                "deadline",
                "tags",
                "parent_id",
                "sibling_order",
                "expected_revision",
            },
        )
        try:
            validate_task_request(document, "update")
        except ValueError as error:
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid-task", str(error)) from error
        if not (set(payload) - {"expected_revision"}):
            raise ApiError(
                HTTPStatus.BAD_REQUEST,
                "empty-update",
                "at least one supported field is required",
            )
        state = payload.get("state")
        if state is not None and state not in TASK_STATES:
            raise ApiError(
                HTTPStatus.BAD_REQUEST,
                "invalid-state",
                f"state must be one of: {', '.join(TASK_STATES)}",
            )
        try:
            return _task_to_dict(
                self.repository.update(task_id, **payload),
                repository=self.repository,
            )
        except StaleTaskRevisionError as error:
            raise ApiError(HTTPStatus.CONFLICT, "stale-task", str(error)) from error
        except KeyError as error:
            raise ApiError(
                HTTPStatus.NOT_FOUND, "task-not-found", "task not found"
            ) from error
        except UnfinishedChildrenError as error:
            raise ApiError(
                HTTPStatus.CONFLICT,
                "unfinished-children",
                "finish or cancel the unfinished child tasks before completing the parent: "
                + ", ".join(error.child_ids),
            ) from error
        except (TypeError, ValueError) as error:
            raise ApiError(
                HTTPStatus.BAD_REQUEST, "invalid-task", str(error)
            ) from error

    def create_contact(self, document: object) -> dict[str, object]:
        payload = _object_payload(document, allowed={"record"})
        record = payload.get("record")
        if not isinstance(record, Mapping):
            raise ApiError(
                HTTPStatus.BAD_REQUEST,
                "invalid-contact",
                "record must be a JSContact Card object",
            )
        try:
            return self.contact_repository.create(record)
        except (TypeError, ValueError) as error:
            raise ApiError(
                HTTPStatus.BAD_REQUEST, "invalid-contact", str(error)
            ) from error

    def update_contact(self, contact_id: str, document: object) -> dict[str, object]:
        payload = _object_payload(document, allowed={"record", "expected_revision"})
        record = payload.get("record")
        expected_revision = payload.get("expected_revision")
        if not isinstance(record, Mapping) or not isinstance(expected_revision, str):
            raise ApiError(
                HTTPStatus.BAD_REQUEST,
                "invalid-contact",
                "record and expected_revision are required",
            )
        try:
            return self.contact_repository.update(
                contact_id, record, expected_revision=expected_revision
            )
        except StaleContactRevisionError as error:
            raise ApiError(HTTPStatus.CONFLICT, "stale-contact", str(error)) from error
        except KeyError as error:
            raise ApiError(
                HTTPStatus.NOT_FOUND, "contact-not-found", "contact not found"
            ) from error
        except (TypeError, ValueError) as error:
            raise ApiError(
                HTTPStatus.BAD_REQUEST, "invalid-contact", str(error)
            ) from error

    def execute_command(
        self, document: object, *, authorized: bool
    ) -> tuple[HTTPStatus, dict[str, object]]:
        try:
            command = parse_command(document)
        except CommandContractError as error:
            raise ApiError(
                HTTPStatus.BAD_REQUEST, "invalid-command", str(error)
            ) from error

        context = CommandContext(actor="local-operator") if authorized else None
        outcome = self.command_router.dispatch(command, context=context)
        status = {
            CommandStatus.ACCEPTED: HTTPStatus.OK,
            CommandStatus.REJECTED: HTTPStatus.BAD_REQUEST,
            CommandStatus.CONFLICTED: HTTPStatus.CONFLICT,
            CommandStatus.STALE: HTTPStatus.CONFLICT,
            CommandStatus.UNAUTHORIZED: HTTPStatus.FORBIDDEN,
            CommandStatus.FAILED: HTTPStatus.INTERNAL_SERVER_ERROR,
        }[outcome.status]
        return status, outcome_to_dict(outcome)

    def entity_detail(
        self, plugin_id: str, entity_type: str, entity_id: str
    ) -> dict[str, object]:
        target = SourceRef(PluginId(plugin_id), entity_type, entity_id)
        provider = self.entity_detail_providers.get(plugin_id)
        registration = self.registrations.get(plugin_id)
        if provider is None or registration is None:
            raise ApiError(
                HTTPStatus.NOT_FOUND,
                "entity-not-found",
                "entity detail is not available",
            )
        project = getattr(provider, "entity_detail")
        try:
            detail = project(target)
            if detail is not None:
                validate_entity_detail_capabilities(
                    registration, detail, expected_source=target
                )
        except Exception:
            self._set_provider_failure(
                plugin_id,
                "entity-details",
                "entity-detail-read-failed",
                "Provider entity detail could not be read safely.",
            )
            raise ApiError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "entity-detail-read-failed",
                "entity detail is temporarily unavailable",
            ) from None
        self._clear_provider_failure(plugin_id, "entity-details")
        if detail is None:
            raise ApiError(
                HTTPStatus.NOT_FOUND,
                "entity-not-found",
                "entity detail is not available",
            )
        declared = entity_type_registration(registration, entity_type)
        assert declared is not None
        can_read_activity = any(
            capability.value == StandardEntityCapability.ACTIVITY_READ.value
            for capability in declared.capabilities
        )
        composed = compose_entity_detail(
            detail,
            self.annotation_repository.list(target) if can_read_activity else (),
            self.annotation_repository.status_history(target)
            if can_read_activity
            else (),
        )
        validate_entity_detail_capabilities(
            registration,
            composed,
            allow_core_notes=True,
            expected_source=target,
        )
        return entity_detail_to_dict(composed)

    def index_document(self) -> bytes:
        source = _web_resource("index.html").read_text(encoding="utf-8")
        rendered = source.replace(
            "__MC_WRITE_TOKEN__",
            html.escape(self.write_token, quote=True),
        ).replace("__MC_MODE__", "demo" if self.demo else "live")
        return rendered.encode("utf-8")


class MissionControlHTTPServer(ThreadingHTTPServer):
    """Threaded development server with prompt shutdown behavior."""

    daemon_threads = True
    allow_reuse_address = True


def build_server(
    application: MissionControlApplication,
    host: str,
    port: int,
) -> MissionControlHTTPServer:
    """Bind the HTTP adapter for one application instance."""

    handler = _handler_for(application)
    return MissionControlHTTPServer((host, port), handler)


def _handler_for(application: MissionControlApplication):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"MissionControl/{__version__}"

        def do_GET(self) -> None:  # noqa: N802 - stdlib handler interface
            path = urlsplit(self.path).path
            if path in ("/", "/index.html"):
                self._send_bytes(
                    HTTPStatus.OK,
                    application.index_document(),
                    "text/html; charset=utf-8",
                )
                return
            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    application.health(),
                )
                return
            if path == "/metrics":
                projection = read_sync_metrics(application.sync_metrics_path)
                self._send_bytes(
                    HTTPStatus.OK,
                    prometheus_sync_metrics(projection).encode("utf-8"),
                    "text/plain; version=0.0.4; charset=utf-8",
                )
                return
            if path == "/api/sync-metrics":
                self._send_json(HTTPStatus.OK, read_sync_metrics(application.sync_metrics_path))
                return
            if path == "/api/dashboard":
                self._send_json(HTTPStatus.OK, application.dashboard())
                return
            entity_match = _ENTITY_PATH.fullmatch(path)
            if entity_match is not None:
                try:
                    segments = tuple(unquote(part) for part in entity_match.groups())
                    if any(not part or "/" in part for part in segments):
                        raise ApiError(
                            HTTPStatus.BAD_REQUEST,
                            "invalid-entity-reference",
                            "entity reference contains unsupported characters",
                        )
                    self._send_json(
                        HTTPStatus.OK,
                        application.entity_detail(*segments),
                    )
                except ApiError as error:
                    self._send_error(error)
                return
            asset = _STATIC_ASSETS.get(path)
            if asset is not None:
                name, content_type = asset
                self._send_bytes(
                    HTTPStatus.OK,
                    _web_resource(name).read_bytes(),
                    content_type,
                )
                return
            self._send_error(ApiError(HTTPStatus.NOT_FOUND, "not-found", "not found"))

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler interface
            path = urlsplit(self.path).path
            if path == "/api/commands":
                self._handle_command()
                return
            if path == "/api/contacts":
                self._handle_mutation(lambda payload: application.create_contact(payload))
                return
            if path != "/api/tasks":
                self._send_error(
                    ApiError(HTTPStatus.NOT_FOUND, "not-found", "not found")
                )
                return
            self._handle_mutation(lambda payload: application.create_task(payload))

        def do_PATCH(self) -> None:  # noqa: N802 - stdlib handler interface
            path = urlsplit(self.path).path
            contact_match = _CONTACT_PATH.fullmatch(path)
            if contact_match is not None:
                contact_id = unquote(contact_match.group(1))
                if not contact_id or "/" in contact_id:
                    self._send_error(
                        ApiError(
                            HTTPStatus.BAD_REQUEST,
                            "invalid-contact-reference",
                            "contact reference contains unsupported characters",
                        )
                    )
                    return
                self._handle_mutation(
                    lambda payload: application.update_contact(contact_id, payload)
                )
                return
            match = _TASK_PATH.fullmatch(path)
            if match is None:
                self._send_error(
                    ApiError(HTTPStatus.NOT_FOUND, "not-found", "not found")
                )
                return
            task_id = match.group(1)
            self._handle_mutation(
                lambda payload: application.update_task(task_id, payload)
            )

        def _handle_mutation(self, operation) -> None:
            try:
                self._require_write_token(application.write_token)
                payload = self._read_json()
                result = operation(payload)
            except ApiError as error:
                self._send_error(error)
                return
            self._send_json(HTTPStatus.OK, result)

        def _handle_command(self) -> None:
            try:
                payload = self._read_json()
                supplied = self.headers.get("X-Mission-Control-Token", "")
                authorized = secrets.compare_digest(supplied, application.write_token)
                status, result = application.execute_command(
                    payload, authorized=authorized
                )
            except ApiError as error:
                self._send_error(error)
                return
            self._send_json(status, result)

        def _require_write_token(self, expected: str) -> None:
            supplied = self.headers.get("X-Mission-Control-Token", "")
            if not secrets.compare_digest(supplied, expected):
                raise ApiError(
                    HTTPStatus.FORBIDDEN,
                    "write-token-required",
                    "a valid same-origin write token is required",
                )

        def _read_json(self) -> object:
            content_type = self.headers.get("Content-Type", "")
            if not content_type.lower().startswith("application/json"):
                raise ApiError(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    "json-required",
                    "Content-Type must be application/json",
                )
            raw_length = self.headers.get("Content-Length")
            try:
                length = int(raw_length or "0")
            except ValueError as error:
                raise ApiError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid-content-length",
                    "invalid Content-Length header",
                ) from error
            if length <= 0:
                raise ApiError(
                    HTTPStatus.BAD_REQUEST, "empty-body", "JSON body is required"
                )
            if length > MAX_REQUEST_BYTES:
                raise ApiError(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    "request-too-large",
                    "request body is too large",
                )
            try:
                return json.loads(self.rfile.read(length))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ApiError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid-json",
                    "request body must contain valid JSON",
                ) from error

        def _send_error(self, error: ApiError) -> None:
            self._send_json(
                error.status,
                {"error": {"code": error.code, "detail": error.detail}},
            )

        def _send_json(self, status: HTTPStatus, document: object) -> None:
            body = json.dumps(document, sort_keys=True).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _send_bytes(
            self,
            status: HTTPStatus,
            body: bytes,
            content_type: str,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self'; script-src 'self'; "
                "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            # Keep stdlib request logging, but attach the product name consistently.
            super().log_message(f"mission-control: {format}", *args)

    return Handler


def _object_payload(document: object, *, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(document, Mapping):
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            "object-required",
            "request body must be a JSON object",
        )
    unknown = sorted(key for key in document if key not in allowed)
    if unknown:
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            "unknown-fields",
            f"unsupported fields: {', '.join(unknown)}",
        )
    return dict(document)


def _task_to_dict(
    task: Task, *, repository: TaskRepository | None = None
) -> dict[str, object]:
    document = asdict(task)
    if repository is not None:
        document["progress"] = repository.progress(task.id)
    return document


def _sort_tasks(tasks: list[Task]) -> list[Task]:
    roots = sorted(
        (task for task in tasks if task.parent_id is None),
        key=lambda task: (task.sibling_order, task.created_at, task.id),
    )
    children: dict[str, list[Task]] = {}
    for task in tasks:
        if task.parent_id is not None:
            children.setdefault(task.parent_id, []).append(task)
    ordered: list[Task] = []
    for root in roots:
        ordered.append(root)
        ordered.extend(
            sorted(
                children.get(root.id, []),
                key=lambda task: (task.sibling_order, task.created_at, task.id),
            )
        )
    return ordered


def _task_tag_catalog(tasks: list[Task]) -> list[dict[str, object]]:
    defaults = {tag["id"].casefold(): dict(tag) for tag in TASK_TAG_CATALOG}
    for task in tasks:
        for label in task.tags:
            identity = label.casefold()
            defaults.setdefault(
                identity,
                {"id": label, "label": label, "plugin_ids": []},
            )
    return sorted(defaults.values(), key=lambda tag: str(tag["label"]).casefold())


def _seed_demo_tasks(repository: TaskRepository) -> None:
    existing = {task.title: task for task in repository.list()}
    for title, description, state in _DEMO_TASKS:
        task = existing.get(title)
        if task is None:
            task = repository.create(title, description)
        changes: dict[str, object] = {}
        if task.description != description:
            changes["description"] = description
        if task.state != state:
            changes["state"] = state
        if changes:
            repository.update(task.id, **changes)


def _load_demo_fixture() -> dict[str, object]:
    document = json.loads(_web_resource("demo.json").read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise RuntimeError("packaged demo fixture must be a JSON object")
    return document


def _web_resource(name: str):
    return files("mission_control.web").joinpath(name)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mctrld")
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="read the canonical TOML application configuration",
    )
    parser.add_argument(
        "--config-dir",
        action="append",
        default=[],
        metavar="PATH",
        help="merge lexically ordered *.toml fragments from PATH; may be repeated",
    )
    parser.add_argument(
        "--database",
        default=argparse.SUPPRESS,
        help="override the configured SQLite database path",
    )
    parser.add_argument(
        "--host",
        default=argparse.SUPPRESS,
        help="override the configured listen address",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=argparse.SUPPRESS,
        help="override the configured listen port",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        default=argparse.SUPPRESS,
        help="load the synthetic House fixture and seed its example task",
    )
    parser.add_argument("--sync-metrics", type=Path, help="Read a trusted, aggregate-only host metrics JSON projection")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    overrides: dict[str, object] = {}
    if hasattr(args, "database"):
        overrides["database"] = {"path": args.database}
    http: dict[str, object] = {}
    if hasattr(args, "host"):
        http["host"] = args.host
    if hasattr(args, "port"):
        http["port"] = args.port
    if http:
        overrides["http"] = http
    if hasattr(args, "demo"):
        overrides["demo"] = args.demo
    try:
        snapshot = load_application_config(
            base_path=args.config,
            fragment_dirs=args.config_dir,
            overrides=overrides,
        )
        builtin_plugins = require_agenda_plugins(
            prepare_application_plugins(snapshot)
        )
    except ApplicationConfigError as error:
        parser.error(str(error))
    application = MissionControlApplication(
        Database(Path(snapshot.database_path)),
        demo=snapshot.demo,
        builtin_plugins=builtin_plugins,
        attribution_catalog=snapshot.attribution_catalog,
        sync_metrics_path=args.sync_metrics,
    )
    server = build_server(application, snapshot.host, snapshot.port)
    host, port = server.server_address[:2]
    showcase = "house showcase enabled" if snapshot.demo else "operational workspace"
    print(
        f"Mission Control {__version__} ({showcase}) listening on http://{host}:{port}"
    )
    if host not in {"127.0.0.1", "::1", "localhost"}:
        print(
            "warning: the MVP server has no user authentication; expose it only on a trusted network"
        )
    try:
        application.start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        application.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
