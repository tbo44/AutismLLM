-- Apply explicitly to the chosen PostgreSQL database before enabling the backend.
-- No other application data is moved or modified.
CREATE TABLE IF NOT EXISTS public.maya_test_alert_attempts (
    key TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('pending', 'uncertain', 'completed', 'archived')),
    result JSONB,
    completed_at DOUBLE PRECISION,
    CHECK (state != 'completed' OR (result IS NOT NULL AND completed_at IS NOT NULL)),
    CHECK (state != 'archived' OR result IS NOT NULL)
);

-- Partial indexes keep operational scans independent of permanent archives.
CREATE INDEX IF NOT EXISTS maya_test_alert_retained_idx
    ON public.maya_test_alert_attempts (key) WHERE state != 'archived';
CREATE INDEX IF NOT EXISTS maya_test_alert_unresolved_idx
    ON public.maya_test_alert_attempts (key) INCLUDE (state)
    WHERE state IN ('pending', 'uncertain');
CREATE INDEX IF NOT EXISTS maya_test_alert_completed_idx
    ON public.maya_test_alert_attempts (completed_at) WHERE state = 'completed';
CREATE INDEX IF NOT EXISTS maya_test_alert_archived_idx
    ON public.maya_test_alert_attempts (key) WHERE state = 'archived';
