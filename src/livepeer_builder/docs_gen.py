"""Generators for docs/generated. CI runs ``lpb gen-docs --check`` so committed docs never drift."""

import json
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Literal

from livepeer_builder.config import EngineSettings
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.store.schema import metadata

# The roles a schema is published for. ``work`` has none of its own: it serves the work routes of the
# ``both`` role's document and nothing else.
PublishedRole = Literal["both", "clearinghouse"]


async def render_openapi(role: PublishedRole = "both") -> str:
    """The schema of the app ``lpb serve`` runs for an engine in ``role``, built the same way.

    ``both``, the default, is ``openapi.json``: every route, on one listener. Its allotment and rotation
    answer the allocation alone, because that engine stores each key for its own jobs.
    ``clearinghouse`` is ``openapi-clearinghouse.json``: every route of a payment clearinghouse. That
    role has two listeners and neither serves them all: a tenant's own routes are on the public one, and
    the paths a clearinghouse admin names a tenant in on the private one (D87 point 3, as amended on 19
    November 2026). So the document is the two listeners' put together (``_of_both_listeners``), and
    each route's tag says which serves it. Its allotment and rotation answer the allocation with its key
    (``allocation_api_key``, ``replayed``, ``resumed``), which only that role hands over (#169). An
    engine in its ``work`` role serves the work routes of ``openapi.json`` and nothing else, so it has
    no file of its own."""
    from livepeer_builder.http.app import create_app
    from livepeer_builder.http.listeners import delivers_allocation_keys
    from livepeer_builder.runtime.assembly import EngineSupply
    from livepeer_builder.testing import FakeAllocationManager, FakeUsageSource

    # Every optional capability on (API keys by default; the tenant desk needs a grants manager, a
    # tenant's usage a usage source that reads one tenant's), so the committed spec documents the whole
    # API. A deployment without one lacks those routes.
    values: dict[str, Any] = {}
    supply = EngineSupply(grants_manager=FakeAllocationManager(), usage_source=FakeUsageSource())
    standalone = delivers_allocation_keys(role)
    if standalone:  # a clearinghouse has two listeners, allots, and serves each tenant's usage
        provider = FakeAllocationManager()
        values = {"role": role, "http_private_port": 8081}
        supply = EngineSupply(
            allocation_manager=provider, grants_manager=provider, usage_source=FakeUsageSource()
        )
    settings = EngineSettings(
        database_url="sqlite+aiosqlite:///:memory:",
        log_json=False,
        # The runner list route is served only by an engine whose discovery source reads an address
        # (#166), so this one is given a reserved name. The engine is built and never started, and
        # nothing is asked there (#154).
        discovery_url="https://discovery.invalid/discovery",
        **values,
    )
    engine = await BuilderEngine.create(settings, supply=supply)
    try:
        # The app ``lpb serve`` runs, built the same way, so the spec documents what ships (#186 review).
        if standalone:
            schema = _of_both_listeners(
                create_app(engine, manage_lifecycle=False, listener="public").openapi(),
                create_app(engine, manage_lifecycle=False, listener="private").openapi(),
            )
        else:
            schema = create_app(engine, manage_lifecycle=False).openapi()
    finally:
        await engine.stop()
    schema["info"]["version"] = "generated"  # keep the file stable across dev versions
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def _of_both_listeners(public: dict[str, Any], private: dict[str, Any]) -> dict[str, Any]:
    """One document for an engine with two listeners: every path and every component of either, and the
    tags of both, the public listener's first. What both listeners describe (the runner list, health, a
    model both answer with) must be described the same way by both: a difference is an error here, never
    one side silently kept."""
    merged = dict(private)
    merged["paths"] = _union("path", public["paths"], private["paths"])
    merged["components"] = {
        section: _union(
            section, public["components"].get(section, {}), private["components"].get(section, {})
        )
        for section in sorted({*public["components"], *private["components"]})
    }
    seen = {tag["name"] for tag in public.get("tags", [])}
    more = [tag for tag in private.get("tags", []) if tag["name"] not in seen]
    merged["tags"] = [*public.get("tags", []), *more]
    return merged


def _union(what: str, one: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    differing = sorted(name for name in one.keys() & other.keys() if one[name] != other[name])
    if differing:
        raise ValueError(f"the two listeners describe the same {what} differently: {differing}")
    return {**one, **other}


def render_db_schema() -> str:
    lines = [
        "# Database schema (generated)",
        "",
        "Generated from `src/livepeer_builder/store/schema.py` by `lpb gen-docs`. Do not edit by hand.",
        "Migrations live in `src/livepeer_builder/store/migrations/versions/`.",
        "",
    ]
    lines += [*render_core_diagram(), "", *render_er_diagram(), ""]
    for table in sorted(metadata.tables.values(), key=lambda t: t.name):
        lines += [f"## `{table.name}`", "", "| Column | Type | Null | Key |", "| --- | --- | --- | --- |"]
        for column in table.columns:
            key = _key(column)
            if column.unique:
                key = (key + " unique").strip()
            null = "yes" if column.nullable else "no"
            lines.append(f"| `{column.name}` | {column.type.compile()} | {null} | {key} |")
        indexes = sorted(table.indexes, key=lambda i: i.name or "")
        if indexes:
            lines += ["", "Indexes:", ""]
            for index in indexes:
                cols = ", ".join(col.name for col in index.columns)
                lines.append(f"- `{index.name}` ({cols}){' unique' if index.unique else ''}")
        lines.append("")
    return "\n".join(lines)


# Relationships the schema expresses by convention rather than foreign keys (joined in queries), dashed in
# the diagrams. Neither side needs the other: an unpaid engine's jobs have no actor row, and a charge can
# carry a payment no job recorded. One payment can carry several charges, one for each signing.
_LOGICAL_LINKS = (
    ("lpb_actors", "|o..o{", "lpb_jobs", "owns (tenant_id, actor_id)"),
    ("lpb_actors", "|o..o|", "lpb_secrets", "secret_ref"),
    ("lpb_sessions", "|o..o|", "lpb_secrets", "control_secret_ref"),
    ("lpb_payment_sessions", "|o..o{", "lpb_usage_rows", "payment_session_id"),
    ("lpb_actors", "|o..o{", "lpb_usage_rows", "allocation_id"),
)

# The tables and columns that carry a job from its actor to its cost.
_CORE = {
    "lpb_actors": ("tenant_id", "actor_id", "allocation_id", "secret_ref", "status"),
    "lpb_secrets": ("ref", "ciphertext"),
    "lpb_jobs": ("id", "tenant_id", "actor_id", "app", "mode", "state", "operation_ref"),
    "lpb_attempts": ("job_id", "number", "orchestrator_url", "payment_sent", "outcome"),
    "lpb_payment_sessions": ("job_id", "attempt_number", "seq", "payment_session_id", "answered"),
    "lpb_usage_rows": ("id", "payment_session_id", "allocation_id", "computed_fee_usd"),
    "lpb_cost_projections": ("job_id", "status", "fee_usd"),
}


def _key(column: Any) -> str:
    return ", ".join(["PK"] * column.primary_key + ["FK"] * bool(column.foreign_keys))


def _er_tables(columns: Mapping[str, Sequence[str]]) -> list[str]:
    lines = []
    for name, shown in columns.items():
        lines.append(f"    {name} {{")
        for column in (metadata.tables[name].c[each] for each in shown):
            kind = type(column.type).__name__.lower().replace("utcdatetime", "datetime")
            lines.append(f"        {kind} {column.name} {_key(column)}".rstrip())
        lines.append("    }")
    return lines


def _er_links(names: Collection[str]) -> list[str]:
    """The foreign keys and the logical joins between the tables ``names``."""
    links = set()
    for table in (metadata.tables[name] for name in names):
        for constraint in table.foreign_key_constraints:
            parent = constraint.referred_table.name
            columns = {c.name for c in constraint.columns}
            pk = {c.name for c in table.primary_key.columns}
            cardinality = "||--o|" if columns == pk else "||--o{"  # FK that is the whole PK: at most one
            if parent in names:
                links.add(f'    {parent} {cardinality} {table.name} : "{", ".join(sorted(columns))}"')
    logical = [link for link in _LOGICAL_LINKS if link[0] in names and link[2] in names]
    return sorted(links) + [f'    {one} {how} {other} : "{by}"' for one, how, other, by in logical]


def render_core_diagram() -> list[str]:
    """The data model in brief: the few tables that carry a job from its actor to its cost."""
    return [
        "## The data model in brief",
        "",
        "From an actor to what a job cost, with the columns that connect them. A job can try several",
        "runners, a try can open several payments, and a payment can be charged several times. Each charge",
        "names its payment (`payment_session_id`), so a job's cost is a sum of recorded facts, never a guess",
        "from times or amounts ([cost classification](../contracts/payments.md#cost-classification)).",
        "",
        "```mermaid",
        "erDiagram",
        *_er_tables(_CORE),
        *_er_links(_CORE),
        "```",
        "",
        "Solid lines are foreign keys. Dashed lines are joins the code makes, which the database does not",
        "enforce: charges come from the payment provider, and can arrive before or without their job.",
    ]


def render_er_diagram() -> list[str]:
    """A Mermaid ER diagram of every lpb_ table: foreign keys plus the documented logical joins."""
    names = sorted(metadata.tables)
    lines = [
        "## Entity-relationship diagram",
        "",
        "Every table, with every column.",
        "",
        "```mermaid",
        "erDiagram",
    ]
    lines += _er_tables({name: metadata.tables[name].c.keys() for name in names})
    lines += _er_links(names)
    lines += ["```", "", "Solid lines are foreign keys, and dashed lines are joins the code makes."]
    return lines
