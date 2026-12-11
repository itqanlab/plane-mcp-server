# itqan_ext: our Plane server add-on

Read-only endpoints on our self-hosted Plane (Community, tasks.itqanlab.com) for what the
free edition's API can't do: filter in SQL, count, walk an epic tree, and read blocked-by.
Tickets: PMCP-26 (query, count, deploy), PMCP-27 (tree, relations), PMCP-28 (words, search). The MCP uses it through
`plane_mcp/toolkit/itqan_ext.py` (PMCP-25).

## Endpoints

All under `/api/v1/itqan/`, with the same API key auth, rate limit and project-member
permission as Plane's own `/api/v1/`. `<p>` = `workspaces/<slug>/projects/<project_id>/work-items`.

| GET | What |
|---|---|
| `ping/` | `{"itqan_ext": true, ...}`. A stock Plane answers 404 |
| `<p>/query/` | filters: `title`, `text` (any of the comma-separated words, case ignored; text also reads the description), `state`, `state_not`, `state_group`, `state_group_not`, `priority`, `parent` (uuid or PROJ-N), `label`, `assignee`, `type_id`, `sequence_id`, `updated_before/after`, `created_before/after`. Lists are comma separated. `order_by`, `per_page` (max 500), `cursor` (offset). An unknown parameter is a 400, never ignored |
| `<p>/count/` | same filters, `group_by` state, state_group, priority, parent, label, assignee |
| `workspaces/<slug>/work-items/search/` | `q` (words, any of them), `in` (title or text), `project` (uuids or identifiers), `state_group`, `state_group_not`, paging. Only projects the caller is an active member of. Totals by project and state group |
| `<p>/<ref>/tree/` | every descendant (recursive SQL, max depth 10), totals by state and group, not-done ids, `blocked_by` per item |
| `<p>/<ref>/relations/` | every relation both ways, named from this item's side |

## How it is loaded (no Plane file edited)

In the Plane compose (Dokploy, project `tasks`), api service only:

```yaml
volumes:
  - /opt/plane-ext/itqan_ext:/code/itqan_ext:ro
environment:
  DJANGO_SETTINGS_MODULE: itqan_ext.settings
```

`settings.py` imports Plane's production settings and sets `ROOT_URLCONF` to `root_urls.py`,
which puts our URLs in front of Plane's own, unchanged.

## Deploy a change

```bash
rsync -a --delete --exclude __pycache__ server_ext/itqan_ext/ root@95.217.154.151:/opt/plane-ext/itqan_ext/
ssh root@95.217.154.151 'docker restart compose-override-redundant-firewall-m8qsde-api-1'
```

## Roll back

Remove the volume line and the env var from the api service in Dokploy, redeploy. Plane is
back to stock; the MCP sees the 404 on `ping/` and uses its old paths.

## After a Plane upgrade

The add-on imports `plane.settings.production`, `plane.urls`, `plane.api.views.base.BaseAPIView`,
`plane.app.permissions.ProjectEntityPermission` and the models `Issue`, `IssueLabel`,
`IssueAssignee`, `IssueRelation`, `Project`. If the api container fails to start after an
upgrade, roll back first, then fix the import. Check that `ping/` answers 200 with a key and
that `tree/` on a known epic matches the web UI.
