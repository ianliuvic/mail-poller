-- Run as the database owner with psql -v role=... -v aid=... once per account.
BEGIN;
CREATE TABLE identity_guard(owner_id text PRIMARY KEY);
INSERT INTO identity_guard VALUES (:'aid');
CREATE TABLE cursors(folder text PRIMARY KEY, epoch bigint NOT NULL, high_uid bigint NOT NULL, checked timestamptz DEFAULT now());
CREATE TABLE messages(
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 owner_id text NOT NULL REFERENCES identity_guard, folder text NOT NULL, epoch bigint NOT NULL, uid bigint NOT NULL,
 live boolean NOT NULL, direction text NOT NULL, header bytea, item jsonb, fingerprint text, result jsonb,
 model text, rules text, disposition text, objects jsonb, captured timestamptz DEFAULT now(),
 UNIQUE(owner_id,folder,epoch,uid));
CREATE INDEX thread_ids ON messages USING gin ((item->'thread'));
CREATE INDEX analysis_cache ON messages(fingerprint) WHERE result IS NOT NULL;
CREATE TABLE jobs(message bigint REFERENCES messages, stage text NOT NULL, state text NOT NULL DEFAULT 'pending',
 attempts integer NOT NULL DEFAULT 0, due timestamptz NOT NULL DEFAULT now(), error text, PRIMARY KEY(message,stage));
CREATE INDEX ready ON jobs(stage,due) WHERE state='pending';
CREATE TABLE incidents(folder text,epoch bigint,reason text, recorded timestamptz DEFAULT now(),PRIMARY KEY(folder,epoch,reason));
GRANT SELECT ON identity_guard TO :role;
GRANT SELECT,INSERT,UPDATE ON messages,cursors,jobs,incidents TO :role;
COMMIT;
