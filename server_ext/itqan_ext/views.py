"""Server-side work item query, count, tree and relations for Plane Community (PMCP-26, PMCP-27).

Every view subclasses Plane's own BaseAPIView, so it gets the same API key authentication,
the same rate limit and the same ProjectEntityPermission (active project member) as /api/v1/.
Read only: nothing here writes.
"""

from __future__ import annotations

from django.db import connection
from django.db.models import Count, Q
from plane.api.views.base import BaseAPIView
from plane.app.permissions import ProjectEntityPermission, WorkspaceEntityPermission
from plane.db.models import Issue, IssueAssignee, IssueLabel, IssueRelation, Project
from rest_framework import status
from rest_framework.response import Response

from .params import (
    ParamError,
    assemble_tree,
    is_uuid,
    parse_depth,
    parse_filters,
    parse_group_by,
    parse_identifier,
    parse_paging,
    parse_search,
)

RELATION_PAIRS = {
    "blocked_by": "blocking",
    "relates_to": "relates_to",
    "duplicate": "duplicate",
    "start_before": "start_after",
    "finish_before": "finish_after",
    "implemented_by": "implements",
}


def error(code: str, message: str, http_status: int = status.HTTP_400_BAD_REQUEST, **extra) -> Response:
    return Response({"error": message, "code": code, **extra}, status=http_status)


class ItqanBaseView(BaseAPIView):
    permission_classes = [ProjectEntityPermission]

    def project(self, slug: str, project_id: str) -> Project | None:
        return Project.objects.filter(workspace__slug=slug, pk=project_id, archived_at__isnull=True).first()

    def resolve_issue_ids(self, project: Project, refs: list[str]) -> list[str]:
        """uuids pass through; PROJ-N is looked up in this project. Unknown PROJ-N raises."""
        ids: list[str] = []
        for ref in refs:
            if is_uuid(ref):
                ids.append(ref)
                continue
            parsed = parse_identifier(ref)
            if parsed is None or parsed[0] != project.identifier.upper():
                raise ParamError("parent", f"{ref!r} is not a work item of {project.identifier}")
            issue_id = (
                Issue.all_objects.filter(project=project, sequence_id=parsed[1], deleted_at__isnull=True)
                .values_list("id", flat=True)
                .first()
            )
            if issue_id is None:
                raise ParamError("parent", f"{ref} does not exist")
            ids.append(str(issue_id))
        return ids

    def filtered(self, project: Project, filters: dict) -> Issue.objects:
        qs = Issue.issue_objects.filter(project=project)
        for name, values in filters.items():
            if name == "state":
                qs = qs.filter(state_q(values))
            elif name == "state_not":
                qs = qs.exclude(state_q(values))
            elif name == "state_group":
                qs = qs.filter(state__group__in=values)
            elif name == "state_group_not":
                qs = qs.exclude(state__group__in=values)
            elif name in ("title", "text"):
                qs = qs.filter(words_q(name, values))
            elif name == "priority":
                qs = qs.filter(priority__in=values)
            elif name == "parent":
                qs = qs.filter(parent_id__in=self.resolve_issue_ids(project, values))
            elif name == "label":
                ids = [v for v in values if is_uuid(v)]
                names = [v for v in values if not is_uuid(v)]
                label_q = Q(label_issue__label_id__in=ids) if ids else Q(pk__in=[])
                for label_name in names:
                    label_q |= Q(label_issue__label__name__iexact=label_name)
                qs = qs.filter(label_q, label_issue__deleted_at__isnull=True)
            elif name == "assignee":
                ids = [v for v in values if is_uuid(v)]
                others = [v for v in values if not is_uuid(v)]
                a_q = Q(issue_assignee__assignee_id__in=ids) if ids else Q(pk__in=[])
                for other in others:
                    a_q |= Q(issue_assignee__assignee__email__iexact=other)
                    a_q |= Q(issue_assignee__assignee__display_name__iexact=other)
                qs = qs.filter(a_q, issue_assignee__deleted_at__isnull=True)
            elif name == "type_id":
                qs = qs.filter(type_id__in=values)
            elif name == "sequence_id":
                qs = qs.filter(sequence_id__in=values)
            elif name == "updated_before":
                qs = qs.filter(updated_at__lt=values)
            elif name == "updated_after":
                qs = qs.filter(updated_at__gt=values)
            elif name == "created_before":
                qs = qs.filter(created_at__lt=values)
            elif name == "created_after":
                qs = qs.filter(created_at__gt=values)
        return qs.distinct()


def words_q(where: str, words: list[str]) -> Q:
    """Any of the words, case ignored: in the name (title) or the name and description (text)."""
    q = Q(pk__in=[])
    for word in words:
        q |= Q(name__icontains=word)
        if where == "text":
            q |= Q(description_stripped__icontains=word)
    return q


def state_q(values: list[str]) -> Q:
    ids = [v for v in values if is_uuid(v)]
    q = Q(state_id__in=ids) if ids else Q(pk__in=[])
    for name in (v for v in values if not is_uuid(v)):
        q |= Q(state__name__iexact=name)
    return q


def compact_rows(project: Project | None, issue_ids: list) -> list[dict]:
    """Rows in the MCP's compact shape, labels and assignees included, in the order given.

    project=None for rows from several projects: each row then also carries its project.
    """
    if not issue_ids:
        return []
    base = {
        str(row["id"]): row
        for row in Issue.all_objects.filter(id__in=issue_ids).values(
            "id",
            "sequence_id",
            "name",
            "priority",
            "project_id",
            "project__identifier",
            "parent_id",
            "parent__sequence_id",
            "state_id",
            "state__name",
            "state__group",
            "type_id",
            "target_date",
            "start_date",
            "created_at",
            "updated_at",
        )
    }
    labels: dict[str, list[dict]] = {}
    for row in IssueLabel.objects.filter(issue_id__in=issue_ids, deleted_at__isnull=True).values(
        "issue_id", "label_id", "label__name"
    ):
        labels.setdefault(str(row["issue_id"]), []).append({"id": str(row["label_id"]), "name": row["label__name"]})
    assignees: dict[str, list[dict]] = {}
    for row in IssueAssignee.objects.filter(issue_id__in=issue_ids, deleted_at__isnull=True).values(
        "issue_id", "assignee_id", "assignee__display_name"
    ):
        assignees.setdefault(str(row["issue_id"]), []).append(
            {"id": str(row["assignee_id"]), "display_name": row["assignee__display_name"]}
        )
    rows = []
    for issue_id in issue_ids:
        row = base.get(str(issue_id))
        if row is None:
            continue
        key = str(row["id"])
        prefix = row["project__identifier"]
        extra = {"project": str(row["project_id"]), "project_identifier": prefix} if project is None else {}
        rows.append(
            {
                "id": key,
                "identifier": f"{prefix}-{row['sequence_id']}",
                **extra,
                "sequence_id": row["sequence_id"],
                "name": row["name"],
                "state": str(row["state_id"]) if row["state_id"] else None,
                "state_name": row["state__name"],
                "state_group": row["state__group"],
                "priority": row["priority"],
                "parent": str(row["parent_id"]) if row["parent_id"] else None,
                "parent_identifier": (f"{prefix}-{row['parent__sequence_id']}" if row["parent__sequence_id"] else None),
                "type_id": str(row["type_id"]) if row["type_id"] else None,
                "labels": labels.get(key, []),
                "assignees": assignees.get(key, []),
                "start_date": row["start_date"],
                "target_date": row["target_date"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
    return rows


class WorkItemQueryEndpoint(ItqanBaseView):
    """GET .../work-items/query/ : filters run in SQL, compact rows, offset cursor."""

    def get(self, request, slug, project_id):
        project = self.project(slug, project_id)
        if project is None:
            return error("project_not_found", "Project not found", status.HTTP_404_NOT_FOUND)
        try:
            filters = parse_filters(request.query_params.dict())
            per_page, offset, order_by = parse_paging(request.query_params.dict())
            qs = self.filtered(project, filters)
        except ParamError as exc:
            return error("invalid_param", str(exc), param=exc.param)
        total = qs.count()
        ids = list(qs.order_by(order_by, "-sequence_id").values_list("id", flat=True)[offset : offset + per_page])
        next_offset = offset + per_page
        return Response(
            {
                "total_count": total,
                "count": len(ids),
                "next_cursor": str(next_offset) if next_offset < total else None,
                "filters_applied": sorted(filters),
                "results": compact_rows(project, ids),
            }
        )


class WorkItemCountEndpoint(ItqanBaseView):
    """GET .../work-items/count/ : same filters, grouped counts."""

    def get(self, request, slug, project_id):
        project = self.project(slug, project_id)
        if project is None:
            return error("project_not_found", "Project not found", status.HTTP_404_NOT_FOUND)
        params = request.query_params.dict()
        try:
            filters = parse_filters(params)
            group_by = parse_group_by(params)
            qs = self.filtered(project, filters)
        except ParamError as exc:
            return error("invalid_param", str(exc), param=exc.param)
        ids = list(qs.values_list("id", flat=True))
        groups: list[dict] = []
        if group_by in ("state", "state_group", "priority", "parent"):
            field = {
                "state": "state__name",
                "state_group": "state__group",
                "priority": "priority",
                "parent": "parent__sequence_id",
            }[group_by]
            for row in Issue.all_objects.filter(id__in=ids).values(field).annotate(n=Count("id")).order_by("-n"):
                key = row[field]
                if group_by == "parent" and key is not None:
                    key = f"{project.identifier}-{key}"
                groups.append({"key": key, "count": row["n"]})
        elif group_by == "label":
            for row in (
                IssueLabel.objects.filter(issue_id__in=ids, deleted_at__isnull=True)
                .values("label__name")
                .annotate(n=Count("issue_id", distinct=True))
                .order_by("-n")
            ):
                groups.append({"key": row["label__name"], "count": row["n"]})
        else:
            for row in (
                IssueAssignee.objects.filter(issue_id__in=ids, deleted_at__isnull=True)
                .values("assignee__display_name")
                .annotate(n=Count("issue_id", distinct=True))
                .order_by("-n")
            ):
                groups.append({"key": row["assignee__display_name"], "count": row["n"]})
        return Response({"total_count": len(ids), "group_by": group_by, "groups": groups})


TREE_SQL = """
WITH RECURSIVE t(id, depth, path) AS (
    SELECT i.id, 1, ARRAY[i.id]
    FROM issues i
    WHERE i.parent_id = %(root)s AND i.project_id = %(project)s AND i.deleted_at IS NULL
  UNION ALL
    SELECT i.id, t.depth + 1, t.path || i.id
    FROM issues i
    JOIN t ON i.parent_id = t.id
    WHERE i.project_id = %(project)s AND i.deleted_at IS NULL
      AND NOT i.id = ANY(t.path) AND t.depth < %(depth)s
)
SELECT id, MIN(depth) FROM t GROUP BY id
"""


class WorkItemTreeEndpoint(ItqanBaseView):
    """GET .../work-items/<ref>/tree/ : every descendant, totals, not-done ids, blocked_by."""

    def get(self, request, slug, project_id, ref):
        project = self.project(slug, project_id)
        if project is None:
            return error("project_not_found", "Project not found", status.HTTP_404_NOT_FOUND)
        try:
            depth = parse_depth(request.query_params.dict())
            root_id = self.resolve_issue_ids(project, [ref])[0]
        except ParamError as exc:
            return error("invalid_param", str(exc), param=exc.param)
        with connection.cursor() as cursor:
            cursor.execute(TREE_SQL, {"root": root_id, "project": str(project.id), "depth": depth})
            depth_of = {str(row[0]): row[1] for row in cursor.fetchall()}
        rows = compact_rows(project, list(depth_of))
        for row in rows:
            row["depth"] = depth_of[row["id"]]
        blocked_by: dict[str, list[str]] = {}
        for rel in IssueRelation.objects.filter(
            issue_id__in=list(depth_of), relation_type="blocked_by", deleted_at__isnull=True
        ).values("issue_id", "related_issue__sequence_id", "related_issue__project__identifier"):
            blocked_by.setdefault(str(rel["issue_id"]), []).append(
                f"{rel['related_issue__project__identifier']}-{rel['related_issue__sequence_id']}"
            )
        root = compact_rows(project, [root_id])
        body = assemble_tree(root_id, rows, blocked_by)
        body["root"] = root[0] if root else {"id": root_id}
        return Response(body)


class WorkItemRelationsEndpoint(ItqanBaseView):
    """GET .../work-items/<ref>/relations/ : every relation both ways, named from this item's side."""

    def get(self, request, slug, project_id, ref):
        project = self.project(slug, project_id)
        if project is None:
            return error("project_not_found", "Project not found", status.HTTP_404_NOT_FOUND)
        try:
            issue_id = self.resolve_issue_ids(project, [ref])[0]
        except ParamError as exc:
            return error("invalid_param", str(exc), param=exc.param)
        out: dict[str, list[dict]] = {}
        rels = IssueRelation.objects.filter(
            Q(issue_id=issue_id) | Q(related_issue_id=issue_id), deleted_at__isnull=True
        ).values(
            "relation_type",
            "issue_id",
            "issue__sequence_id",
            "issue__project__identifier",
            "issue__state__name",
            "issue__state__group",
            "issue__name",
            "related_issue_id",
            "related_issue__sequence_id",
            "related_issue__project__identifier",
            "related_issue__state__name",
            "related_issue__state__group",
            "related_issue__name",
        )
        for rel in rels:
            forward = rel["relation_type"]
            if str(rel["issue_id"]) == str(issue_id):
                kind, side = forward, "related_issue"
            else:
                kind, side = RELATION_PAIRS.get(forward, forward), "issue"
            out.setdefault(kind, []).append(
                {
                    "id": str(rel[f"{side}_id"]),
                    "identifier": f"{rel[f'{side}__project__identifier']}-{rel[f'{side}__sequence_id']}",
                    "name": rel[f"{side}__name"],
                    "state_name": rel[f"{side}__state__name"],
                    "state_group": rel[f"{side}__state__group"],
                }
            )
        return Response({"id": issue_id, "relations": out})


class WorkItemSearchEndpoint(BaseAPIView):
    """GET /api/v1/itqan/workspaces/<slug>/work-items/search/ : words across every project.

    Only projects the caller is an active member of are searched, the same rule as Plane's own
    issue search. Every match is returned, paged, with totals by project and state group.
    """

    permission_classes = [WorkspaceEntityPermission]

    def get(self, request, slug):
        params = request.query_params.dict()
        try:
            search = parse_search(params)
            per_page, offset, order_by = parse_paging(
                {k: params[k] for k in ("per_page", "cursor", "order_by") if k in params}
            )
        except ParamError as exc:
            return error("invalid_param", str(exc), param=exc.param)
        projects = Project.objects.filter(
            workspace__slug=slug,
            archived_at__isnull=True,
            project_projectmember__member=request.user,
            project_projectmember__is_active=True,
        )
        wanted = search.get("project")
        if wanted:
            ids = [v for v in wanted if is_uuid(v)]
            idents = [v.upper() for v in wanted if not is_uuid(v)]
            projects = projects.filter(Q(pk__in=ids) | Q(identifier__in=idents))
        where = "text" if "text" in search else "title"
        qs = Issue.issue_objects.filter(project__in=projects.values("id")).filter(words_q(where, search[where]))
        if "state_group" in search:
            qs = qs.filter(state__group__in=search["state_group"])
        if "state_group_not" in search:
            qs = qs.exclude(state__group__in=search["state_group_not"])
        qs = qs.distinct()
        total = qs.count()
        by_project = {
            row["project__identifier"]: row["n"]
            for row in qs.values("project__identifier").annotate(n=Count("id")).order_by("-n")
        }
        by_group = {
            row["state__group"]: row["n"] for row in qs.values("state__group").annotate(n=Count("id")).order_by("-n")
        }
        ids = list(qs.order_by(order_by, "-sequence_id").values_list("id", flat=True)[offset : offset + per_page])
        next_offset = offset + per_page
        return Response(
            {
                "total_count": total,
                "count": len(ids),
                "next_cursor": str(next_offset) if next_offset < total else None,
                "words": search[where],
                "searched": where,
                "by_project": by_project,
                "by_state_group": by_group,
                "results": compact_rows(None, ids),
            }
        )


class PingEndpoint(BaseAPIView):
    """GET /api/v1/itqan/ping/ : lets the MCP detect the add-on once per session."""

    def get(self, request):
        return Response(
            {
                "itqan_ext": True,
                "version": 2,
                "features": ["query", "count", "tree", "relations", "words", "search"],
            }
        )
