-- Upgrade an EXISTING operator-managed database explicitly.
-- Run with psql -f (autocommit), NOT inside BEGIN/a transaction wrapper.
-- CONCURRENTLY permits normal reads/writes while each index is built.
-- No records are deleted, expired, or rewritten by this script.
CREATE INDEX CONCURRENTLY IF NOT EXISTS maya_test_alert_retained_idx
    ON public.maya_test_alert_attempts (key) WHERE state != 'archived';
CREATE INDEX CONCURRENTLY IF NOT EXISTS maya_test_alert_unresolved_idx
    ON public.maya_test_alert_attempts (key) INCLUDE (state)
    WHERE state IN ('pending', 'uncertain');
CREATE INDEX CONCURRENTLY IF NOT EXISTS maya_test_alert_completed_idx
    ON public.maya_test_alert_attempts (completed_at) WHERE state = 'completed';
CREATE INDEX CONCURRENTLY IF NOT EXISTS maya_test_alert_archived_idx
    ON public.maya_test_alert_attempts (key) WHERE state = 'archived';
