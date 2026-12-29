"""uv run --no-project --with pgserver --with-requirements requirements.txt --with-requirements requirements-render.txt python -m tests.isolated_pg"""

import json
import os
import tempfile
import unittest
from pathlib import Path

import pgserver
import psycopg


def main():
    pg = pgserver.get_server(tempfile.mkdtemp(), cleanup_mode="delete")
    configs = {}
    for name, aid in [
        ("trial_a", "a"),
        ("trial_b", "b"),
        ("deep_trial", "a"),
        ("clean_trial", "a"),
        ("pipeline_trial", "a"),
        ("annotation_trial", "a"),
    ]:
        with psycopg.connect(pg.get_uri(), autocommit=True) as admin:
            for stmt in [
                f"CREATE DATABASE {name}",
                f"CREATE ROLE {name} LOGIN",
                f"REVOKE CONNECT ON DATABASE {name} FROM public",
                f"GRANT CONNECT ON DATABASE {name} TO {name}",
            ]:
                admin.execute(stmt)
        with psycopg.connect(pg.get_uri(name), autocommit=True) as db:
            if name == 'clean_trial':
                # test_original_before_ai creates and drops a synthetic custody table.
                db.execute('GRANT CREATE ON SCHEMA public TO clean_trial')
            for path in ["vault.sql", "deep.sql"]:
                db.execute(
                    Path(path)
                    .read_text()
                    .replace(":role", name)
                    .replace(":'aid'", repr(aid))
                )
            cfg = {
                "owner": aid,
                "pg": {
                    "host": db.info.host,
                    "port": db.info.port,
                    "dbname": name,
                    "user": name,
                },
                "r2": {},
            }
            if name.startswith("trial"):
                configs[aid] = cfg
            else:
                os.environ[name.upper()] = json.dumps(
                    dict(cfg, deep_enabled=True, clean_enabled=True)
                )
    os.environ["VAULT_TRIAL"] = json.dumps(configs)
    tests = unittest.defaultTestLoader.discover("tests")
    raise SystemExit(not unittest.TextTestRunner().run(tests).wasSuccessful())


if __name__ == "__main__":
    main()
