-- Apply once per dedicated database before enabling deep processing.
BEGIN;
CREATE TABLE deep_results (
    message bigint NOT NULL REFERENCES messages(id),
    owner_id text NOT NULL REFERENCES identity_guard,
    version text NOT NULL, model text NOT NULL, fingerprint text NOT NULL,
    state text NOT NULL CHECK (state IN ('complete','partial','review')),
    report jsonb NOT NULL, updated timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(message,version)
);
CREATE INDEX deep_scope ON deep_results(owner_id,version,fingerprint);
GRANT SELECT,INSERT,UPDATE ON deep_results TO :role;
COMMIT;
