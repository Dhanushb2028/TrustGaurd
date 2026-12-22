-- 0003: TrustGuard's own models.
--
-- * Rule generation is done by TrustGuard Rule Intelligence, which runs inside TrustGuard.
--   Rows written by earlier versions keep the generator name they were recorded with.
-- * TrustGuard Sentinel second-opinion models are versioned per institution. A model is
--   trained as a candidate and becomes the active (champion) model only through an approval
--   by a senior analyst or admin, enforced here as well as in the service.

ALTER TABLE generation_runs DROP CONSTRAINT IF EXISTS generation_runs_generator_check;
ALTER TABLE generation_runs ADD CONSTRAINT generation_runs_generator_check
    CHECK (generator IN ('inhouse', 'mock', 'claude'));   -- 'claude' only on rows written before 0003
COMMENT ON COLUMN generation_runs.prompt IS
    'Analysis report written by the generator (data profile and statistics only, never raw PII)';

CREATE TABLE model_versions (
    tenant_id      UUID NOT NULL REFERENCES tenants (tenant_id),
    model_id       UUID NOT NULL,
    family         TEXT NOT NULL CHECK (family IN ('sentinel')),
    version        INTEGER NOT NULL CHECK (version >= 1),
    status         TEXT NOT NULL CHECK (status IN ('candidate', 'active', 'retired', 'rejected')),
    artifact       BYTEA NOT NULL,
    sha256         TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    metrics        JSONB NOT NULL DEFAULT '{}'::jsonb,
    comparison     JSONB NOT NULL DEFAULT '{}'::jsonb,  -- challenger vs champion on the same held-out data
    trigger        TEXT NOT NULL,
    created_by     TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    approved_by    UUID,
    approver_role  TEXT,
    approved_at    TIMESTAMPTZ,
    decision_note  TEXT,
    activated_at   TIMESTAMPTZ,
    retired_at     TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, model_id),
    UNIQUE (tenant_id, family, version),
    FOREIGN KEY (tenant_id, approved_by) REFERENCES users (tenant_id, user_id),
    CONSTRAINT active_needs_approval CHECK (status <> 'active' OR approved_by IS NOT NULL)
);
CREATE UNIQUE INDEX model_versions_one_active ON model_versions (tenant_id, family) WHERE status = 'active';

CREATE FUNCTION model_versions_check() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public
AS $$
DECLARE
    u users%ROWTYPE;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'candidate' THEN
            RAISE EXCEPTION 'a new model version starts as a candidate' USING ERRCODE = 'check_violation';
        END IF;
        IF encode(sha256(NEW.artifact), 'hex') <> NEW.sha256 THEN
            RAISE EXCEPTION 'model artifact does not match its SHA-256 digest' USING ERRCODE = 'check_violation';
        END IF;
    ELSE
        IF NEW.artifact IS DISTINCT FROM OLD.artifact OR NEW.sha256 IS DISTINCT FROM OLD.sha256
           OR NEW.metrics IS DISTINCT FROM OLD.metrics OR NEW.version IS DISTINCT FROM OLD.version
           OR NEW.family IS DISTINCT FROM OLD.family THEN
            RAISE EXCEPTION 'model versions are immutable: train a new version instead' USING ERRCODE = 'check_violation';
        END IF;
        IF OLD.status IN ('rejected') AND NEW.status <> OLD.status THEN
            RAISE EXCEPTION 'a rejected model cannot be revived: train a new version' USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    -- Going live needs an approver who is an active senior analyst or admin of this institution.
    IF NEW.status = 'active' AND (TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM 'active') THEN
        SELECT * INTO u FROM users WHERE tenant_id = NEW.tenant_id AND user_id = NEW.approved_by;
        IF NOT FOUND OR NOT u.active THEN
            RAISE EXCEPTION 'model approval refused: approver is not an active user of this institution'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF u.role NOT IN ('senior_analyst', 'admin') THEN
            RAISE EXCEPTION 'model approval refused: role % may not approve models', u.role
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.approver_role := u.role;
        NEW.approved_at := now();
        NEW.activated_at := now();
    END IF;
    IF NEW.status = 'retired' AND NEW.retired_at IS NULL THEN
        NEW.retired_at := now();
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER model_versions_check BEFORE INSERT OR UPDATE ON model_versions
FOR EACH ROW EXECUTE FUNCTION model_versions_check();

ALTER TABLE model_versions ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON model_versions USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());

GRANT SELECT, INSERT ON model_versions TO trustguard_app;
GRANT UPDATE (status, approved_by, decision_note, retired_at, comparison) ON model_versions TO trustguard_app;
-- Deliberately absent: DELETE, and UPDATE of the artifact, digest, metrics or version.
