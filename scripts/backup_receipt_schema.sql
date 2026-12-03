-- Run explicitly with psql as a database owner on a dedicated durable database.
-- Required psql variables: backup_origin, backup_repository,
-- backup_writer_role, backup_reader_role (unique per store on this cluster).
-- No runtime schema creation, application-data migration, or secrets in receipts.
\set ON_ERROR_STOP on
BEGIN;
CREATE ROLE :"backup_writer_role" NOLOGIN;
CREATE ROLE :"backup_reader_role" NOLOGIN;
CREATE SCHEMA maya_backup_receipt;
REVOKE ALL ON SCHEMA maya_backup_receipt FROM PUBLIC;
CREATE TABLE maya_backup_receipt.receipt (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    origin text NOT NULL CHECK (origin ~ '^[A-Za-z0-9_-]{1,100}$'),
    repository text NOT NULL CHECK (repository ~ '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'),
    branch text NOT NULL CHECK (branch = 'main'),
    outcome text CHECK (outcome IN ('success', 'failure')),
    success_at timestamptz,
    workspace_commit text CHECK (workspace_commit ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
    remote_tip text CHECK (remote_tip ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
    failure_at timestamptz,
    failure_category text CHECK (failure_category IN
        ('authorization', 'conflict', 'remote_changed', 'verification', 'sync')),
    CHECK ((success_at IS NULL AND workspace_commit IS NULL AND remote_tip IS NULL)
        OR (success_at IS NOT NULL AND workspace_commit IS NOT NULL AND remote_tip IS NOT NULL)),
    CHECK ((failure_at IS NULL) = (failure_category IS NULL)),
    CHECK (outcome IS DISTINCT FROM 'success' OR success_at IS NOT NULL),
    CHECK (outcome IS DISTINCT FROM 'failure' OR failure_at IS NOT NULL)
);
INSERT INTO maya_backup_receipt.receipt (origin, repository, branch)
VALUES (:'backup_origin', :'backup_repository', 'main');
REVOKE ALL ON maya_backup_receipt.receipt FROM PUBLIC;
GRANT USAGE ON SCHEMA maya_backup_receipt TO :"backup_reader_role", :"backup_writer_role";
GRANT SELECT ON maya_backup_receipt.receipt TO :"backup_reader_role", :"backup_writer_role";
GRANT UPDATE (outcome, success_at, workspace_commit, remote_tip, failure_at, failure_category)
    ON maya_backup_receipt.receipt TO :"backup_writer_role";
COMMIT;
