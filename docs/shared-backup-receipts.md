# Workspace backup status on separately hosted dashboards

The default remains a local receipt. Opt in to a **dedicated, durable PostgreSQL
receipt store** when the dashboard and workspace have different disks. This does
not move application data, test-email reservations, backup email claims, history,
or review archives. It does not run a backup from the dashboard.

## Provision once, explicitly

Use a persistent PostgreSQL database whose backups and availability you manage.
Do not reuse an application's owner login. The schema script creates only a
dedicated schema, two NOLOGIN permission roles, and one initially empty row.
It intentionally fails on existing objects instead of dropping or replacing them.

Run as the database owner, with an opaque stable workspace identifier (not a
secret), and the exact GitHub repository used by the workspace watcher:

```sh
psql "$RECEIPT_PROVISIONING_DATABASE_URL" -X \
  -v backup_origin=maya_workspace \
  -v backup_repository=tbo44/AutismLLM \
  -v backup_writer_role=maya_workspace_backup_writer \
  -v backup_reader_role=maya_workspace_backup_reader \
  -f scripts/backup_receipt_schema.sql
```

Create two **different login accounts** through the database's secure
administration interface. Grant `maya_workspace_backup_writer` to the workspace login
and `maya_workspace_backup_reader` to the dashboard login. Both must inherit their role.
Neither runtime login should own the database/schema/table, have superuser,
role-creation or bypass-RLS access, or membership in the other role.
Do not give the dashboard login other database mutation privileges.
The reader only needs CONNECT to this database, USAGE on the dedicated schema,
and SELECT on its one table. The writer has SELECT and UPDATE on outcome fields
only; it cannot change workspace/repository/branch binding, create rows, or delete.
Revoke any broad default/public privileges on this dedicated database (including
CREATE on `public` and database CREATE/TEMPORARY) as appropriate for your server.

The seeded workspace, repository and `main` branch bind the store to **one**
workspace. Do not reuse a store for another workspace, including a fork; provision
a separate database and unique permission/login role names for each store on the
same cluster. Choose a new unique origin for a fork. A wrong binding must
remain unknown, not be repaired automatically. Only an operator may change it.

## Configure each process

Set these non-secret values identically on the workspace and each dashboard:

```text
GITHUB_BACKUP_RECEIPT_BACKEND=postgres
GITHUB_BACKUP_ORIGIN=maya_workspace
GITHUB_BACKUP_REPOSITORY=tbo44/AutismLLM
GITHUB_BACKUP_BRANCH=main
```

Supply connection URLs through the secure secret configuration:

| Instance | Secret | Permissions |
| --- | --- | --- |
| Workspace GitHub Sync watcher | `GITHUB_BACKUP_RECEIPT_WRITE_DATABASE_URL` | writer login |
| Each hosted dashboard | `GITHUB_BACKUP_RECEIPT_READ_DATABASE_URL` | reader login |

Use TLS with verified server identity (`sslmode=verify-full` plus your provider's
CA setup) for remote PostgreSQL. Do not put credentials in source control,
commands typed into shared logs, receipt fields, or staff-visible errors.
**Do not copy the writer URL or GitHub OAuth credentials to hosted dashboards.**
A process configured for reading never uses the writer URL, even if present.
An owner/writer login supplied as the reader is rejected. Dashboard queries run
in read-only transactions with bounded connection, statement, and lock waits.

Set `GITHUB_BACKUP_MONITOR_ENABLED=false` on separately hosted servers, unless
they also deliberately share the *local* workspace receipt and email-claim disk.
The existing email watchdog and backup email history remain local; the shared
receipt transport does not make email claims cross-instance. The workspace
watcher's existing result-triggered alerts remain unchanged. This option is not
an independent outage alert if both watcher and dashboard stop.

Restart the relevant processes after configuration. No configuration is enabled
or database provisioned automatically by installing this code.

## What staff see and how to verify

After the workspace watcher next verifies GitHub main, an authenticated dashboard
on an unrelated disk shows **Source: shared workspace receipt (read-only)**, the
backed-up workspace commit and the verified combined remote tip. They may differ
when GitHub-only history was safely merged. No deployment commit is substituted.
Only committed workspace main is backed up, never unfinished edits.

The watcher publishes each locally saved success or failure. The database retains
the previous success across failures and previous failure across recovery, even
if the workspace's local receipt disk is replaced. Older/duplicate event
timestamps cannot overwrite newer outcomes. A fresh transport operation does
**not** refresh the GitHub verification timestamp. Verification older than
15 minutes or in the future is explicitly stale.

Before a matching receipt arrives, status is unknown. Missing/malformed
configuration, database outage, denied permissions, malformed data, and wrong
binding never fall back to a dashboard-local or deployment receipt. Errors use
fixed safe text. Publication failure does not undo a verified GitHub backup or
renew OAuth; the watcher logs a fixed warning, and an old shared receipt ages
out. The next normal watcher verification retries publication (normally within
five minutes). This does not promise an immediate remote failure signal during
a store outage.

Acceptance checks after configuration:

1. Wait for a workspace verification; compare the displayed workspace hash with
   that watcher's receipt, not the hosted deployment's HEAD.
2. Open the dashboard from a separate server/disk and reload; it must show that
   same workspace hash without requiring a writer credential.
3. With a mismatching workspace ID or unreachable store, it must show unknown
   or unavailable, not local success.
4. Stop the watcher long enough for the 15-minute window to expire; the existing
   verification becomes stale. Restart it to recover.

Local mode is selected by omitting `GITHUB_BACKUP_RECEIPT_BACKEND` or setting it
to `local`. Switching back is an explicit operator choice: the panel then labels
its source local and cannot prove the status of another workspace disk.
