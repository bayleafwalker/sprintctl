"""Project-scoped aggregate service.

The service composes one WorkApplication per authorized repository.
"""

from __future__ import annotations

from . import contracts as _contracts
from . import project_dep_schema as _project_dep_schema
from .application_common import *
from collections.abc import Iterator
from contextlib import contextmanager
from .backend import ReferenceParseError, parse_scoped_id
from .work_application import (
    WorkApplication,
    _end_transaction_opened_by_operation,
    _idempotency_key,
    _is_postgres_connection_loss,
    _transaction_status,
)

PROJECT_DEP_ADD = "work.project.dep.add-v1"
PROJECT_DEP_REMOVE = "work.project.dep.remove-v1"
PROJECT_DEP_LIST = "work.project.dep.list-v1"
PROJECT_DEP_OPERATIONS = frozenset({PROJECT_DEP_ADD, PROJECT_DEP_REMOVE, PROJECT_DEP_LIST})


@dataclass(frozen=True, slots=True)
class ProjectMemberApplication:
    origin_repo: str
    application: WorkApplication


_CONTEXT_RECORDS = (
    "active_reservations", "active_unreserved_items", "conflicts", "ready_items",
    "blocked_items", "stale_items", "recent_decisions",
)
_EXPLAIN_RECORDS = (
    "ready_items", "dependency_waiting_items", "active_reservations",
    "active_unreserved_items", "checkpointed_unacked", "conflicts",
)


def _tag_project_records(
    payload: Mapping[str, Any], origin_repo: str, records: tuple[str, ...] = _CONTEXT_RECORDS
) -> dict[str, Any]:
    """Add the local project's origin tag to every project-visible record."""
    tagged = dict(payload)
    tagged["sprint"] = {**payload["sprint"], "origin_repo": origin_repo}
    for key in records:
        tagged[key] = [{**value, "origin_repo": origin_repo} for value in payload[key]]
    tagged["next_action"] = {**payload["next_action"], "origin_repo": origin_repo}
    return tagged


def _as_seen_by(member: ProjectMemberApplication, identity: Any) -> ProjectMemberApplication:
    """The member with a store that knows which repositories the caller may read."""
    application = member.application
    store = getattr(application, "store", None)
    if not hasattr(store, "reads_repo"):
        return member
    reads_repo = getattr(identity, "authorizes_repo", None)
    return replace(member, application=application._scoped_for(store.repo_id, reads_repo))


#: Largest id a bigint column holds.
_MAX_ID = 2**63 - 1


def _item_reference(value: Any, field: str) -> tuple[str, int]:
    try:
        repo_id, item_id = parse_scoped_id(value, field=field) if isinstance(value, str) else (None, 0)
    except ReferenceParseError as exc:
        raise ApplicationRejection("invalid-arguments", str(exc), 422) from exc
    if repo_id is None or item_id > _MAX_ID:
        raise ApplicationRejection("invalid-arguments", f"{field} must be a repo#id reference", 422)
    return repo_id, item_id


def _reference_text(reference: tuple[str, int]) -> str:
    return f"{reference[0]}#{reference[1]}"


def _reference_unavailable(reference: tuple[str, int]) -> ApplicationRejection:
    return ApplicationRejection(
        "project-reference-unavailable",
        f"{_reference_text(reference)} is not an item of this project that this identity can use",
        404,
    )


@dataclass(slots=True)
class ProjectWorkApplication:
    """Deterministic multi-repository work reads and ordered batch dispatch."""

    project_id: str
    members: tuple[ProjectMemberApplication, ...]
    # Supplied by the Vuoro composition from its canonical, authorized project
    # binding.  It is deliberately not derived from a CLI ``project.toml``.
    # Existing project next-work/batch callers predate this metadata; the new
    # aggregates fail closed until composition supplies it.
    canonical_binding: Mapping[str, Any] | None = None

    def invoke(
        self, operation: str, arguments: Mapping[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        # Member reads call member applications directly, not through
        # WorkApplication.invoke, so their connections need the same care: a
        # read left open holds ACCESS SHARE locks on a pooled connection.
        connections = [
            getattr(getattr(member.application, "store", None), "conn", None)
            for member in self.members
        ]
        before = [_transaction_status(conn) for conn in connections]
        scoped = self
        if operation not in PROJECT_DEP_OPERATIONS:  # these keep the store that reconnects
            scoped = replace(
                self, members=tuple(_as_seen_by(member, context.identity) for member in self.members)
            )
        try:
            return scoped._dispatch(operation, arguments, context)
        finally:
            for conn, status in zip(connections, before):
                _end_transaction_opened_by_operation(conn, status)

    def _dispatch(
        self, operation: str, arguments: Mapping[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        if operation == "work.project.next-work":
            return self._next_work(arguments, context, explain=False)
        if operation == "work.project.next-work-explain":
            return self._next_work(arguments, context, explain=True)
        if operation == "work.project.items":
            return self._items(arguments, context)
        if operation == "work.project.context":
            return self._context(arguments, context)
        if operation == "work.project.sprints":
            return self._sprints(arguments, context)
        if operation == "work.project.batch":
            return self._batch(arguments, context)
        if operation == PROJECT_DEP_ADD:
            return self._dep_add(arguments, context)
        if operation == PROJECT_DEP_REMOVE:
            return self._dep_remove(arguments, context)
        if operation == PROJECT_DEP_LIST:
            return self._dep_list(arguments, context)
        raise ApplicationRejection(
            "unknown-work-operation", f"unknown work operation: {operation}", 404
        )

    def _next_work(
        self, arguments: Mapping[str, Any], context: InvocationContext, *, explain: bool
    ) -> dict[str, Any]:
            binding = self._binding()
            self._require_member_authorization(context)
            repositories = []
            ready_items = []

            def read(application: WorkApplication) -> tuple[dict[str, Any], dict[str, Any] | None]:
                found = application.next_work(
                    arguments.get("sprint_id"), prefer_backlog=True, identity=context.identity
                )
                if not explain:
                    return found, None
                return found, application.explain_next_work(found["sprint"], identity=context.identity)

            for member in self.members:
                try:
                    payload, explained = self._in_member_snapshot(member, read)
                except Exception as error:
                    repositories.append(
                        {**self._unavailable(member, error), "status": "unavailable"}
                    )
                    continue
                tagged = [
                    {**item, "origin_repo": member.origin_repo}
                    for item in payload["ready_items"]
                ]
                ready_items.extend(tagged)
                repositories.append(
                    {
                        "origin_repo": member.origin_repo,
                        "status": "ok",
                        "sprint": {
                            **payload["sprint"],
                            "origin_repo": member.origin_repo,
                        },
                        "ready_items": tagged,
                        "graph_ready": payload["graph_ready"],
                        "dispatch_admissible": payload["dispatch_admissible"],
                        "dispatch_reason": payload["dispatch_reason"],
                        **{
                            key: payload[key]
                            for key in ("waiting_on_other_repositories",) if key in payload
                        },
                        **({} if explained is None else {"next_work": _tag_project_records(
                            explained, member.origin_repo, _EXPLAIN_RECORDS
                        )}),
                    }
                )
            result = {
                "contract_version": "project-1",
                "project_id": self.project_id,
                "project": dict(binding),
                "ready_items": ready_items,
                "repositories": repositories,
            }
            unavailable = [row for row in repositories if row["status"] == "unavailable"]
            if unavailable:
                result["graph_ready"] = False
                result["dispatch_admissible"] = "unknown"
                result["dispatch_reason"] = "member-unavailable"
            elif ready_items:
                result["graph_ready"] = True
                result["dispatch_admissible"] = "unknown"
                result["dispatch_reason"] = "dispatch-context-required"
            else:
                result["graph_ready"] = False
                result["dispatch_admissible"] = "inadmissible"
                result["dispatch_reason"] = "no-ready-items"
            if explain:
                counts = [row["next_work"]["summary"] for row in repositories if "next_work" in row]
                result["summary"] = {
                    "repositories": len(repositories),
                    "repositories_with_sprints": len(counts),
                    **{
                        key: sum(count[key] for count in counts)
                        for key in ("pending_total", "ready", "waiting_on_dependencies")
                    },
                    "ready_not_admissible": sum(
                        row["dispatch_admissible"] is False for row in ready_items
                    ),
                }
                result["explanation"] = {
                    "canonical_member_order": [member.origin_repo for member in self.members],
                    "authorization_checked_before_member_reads": True,
                    "unavailable_members": [row["origin_repo"] for row in unavailable],
                }
            return result

    # -- dependencies between member repositories ---------------------------
    # Both items are named ``repo#id``. A reference outside the project, one the
    # identity may not use and one that does not exist get the same refusal, and
    # it comes before any replay. The waiting item's repository owns the edge.

    def _dep_add(self, arguments: Mapping[str, Any], context: InvocationContext) -> dict[str, Any]:
        blocker = _item_reference(arguments.get("blocker"), "blocker")
        blocked = _item_reference(arguments.get("blocked"), "blocked")
        if blocker[0] == blocked[0]:
            raise ApplicationRejection(
                "same-repository-dependency",
                "both items are in one repository; use item dep add without a project", 422,
            )
        self._binding()
        members = [member.origin_repo for member in self.members]
        for reference in (blocker, blocked):
            if reference[0] not in members or not self._authorizes(context, reference[0]):
                raise _reference_unavailable(reference)

        def effect(cur: Any, deps: Any) -> dict[str, Any]:
            for reference in (blocker, blocked):
                if not deps.item_exists(cur, *reference):
                    raise _reference_unavailable(reference)
            return {
                **deps.add_edge(
                    cur, self.project_id, blocker, blocked, actor=context.identity.actor
                ),
                "blocker": _reference_text(blocker),
                "blocked": _reference_text(blocked),
            }

        return self._dep_write(
            PROJECT_DEP_ADD, self._dep_application(blocked[0]), arguments, context, effect
        )

    def _dep_remove(self, arguments: Mapping[str, Any], context: InvocationContext) -> dict[str, Any]:
        """Remove one edge named by either of its items.

        The waiting item's repository owns the edge, so access to it is enough,
        whichever project added the edge and whichever repositories are members
        now. Otherwise a membership change would leave work held for good.
        """
        item = _item_reference(arguments.get("item"), "item")
        dep_id = min(_positive_int(arguments.get("project_dep_id"), "project_dep_id"), _MAX_ID)
        self._binding()
        unavailable = ApplicationRejection(
            "project-dependency-not-found",
            f"{_reference_text(item)} has no dependency #{dep_id} that this identity can remove",
            404,
        )
        if not self._authorizes(context, item[0]):
            raise unavailable
        any_member = self._dep_application(self.members[0].origin_repo)
        # The ledger is claimed after this read, so a replay is authorized again.
        with self._dep_connection(any_member, PROJECT_DEP_REMOVE) as (deps, cur):
            edge = deps.find_edge(cur, dep_id)
        if edge is None:
            raise unavailable
        waiting = edge["repo_id"]
        ends = {(edge["blocker_repo_id"], edge["blocker_item_id"]), (waiting, edge["blocked_item_id"])}
        if item not in ends or not self._authorizes(context, waiting):
            raise unavailable
        if waiting in [member.origin_repo for member in self.members]:
            home = self._dep_application(waiting)
        else:
            home = any_member._scoped_for(waiting)

        def effect(cur: Any, deps: Any) -> dict[str, Any]:
            if not deps.remove_edge(cur, home.store, dep_id, actor=context.identity.actor):
                raise unavailable
            return {
                "project_dep_id": dep_id,
                "blocker": f"{edge['blocker_repo_id']}#{edge['blocker_item_id']}",
                "blocked": f"{edge['repo_id']}#{edge['blocked_item_id']}",
                "removed": True,
            }

        result = self._dep_write(PROJECT_DEP_REMOVE, home, arguments, context, effect)
        # The stored receipt names the blocker. Show it only to its readers.
        if not self._authorizes(context, edge["blocker_repo_id"]):
            result = {**result, "blocker": None}
        return result

    def _dep_list(self, arguments: Mapping[str, Any], context: InvocationContext) -> dict[str, Any]:
        binding = self._binding()
        item = arguments.get("item")
        if item is None:
            self._require_member_authorization(context)
            application = self._dep_application(self.members[0].origin_repo)
        else:
            item = _item_reference(item, "item")
            if item[0] not in [m.origin_repo for m in self.members] or not self._authorizes(context, item[0]):
                raise _reference_unavailable(item)
            application = self._dep_application(item[0])
        with self._dep_connection(application, PROJECT_DEP_LIST) as (deps, cur):
            if item is not None and not deps.item_exists(cur, *item):
                raise _reference_unavailable(item)
            store = replace(application.store, reads_repo=lambda repo_id: self._authorizes(context, repo_id))
            edges, truncated = deps.list_edges(store, self.project_id, item)
        return {
            "contract_version": "project-1",
            "project_id": self.project_id,
            "project": dict(binding),
            "dependencies": edges,
            "truncated": truncated,
        }

    def _dep_write(
        self, operation: str, home: WorkApplication, arguments: Mapping[str, Any],
        context: InvocationContext, effect: Callable[[Any, Any], dict[str, Any]],
    ) -> dict[str, Any]:
        try:
            _contracts.reject_credential_shaped_values(dict(arguments), operation)
        except ValueError as exc:
            raise ApplicationRejection("credential-shaped-value", str(exc), 422) from exc
        key = _idempotency_key(arguments.get("idempotency_key"))
        if context.idempotency_key is not None and context.idempotency_key != key:
            raise ApplicationRejection(
                "invalid-arguments", "invocation and dependency idempotency keys must match", 422
            )
        with self._dep_connection(home, operation) as (deps, _cur):
            # One ledger per project, whatever its members: a key reused for another
            # repository conflicts, and a late retry still finds its receipt. No
            # repository can have this id, because repository ids have no colon.
            ledger = replace(home, store=replace(home.store, repo_id=f"project:{self.project_id}"))

            def locked(cur: Any, _digest: str) -> dict[str, Any]:
                deps.lock_graph(cur)
                return {"contract_version": "project-1", "project_id": self.project_id, **effect(cur, deps)}

            try:
                return ledger._idempotent_write(
                    context, operation, dict(arguments), locked,
                    digest_binding={"project_id": self.project_id},
                )
            except deps.ProjectDependencyError as exc:
                raise ApplicationRejection(exc.code, str(exc), 409) from exc

    def _dep_application(self, repo_id: str) -> WorkApplication:
        application = next(m.application for m in self.members if m.origin_repo == repo_id)
        version = getattr(getattr(application, "store", None), "remote_schema_version", None)
        if (version or 0) < _project_dep_schema.SCHEMA_VERSION:
            raise ApplicationRejection(
                "owner-capability-unavailable",
                "dependencies between repositories require the PostgreSQL schema "
                f"{_project_dep_schema.SCHEMA_VERSION} owner",
                503,
            )
        return application

    @contextmanager
    def _dep_connection(self, application: WorkApplication, operation: str) -> Iterator[tuple[Any, Any]]:
        from . import project_deps  # Lazy: standalone SQLite needs no psycopg.

        if not application._ensure_postgres_runtime_available():
            raise application._runtime_unavailable()
        conn = application.store.conn
        status_before = _transaction_status(conn)
        try:
            with conn.cursor() as cur:
                yield project_deps, cur
        except ApplicationRejection:
            raise
        except Exception as exc:
            if not _is_postgres_connection_loss(exc, conn):
                raise
            application._discard_runtime_connection(conn)
            raise application._connection_lost(operation) from exc
        finally:
            if not getattr(conn, "closed", False):
                _end_transaction_opened_by_operation(conn, status_before)

    @staticmethod
    def _authorizes(context: InvocationContext, repo_id: str) -> bool:
        authorizes_repo = getattr(context.identity, "authorizes_repo", None)
        return callable(authorizes_repo) and bool(authorizes_repo(repo_id))

    def _binding(self) -> Mapping[str, Any]:
        binding = self.canonical_binding
        if binding is None:
            raise ApplicationRejection(
                "canonical-project-binding-required",
                "project aggregate is unavailable because no canonical server-side project binding is configured",
                503,
            )
        if binding.get("project_id") != self.project_id:
            raise ApplicationRejection(
                "canonical-project-binding-invalid",
                "canonical server-side project binding does not match the configured project",
                503,
            )
        if binding.get("backlog_repos") != [member.origin_repo for member in self.members]:
            raise ApplicationRejection(
                "canonical-project-binding-invalid",
                "canonical server-side project members do not match the configured aggregate members",
                503,
            )
        return binding

    def _require_member_authorization(self, context: InvocationContext) -> None:
        """Establish every aggregate read scope before any member is read."""
        authorizes_repo = getattr(context.identity, "authorizes_repo", None)
        if not callable(authorizes_repo):
            raise ApplicationRejection(
                "project-member-authorization-required",
                "project aggregate requires an identity with per-member repository authorization",
                403,
            )
        denied = [
            member.origin_repo for member in self.members
            if not authorizes_repo(member.origin_repo)
        ]
        if denied:
            raise ApplicationRejection(
                "project-member-unauthorized",
                "identity is not authorized for every project member: " + ", ".join(denied),
                403,
            )

    @staticmethod
    def _unavailable(member: ProjectMemberApplication, error: Exception) -> dict[str, Any]:
        if isinstance(error, ApplicationRejection):
            return {
                "origin_repo": member.origin_repo,
                "reason_code": error.code,
                "message": error.message,
            }
        return {
            "origin_repo": member.origin_repo,
            "reason_code": "member-read-unavailable",
            "message": "member repository aggregate is unavailable",
        }

    @staticmethod
    def _in_member_snapshot(member: ProjectMemberApplication, callback: Callable[[WorkApplication], dict[str, Any]]) -> dict[str, Any]:
        """Evaluate one member inside its own repeatable-read transaction.

        A project spans independently-versioned repositories, so there is no
        truthful global snapshot.  Each member result is nevertheless a
        complete point-in-time aggregate, matching the single-repository
        served context guarantee.
        """
        application = member.application
        snapshot = getattr(application.backend, "repeatable_read_snapshot", None)
        if callable(snapshot):
            with snapshot(application.store) as snapshot_store:
                return callback(replace(application, store=snapshot_store))
        return callback(application)

    def _context(
        self, arguments: Mapping[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        binding = self._binding()
        self._require_member_authorization(context)
        now = datetime.now(timezone.utc)
        snapshots: list[dict[str, Any]] = []
        repositories: list[dict[str, Any]] = []
        for member in self.members:
            try:
                def read(application: WorkApplication) -> dict[str, Any]:
                    sprint = application._resolve_sprint(
                        arguments.get("sprint_id"), prefer_backlog=True
                    )
                    return context_contract.build_context_contract(
                        application.store, sprint, now, backend=application.backend,
                        authorities=getattr(context.identity, "authorities", None),
                    )

                snapshot = self._in_member_snapshot(member, read)
            except Exception as error:  # one member must not erase usable peers
                repositories.append({**self._unavailable(member, error), "status": "unavailable"})
                continue
            tagged = _tag_project_records(snapshot, member.origin_repo)
            snapshots.append(tagged)
            repositories.append(
                {"origin_repo": member.origin_repo, "status": "ok", "context": tagged}
            )
        if not snapshots:
            raise ApplicationRejection(
                "project-scope-unavailable",
                "project scope has no resolvable member sprint",
                503,
            )
        summary_keys = (
            "total", "done", "active", "pending", "blocked", "stale", "ready",
            "waiting_on_dependencies", "active_reservations", "active_unreserved",
        )
        return {
            "contract_version": "project-1",
            "project": dict(binding),
            "summary": {key: sum(snapshot["summary"][key] for snapshot in snapshots) for key in summary_keys},
            "sprints": [snapshot["sprint"] for snapshot in snapshots],
            "active_reservations": [value for snapshot in snapshots for value in snapshot["active_reservations"]],
            "active_unreserved_items": [value for snapshot in snapshots for value in snapshot["active_unreserved_items"]],
            "conflicts": [value for snapshot in snapshots for value in snapshot["conflicts"]],
            "ready_items": [value for snapshot in snapshots for value in snapshot["ready_items"]],
            "blocked_items": [value for snapshot in snapshots for value in snapshot["blocked_items"]],
            "stale_items": [value for snapshot in snapshots for value in snapshot["stale_items"]],
            "recent_decisions": [value for snapshot in snapshots for value in snapshot["recent_decisions"]],
            "next_actions": [snapshot["next_action"] for snapshot in snapshots],
            "repositories": repositories,
        }

    def _sprints(
        self, arguments: Mapping[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        binding = self._binding()
        self._require_member_authorization(context)
        sprints: list[dict[str, Any]] = []
        repositories: list[dict[str, Any]] = []
        for member in self.members:
            try:
                payload = self._in_member_snapshot(
                    member,
                    lambda application: application._read_sprints(dict(arguments), object()),
                )
            except Exception as error:  # retain ordered partial results
                repositories.append({**self._unavailable(member, error), "status": "unavailable"})
                continue
            tagged = [{**sprint, "origin_repo": member.origin_repo} for sprint in payload["sprints"]]
            sprints.extend(tagged)
            repositories.append(
                {"origin_repo": member.origin_repo, "status": "ok", "sprints": tagged}
            )
        return {
            "contract_version": "project-1",
            "project": dict(binding),
            "sprints": sprints,
            "repositories": repositories,
        }

    def _items(
        self, arguments: Mapping[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        binding = self._binding()
        self._require_member_authorization(context)
        items: list[dict[str, Any]] = []
        repositories: list[dict[str, Any]] = []
        for member in self.members:
            try:
                payload = self._in_member_snapshot(
                    member,
                    lambda application: application._read_items(dict(arguments), object()),
                )
            except Exception as error:
                repositories.append(
                    {**self._unavailable(member, error), "status": "unavailable"}
                )
                continue
            tagged = [
                {**item, "origin_repo": member.origin_repo}
                for item in payload["items"]
            ]
            items.extend(tagged)
            repositories.append(
                {"origin_repo": member.origin_repo, "status": "ok", "items": tagged}
            )
        return {
            "contract_version": "project-1",
            "project": dict(binding),
            "items": items,
            "repositories": repositories,
        }

    def _batch(
        self, arguments: Mapping[str, Any], context: InvocationContext
    ) -> dict[str, Any]:
        raw_units = arguments.get("units")
        if not isinstance(raw_units, list) or not raw_units:
            raise ApplicationRejection(
                "invalid-project-batch", "units must be a non-empty array", 422
            )
        by_repo = {member.origin_repo: member.application for member in self.members}
        units: list[tuple[str, list[outbox.OutboxRecord]]] = []
        seen: set[str] = set()
        for raw in raw_units:
            unit = _required_mapping(raw, "unit")
            origin_repo = unit.get("origin_repo")
            if not isinstance(origin_repo, str) or origin_repo not in by_repo:
                raise ApplicationRejection(
                    "unknown-project-member",
                    f"unknown project member: {origin_repo!r}",
                    422,
                )
            if origin_repo in seen:
                raise ApplicationRejection(
                    "duplicate-project-member",
                    f"project batch repeats member {origin_repo!r}",
                    422,
                )
            seen.add(origin_repo)
            raw_records = unit.get("records")
            if not isinstance(raw_records, list) or not raw_records:
                raise ApplicationRejection(
                    "invalid-record-batch",
                    "unit records must be a non-empty array",
                    422,
                )
            records = [
                record_from_dict(_required_mapping(value, "record"))
                for value in raw_records
            ]
            units.append((origin_repo, records))
        declared_order = [member.origin_repo for member in self.members]
        supplied_order = [origin_repo for origin_repo, _records in units]
        expected_order = [
            origin_repo for origin_repo in declared_order if origin_repo in seen
        ]
        if supplied_order != expected_order:
            raise ApplicationRejection(
                "project-order-mismatch",
                "project batch units must follow declared member order",
                422,
            )
        if context.idempotency_key != project_batch_idempotency_key(units):
            raise ApplicationRejection(
                "idempotency-key-mismatch",
                "idempotency key must equal the canonical project-batch digest",
                422,
            )
        validated_units = []
        for origin_repo, records in units:
            application = by_repo[origin_repo]
            validated_records = [
                application._validate_record(record, context, SUPPORTED_BATCH_TYPES)
                for record in records
            ]
            validated_units.append((origin_repo, application, validated_records))

        results = []
        for origin_repo, application, records in validated_units:
            results.append(
                {
                    "origin_repo": origin_repo,
                    **application.apply_records(records, context),
                }
            )
        return {
            "contract_version": "project-batch-1",
            "project_id": self.project_id,
            "results": results,
        }
