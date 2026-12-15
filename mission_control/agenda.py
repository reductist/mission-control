"""Immutable cross-provider agenda contracts and deterministic aggregation."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from enum import StrEnum
from functools import lru_cache
from importlib.resources import files
from typing import Any, ClassVar, TypeAlias, cast

from jsonschema import Draft202012Validator

from mission_control.attribution import (
    AttributionCatalog,
    CollectionRef,
    ConnectionRef,
    EntryAttribution,
    IntegrationAttribution,
    PrincipalRef,
    validate_entry_attribution,
)
from mission_control.plugins import (
    EntityAffordance,
    EntityCapability,
    PluginId,
    PluginRegistration,
    entity_type_registration,
)
from mission_control.tasks import Task


class AgendaContributionError(ValueError):
    """Untrusted agenda data cannot be parsed into the public domain model."""


class AgendaAggregationError(ValueError):
    """Agenda provider snapshots cannot be combined without ambiguity."""


class AgendaCapabilityError(AgendaContributionError):
    """A provider projection exceeds its registered entity capability envelope."""


class AgendaSchemaVersion(StrEnum):
    V2 = "mission-control.agenda/v2"


class AgendaQuerySchemaVersion(StrEnum):
    V1 = "mission-control.agenda-query/v1"


class AgendaEntryKind(StrEnum):
    INITIATIVE = "initiative"
    ACTION = "action"
    EVENT = "event"


class InitiativeState(StrEnum):
    OPEN = "open"
    BLOCKED = "blocked"
    WAITING = "waiting"


class ActionState(StrEnum):
    READY = "ready"
    BLOCKED = "blocked"
    WAITING = "waiting"


class ActionTimingKind(StrEnum):
    ANYTIME = "anytime"
    DUE_ON = "due-on"
    DUE_AT = "due-at"
    WINDOW = "window"


class EventTimingKind(StrEnum):
    ALL_DAY = "all-day"
    TIMED = "timed"


@dataclass(frozen=True, slots=True, order=True)
class ProviderRef:
    plugin_id: PluginId


@dataclass(frozen=True, slots=True, order=True)
class SourceRef:
    plugin_id: PluginId
    entity_type: str
    entity_id: str


@dataclass(frozen=True, slots=True)
class AnytimeTiming:
    kind: ClassVar[ActionTimingKind] = ActionTimingKind.ANYTIME


@dataclass(frozen=True, slots=True)
class DueOnTiming:
    due_on: date
    kind: ClassVar[ActionTimingKind] = ActionTimingKind.DUE_ON


@dataclass(frozen=True, slots=True)
class DueAtTiming:
    due_at: datetime
    kind: ClassVar[ActionTimingKind] = ActionTimingKind.DUE_AT


@dataclass(frozen=True, slots=True)
class WindowTiming:
    starts_at: datetime
    ends_at: datetime
    kind: ClassVar[ActionTimingKind] = ActionTimingKind.WINDOW


ActionTiming: TypeAlias = AnytimeTiming | DueOnTiming | DueAtTiming | WindowTiming


@dataclass(frozen=True, slots=True)
class AllDayTiming:
    occurs_on: date
    ends_before: date | None = None
    kind: ClassVar[EventTimingKind] = EventTimingKind.ALL_DAY


@dataclass(frozen=True, slots=True)
class TimedTiming:
    """A timed event, or a single instant when both endpoints are equal."""

    starts_at: datetime
    ends_at: datetime
    kind: ClassVar[EventTimingKind] = EventTimingKind.TIMED


EventTiming: TypeAlias = AllDayTiming | TimedTiming


@dataclass(frozen=True, slots=True)
class Initiative:
    entry_id: str
    source: SourceRef
    title: str
    state: InitiativeState
    context: str | None = None
    detail: str | None = None
    revision: str | None = None
    affordances: tuple[EntityAffordance, ...] = ()
    attribution: EntryAttribution = EntryAttribution()
    kind: ClassVar[AgendaEntryKind] = AgendaEntryKind.INITIATIVE


@dataclass(frozen=True, slots=True)
class Action:
    entry_id: str
    source: SourceRef
    title: str
    state: ActionState
    timing: ActionTiming
    context: str | None = None
    detail: str | None = None
    revision: str | None = None
    affordances: tuple[EntityAffordance, ...] = ()
    attribution: EntryAttribution = EntryAttribution()
    kind: ClassVar[AgendaEntryKind] = AgendaEntryKind.ACTION


@dataclass(frozen=True, slots=True)
class Event:
    entry_id: str
    source: SourceRef
    title: str
    timing: EventTiming
    context: str | None = None
    detail: str | None = None
    revision: str | None = None
    affordances: tuple[EntityAffordance, ...] = ()
    attribution: EntryAttribution = EntryAttribution()
    kind: ClassVar[AgendaEntryKind] = AgendaEntryKind.EVENT


AgendaEntry: TypeAlias = Initiative | Action | Event


@dataclass(frozen=True, slots=True)
class AgendaContribution:
    schema_version: AgendaSchemaVersion
    provider: ProviderRef
    revision: str
    generated_at: datetime
    entries: tuple[AgendaEntry, ...]


@dataclass(frozen=True, slots=True)
class AgendaQuery:
    schema_version: AgendaQuerySchemaVersion
    starts_at: datetime
    ends_at: datetime
    include_unscheduled: bool
    include_initiatives: bool


@dataclass(frozen=True, slots=True)
class AggregatedAgenda:
    contributions: tuple[AgendaContribution, ...]
    entries: tuple[AgendaEntry, ...]


@lru_cache(maxsize=1)
def _agenda_query_validator() -> Draft202012Validator:
    schema_path = files("mission_control").joinpath(
        "schemas", "agenda-query.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


@lru_cache(maxsize=1)
def _agenda_validator() -> Draft202012Validator:
    schema_path = files("mission_control").joinpath(
        "schemas", "agenda-contribution.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _assert_json_input(value: object, path: str = "$") -> None:
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise AgendaContributionError(f"{path}: non-finite numbers are not JSON values")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _assert_json_input(item, f"{path}.{index}")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise AgendaContributionError(f"{path}: JSON object keys must be strings")
            _assert_json_input(item, f"{path}.{key}")
        return
    raise AgendaContributionError(
        f"{path}: agenda contribution must contain only JSON values; "
        f"got {type(value).__name__}"
    )


def _validated_document(
    document: object, validator: Draft202012Validator | None = None
) -> dict[str, Any]:
    _assert_json_input(document)
    detached = json.loads(json.dumps(document, sort_keys=True, allow_nan=False))
    if not isinstance(detached, dict):
        raise AgendaContributionError("$: agenda contribution must be a JSON object")

    errors = sorted(
        (validator or _agenda_validator()).iter_errors(detached),
        key=lambda error: (
            tuple(str(part) for part in error.absolute_path),
            error.message,
        ),
    )
    if errors:
        error = errors[0]
        path = ".".join(str(part) for part in error.absolute_path) or "$"
        raise AgendaContributionError(f"{path}: {error.message}")
    return cast(dict[str, Any], detached)


def _parse_date(value: str, path: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise AgendaContributionError(f"{path}: invalid ISO date") from error
    if parsed.isoformat() != value:
        raise AgendaContributionError(f"{path}: date must use YYYY-MM-DD")
    return parsed


def _parse_datetime(value: str, path: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise AgendaContributionError(f"{path}: invalid ISO date-time") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise AgendaContributionError(f"{path}: date-time must include a UTC offset")
    return parsed


def _parse_source(raw: Mapping[str, Any]) -> SourceRef:
    return SourceRef(
        plugin_id=PluginId(raw["plugin_id"]),
        entity_type=raw["entity_type"],
        entity_id=raw["entity_id"],
    )


def _parse_attribution(
    raw: Mapping[str, Any], index: int, plugin_id: PluginId
) -> EntryAttribution:
    principal_ids = tuple(cast(list[str], raw["principal_ids"]))
    if len(principal_ids) != len(set(principal_ids)):
        raise AgendaContributionError(
            f"entries.{index}.attribution.principal_ids: principal IDs must be unique"
        )
    integration_raw = raw.get("integration")
    if not isinstance(integration_raw, Mapping):
        return EntryAttribution(tuple(PrincipalRef(item) for item in principal_ids))
    connection_raw = cast(Mapping[str, str], integration_raw["connection"])
    collection_raw = integration_raw.get("collection")
    collection = (
        CollectionRef(
            ConnectionRef(plugin_id, connection_raw["id"]),
            cast(Mapping[str, str], collection_raw)["id"],
        )
        if isinstance(collection_raw, Mapping)
        else None
    )
    return EntryAttribution(
        tuple(PrincipalRef(item) for item in principal_ids),
        IntegrationAttribution(
            ConnectionRef(plugin_id, connection_raw["id"]),
            connection_raw["label"],
            collection,
            cast(Mapping[str, str], collection_raw)["kind"]
            if isinstance(collection_raw, Mapping)
            else None,
            cast(Mapping[str, str], collection_raw)["label"]
            if isinstance(collection_raw, Mapping)
            else None,
        ),
    )


def _parse_affordances(
    raw: list[Mapping[str, Any]], *, index: int, revision: str | None
) -> tuple[EntityAffordance, ...]:
    if raw and revision is None:
        raise AgendaContributionError(
            f"entries.{index}.affordances: mutable affordances require an opaque revision"
        )

    affordances: list[EntityAffordance] = []
    capabilities: set[str] = set()
    commands: set[str] = set()
    for affordance_index, item in enumerate(raw):
        capability = item["capability"]
        command = item["command"]
        path = f"entries.{index}.affordances.{affordance_index}"
        if capability in capabilities:
            raise AgendaContributionError(
                f"{path}.capability: capability {capability!r} is advertised more than once"
            )
        if command in commands:
            raise AgendaContributionError(
                f"{path}.command: command {command!r} is advertised more than once"
            )
        capabilities.add(capability)
        commands.add(command)
        affordances.append(EntityAffordance(EntityCapability(capability), command))
    return tuple(affordances)


def _parse_action_timing(raw: Mapping[str, Any], path: str) -> ActionTiming:
    kind = ActionTimingKind(raw["kind"])
    match kind:
        case ActionTimingKind.ANYTIME:
            return AnytimeTiming()
        case ActionTimingKind.DUE_ON:
            return DueOnTiming(_parse_date(raw["due_on"], f"{path}.due_on"))
        case ActionTimingKind.DUE_AT:
            return DueAtTiming(_parse_datetime(raw["due_at"], f"{path}.due_at"))
        case ActionTimingKind.WINDOW:
            starts_at = _parse_datetime(raw["starts_at"], f"{path}.starts_at")
            ends_at = _parse_datetime(raw["ends_at"], f"{path}.ends_at")
            if ends_at <= starts_at:
                raise AgendaContributionError(f"{path}: window must end after it starts")
            return WindowTiming(starts_at, ends_at)
    raise AssertionError(f"unhandled action timing: {kind}")


def _parse_event_timing(raw: Mapping[str, Any], path: str) -> EventTiming:
    kind = EventTimingKind(raw["kind"])
    match kind:
        case EventTimingKind.ALL_DAY:
            occurs_on = _parse_date(raw["occurs_on"], f"{path}.occurs_on")
            ends_before = (
                _parse_date(raw["ends_before"], f"{path}.ends_before")
                if "ends_before" in raw
                else None
            )
            if ends_before is not None and ends_before <= occurs_on:
                raise AgendaContributionError(
                    f"{path}: all-day event must end after it starts"
                )
            return AllDayTiming(occurs_on, ends_before)
        case EventTimingKind.TIMED:
            starts_at = _parse_datetime(raw["starts_at"], f"{path}.starts_at")
            ends_at = _parse_datetime(raw["ends_at"], f"{path}.ends_at")
            if ends_at < starts_at:
                raise AgendaContributionError(f"{path}: event must not end before it starts")
            return TimedTiming(starts_at, ends_at)
    raise AssertionError(f"unhandled event timing: {kind}")


def _parse_entry(
    raw: Mapping[str, Any], index: int, plugin_id: PluginId
) -> AgendaEntry:
    kind = AgendaEntryKind(raw["kind"])
    revision = raw.get("revision")
    common = {
        "entry_id": raw["id"],
        "source": _parse_source(raw["source"]),
        "title": raw["title"],
        "context": raw.get("context"),
        "detail": raw.get("detail"),
        "revision": revision,
        "affordances": _parse_affordances(
            raw.get("affordances", []), index=index, revision=revision
        ),
        "attribution": _parse_attribution(raw["attribution"], index, plugin_id),
    }
    match kind:
        case AgendaEntryKind.INITIATIVE:
            return Initiative(state=InitiativeState(raw["state"]), **common)
        case AgendaEntryKind.ACTION:
            return Action(
                state=ActionState(raw["state"]),
                timing=_parse_action_timing(raw["timing"], f"entries.{index}.timing"),
                **common,
            )
        case AgendaEntryKind.EVENT:
            return Event(
                timing=_parse_event_timing(raw["timing"], f"entries.{index}.timing"),
                **common,
            )
    raise AssertionError(f"unhandled agenda entry kind: {kind}")


def parse_agenda_query(document: object) -> AgendaQuery:
    """Parse a provider query horizon and unscheduled-item selection flags."""

    raw = _validated_document(document, _agenda_query_validator())
    starts_at = _parse_datetime(raw["window"]["starts_at"], "window.starts_at")
    ends_at = _parse_datetime(raw["window"]["ends_at"], "window.ends_at")
    if ends_at <= starts_at:
        raise AgendaContributionError("window: query must end after it starts")
    return AgendaQuery(
        schema_version=AgendaQuerySchemaVersion(raw["schema_version"]),
        starts_at=starts_at,
        ends_at=ends_at,
        include_unscheduled=raw["include_unscheduled"],
        include_initiatives=raw["include_initiatives"],
    )


def parse_agenda_contribution(document: object) -> AgendaContribution:
    """Parse untrusted JSON-shaped data into one immutable provider snapshot."""

    raw = _validated_document(document)
    provider = ProviderRef(PluginId(raw["provider"]["plugin_id"]))
    entries = tuple(
        _parse_entry(entry, index, provider.plugin_id)
        for index, entry in enumerate(raw["entries"])
    )

    seen: set[str] = set()
    for entry in entries:
        if entry.source.plugin_id != provider.plugin_id:
            raise AgendaContributionError(
                f"entry {entry.entry_id!r}: source plugin_id must match provider"
            )
        if entry.entry_id in seen:
            raise AgendaContributionError(
                f"provider {provider.plugin_id.value!r} contributed duplicate agenda id "
                f"{entry.entry_id!r}"
            )
        seen.add(entry.entry_id)

    return AgendaContribution(
        schema_version=AgendaSchemaVersion(raw["schema_version"]),
        provider=provider,
        revision=raw["revision"],
        generated_at=_parse_datetime(raw["generated_at"], "generated_at"),
        entries=entries,
    )


def validate_agenda_capabilities(
    registration: PluginRegistration, contribution: AgendaContribution
) -> None:
    """Reject projected entities or affordances outside registration's envelope."""

    if contribution.provider.plugin_id != registration.plugin_id:
        raise AgendaCapabilityError(
            "agenda provider does not match the plugin registration"
        )

    for entry in contribution.entries:
        declared = entity_type_registration(
            registration, entry.source.entity_type
        )
        if declared is None:
            raise AgendaCapabilityError(
                f"entry {entry.entry_id!r}: entity type "
                f"{entry.source.entity_type!r} is not declared by "
                f"plugin {registration.plugin_id.value!r}"
            )
        envelope = {capability.value for capability in declared.capabilities}
        for affordance in entry.affordances:
            if affordance.capability.value not in envelope:
                raise AgendaCapabilityError(
                    f"entry {entry.entry_id!r}: affordance "
                    f"{affordance.capability.value!r} exceeds the registered "
                    f"capability envelope for {entry.source.entity_type!r}"
                )


def validate_agenda_attribution(
    contribution: AgendaContribution, catalog: AttributionCatalog
) -> None:
    """Resolve principal references without changing authoritative source routing."""

    for entry in contribution.entries:
        validate_entry_attribution(entry.attribution, catalog)
        integration = entry.attribution.integration
        if integration is None:
            continue
        if integration.connection.plugin_id != contribution.provider.plugin_id:
            raise AgendaContributionError(
                f"entry {entry.entry_id!r}: attribution connection belongs to a different plugin"
            )
        if (
            integration.collection is not None
            and integration.collection.connection != integration.connection
        ):
            raise AgendaContributionError(
                f"entry {entry.entry_id!r}: collection attribution belongs to a different connection"
            )


def _datetime_text(value: datetime) -> str:
    return value.isoformat()


def _source_to_dict(source: SourceRef) -> dict[str, str]:
    return {
        "plugin_id": source.plugin_id.value,
        "entity_type": source.entity_type,
        "entity_id": source.entity_id,
    }


def _action_timing_to_dict(timing: ActionTiming) -> dict[str, object]:
    if isinstance(timing, AnytimeTiming):
        return {"kind": timing.kind.value}
    if isinstance(timing, DueOnTiming):
        return {"kind": timing.kind.value, "due_on": timing.due_on.isoformat()}
    if isinstance(timing, DueAtTiming):
        return {"kind": timing.kind.value, "due_at": _datetime_text(timing.due_at)}
    if isinstance(timing, WindowTiming):
        return {
            "kind": timing.kind.value,
            "starts_at": _datetime_text(timing.starts_at),
            "ends_at": _datetime_text(timing.ends_at),
        }
    raise AssertionError(f"unhandled action timing: {timing!r}")


def _event_timing_to_dict(timing: EventTiming) -> dict[str, object]:
    if isinstance(timing, AllDayTiming):
        result = {"kind": timing.kind.value, "occurs_on": timing.occurs_on.isoformat()}
        if timing.ends_before is not None:
            result["ends_before"] = timing.ends_before.isoformat()
        return result
    if isinstance(timing, TimedTiming):
        return {
            "kind": timing.kind.value,
            "starts_at": _datetime_text(timing.starts_at),
            "ends_at": _datetime_text(timing.ends_at),
        }
    raise AssertionError(f"unhandled event timing: {timing!r}")


def agenda_entry_to_dict(entry: AgendaEntry) -> dict[str, object]:
    result: dict[str, object] = {
        "id": entry.entry_id,
        "kind": entry.kind.value,
        "source": _source_to_dict(entry.source),
        "title": entry.title,
        "attribution": _attribution_to_dict(entry.attribution),
    }
    if entry.context is not None:
        result["context"] = entry.context
    if entry.detail is not None:
        result["detail"] = entry.detail
    if entry.revision is not None:
        result["revision"] = entry.revision
    if entry.affordances:
        result["affordances"] = [
            {
                "capability": affordance.capability.value,
                "command": affordance.command,
            }
            for affordance in entry.affordances
        ]

    if isinstance(entry, Initiative):
        result["state"] = entry.state.value
    elif isinstance(entry, Action):
        result["state"] = entry.state.value
        result["timing"] = _action_timing_to_dict(entry.timing)
    elif isinstance(entry, Event):
        result["timing"] = _event_timing_to_dict(entry.timing)
    else:
        raise AssertionError(f"unhandled agenda entry: {entry!r}")
    return result


def _attribution_to_dict(attribution: EntryAttribution) -> dict[str, object]:
    result: dict[str, object] = {
        "principal_ids": [
            principal.principal_id for principal in attribution.principals
        ]
    }
    integration = attribution.integration
    if integration is None:
        return result
    integration_document: dict[str, object] = {
        "connection": {
            "id": integration.connection.connection_id,
            "label": integration.connection_label,
        }
    }
    if integration.collection is not None:
        integration_document["collection"] = {
            "id": integration.collection.collection_id,
            "kind": integration.collection_kind,
            "label": integration.collection_label,
        }
    result["integration"] = integration_document
    return result


def contribution_to_dict(contribution: AgendaContribution) -> dict[str, object]:
    return {
        "schema_version": contribution.schema_version.value,
        "provider": {"plugin_id": contribution.provider.plugin_id.value},
        "revision": contribution.revision,
        "generated_at": _datetime_text(contribution.generated_at),
        "entries": [agenda_entry_to_dict(entry) for entry in contribution.entries],
    }


def _entry_sort_key(entry: AgendaEntry) -> tuple[int, float, int, str, str, str, str]:
    # Datetimes with different UTC offsets must be ordered by instant rather than
    # by their ISO-8601 spelling. Date-only values intentionally remain local
    # calendar dates and sort at the start of that date.
    if isinstance(entry, Action):
        timing = entry.timing
        if isinstance(timing, DueOnTiming):
            rank, when, time_rank = (
                0,
                datetime.combine(timing.due_on, time.min, UTC).timestamp(),
                0,
            )
        elif isinstance(timing, DueAtTiming):
            rank, when, time_rank = 0, timing.due_at.timestamp(), 1
        elif isinstance(timing, WindowTiming):
            rank, when, time_rank = 0, timing.starts_at.timestamp(), 1
        else:
            rank, when, time_rank = 1, 0.0, 0
    elif isinstance(entry, Event):
        timing = entry.timing
        if isinstance(timing, AllDayTiming):
            rank, when, time_rank = (
                0,
                datetime.combine(timing.occurs_on, time.min, UTC).timestamp(),
                0,
            )
        else:
            rank, when, time_rank = 0, timing.starts_at.timestamp(), 1
    else:
        rank, when, time_rank = 2, 0.0, 0
    return (
        rank,
        when,
        time_rank,
        entry.kind.value,
        entry.title.casefold(),
        entry.source.plugin_id.value,
        entry.entry_id,
    )


def aggregate_agenda(contributions: Iterable[AgendaContribution]) -> AggregatedAgenda:
    """Combine immutable provider snapshots into one deterministic read model."""

    snapshots = tuple(contributions)
    providers: set[PluginId] = set()
    identities: set[tuple[PluginId, str]] = set()
    entries: list[AgendaEntry] = []

    for contribution in snapshots:
        provider_id = contribution.provider.plugin_id
        if provider_id in providers:
            raise AgendaAggregationError(
                f"multiple agenda snapshots supplied for provider {provider_id.value!r}"
            )
        providers.add(provider_id)
        for entry in contribution.entries:
            if entry.source.plugin_id != provider_id:
                raise AgendaAggregationError(
                    f"entry {entry.entry_id!r} does not belong to provider {provider_id.value!r}"
                )
            identity = (provider_id, entry.entry_id)
            if identity in identities:
                raise AgendaAggregationError(
                    f"duplicate agenda identity {provider_id.value}:{entry.entry_id}"
                )
            identities.add(identity)
            entries.append(entry)

    return AggregatedAgenda(
        contributions=tuple(sorted(snapshots, key=lambda item: item.provider.plugin_id.value)),
        entries=tuple(sorted(entries, key=_entry_sort_key)),
    )


def agenda_to_list(agenda: AggregatedAgenda) -> list[dict[str, object]]:
    return [agenda_entry_to_dict(entry) for entry in agenda.entries]


def project_core_tasks(
    tasks: Iterable[Task], *, generated_at: datetime
) -> AgendaContribution:
    """Project current core tasks through the same public agenda contract as plugins."""

    provider = ProviderRef(PluginId("core"))
    entries: list[AgendaEntry] = []
    serializable_tasks: list[dict[str, object]] = []

    tasks = tuple(tasks)
    titles = {task.id: task.title for task in tasks}
    for task in tasks:
        serializable_tasks.append(
            {
                "id": task.id,
                "title": task.title,
                "description": task.description,
                "state": task.state,
                "blocked": task.blocked,
                "waiting_on": task.waiting_on,
                "review_after": task.review_after,
                "deadline": task.deadline,
                "tags": task.tags,
                "parent_id": task.parent_id,
                "sibling_order": task.sibling_order,
                "updated_at": task.updated_at,
            }
        )
        if task.state in {"done", "canceled"}:
            continue

        if task.blocked:
            state = ActionState.BLOCKED
        elif task.waiting_on is not None:
            state = ActionState.WAITING
        else:
            state = ActionState.READY

        timing: ActionTiming = AnytimeTiming()
        if task.deadline is not None:
            if task.deadline["kind"] == "due-on":
                timing = DueOnTiming(_parse_date(task.deadline["due_on"], "task.deadline.due_on"))
            else:
                timing = DueAtTiming(_parse_datetime(task.deadline["due_at"], "task.deadline.due_at"))

        detail_parts = [part for part in (task.description, task.waiting_on) if part]
        parent_title = titles.get(task.parent_id or "")
        if parent_title is not None:
            detail_parts.append(f"Parent: {parent_title}")
        entries.append(
            Action(
                entry_id=task.id,
                source=SourceRef(provider.plugin_id, "task", task.id),
                title=task.title,
                state=state,
                timing=timing,
                context=(
                    f"Core tasks · {parent_title}"
                    if parent_title is not None
                    else "Core tasks"
                ),
                detail="; ".join(detail_parts) or None,
                revision=task.updated_at,
            )
        )

    revision = hashlib.sha256(
        json.dumps(serializable_tasks, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return AgendaContribution(
        schema_version=AgendaSchemaVersion.V2,
        provider=provider,
        revision=revision,
        generated_at=generated_at,
        entries=tuple(entries),
    )
