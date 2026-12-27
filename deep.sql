-- Apply once per dedicated database before enabling deep processing.
BEGIN;
CREATE TABLE clean_results (
    message bigint NOT NULL REFERENCES messages(id),
    owner_id text NOT NULL REFERENCES identity_guard,
    version text NOT NULL, model text NOT NULL, report jsonb NOT NULL,
    updated timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(message,version)
);
CREATE INDEX parent_lookup ON messages(owner_id,(item->>'message_id'));
GRANT SELECT,INSERT,UPDATE ON clean_results TO :role;
CREATE TABLE file_readings (
    owner_id text NOT NULL REFERENCES identity_guard,
    digest text NOT NULL, format text NOT NULL, model text NOT NULL, version text NOT NULL,
    reading jsonb NOT NULL, checksum text NOT NULL, valid boolean NOT NULL DEFAULT true, created timestamptz DEFAULT now(),
    PRIMARY KEY(owner_id,digest,format,model,version)
);
GRANT SELECT,INSERT,UPDATE ON file_readings TO :role;
CREATE TABLE attachment_results (
    owner_id text NOT NULL REFERENCES identity_guard, message bigint NOT NULL REFERENCES messages(id),
    version text NOT NULL, fingerprint text NOT NULL, attachment_id text NOT NULL,
    report jsonb NOT NULL, updated timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(owner_id,message,version,fingerprint,attachment_id)
);
GRANT SELECT,INSERT,UPDATE ON attachment_results TO :role;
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
