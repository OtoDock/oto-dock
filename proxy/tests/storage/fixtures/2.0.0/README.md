# A database 2.0.0 wrote

The fixtures of `tests/storage/test_restore_from_2_0_0.py`. They were made by 2.0.0's own code, so a
test of a 2.0.0 install's first start on this release never reads values today's code locked.

- `schema-2.0.0.sql`: the schema 2.0.0 makes, `pg_dump --schema-only --no-owner --no-privileges` of a
  database its `init_schema` and `run_migrations` made, with the dump's own version lines and its
  `\restrict` lines left out.
- `rows-2.0.0.json`: every row of that database's tables that hold a stored secret, with the rows they
  need (`schema_meta`, `users`, `user_credentials`, `infra_credentials`, `mcp_instances`,
  `execution_layer_subscriptions`, `pinned_apps`, `app_secrets`, `oauth_client_registrations`,
  `webhook_subscriptions`, `remote_machines` and `platform_settings`), as literals. The secrets in them
  were locked by 2.0.0's `credential_store` under the test's `FIXTURE_JWT`, and its start's check wrote
  the record of the keys and the secret floor.
- `make.sh`: makes both files again.

What they hold, each written through 2.0.0's own functions: a value in every one of the twelve places of
`credential_keys.ENCRYPTED_PLACES` (two-step sign-in and its recovery codes, a tool instance, an engine
sign-in, a person's tool account, two shared account fields, an app secret, an OAuth client's secret and
its registration token, a webhook's signing secret, a machine's browser token, the mail password and the
Turnstile secret), and the rows 2.0.0 leaves without a secret (a tool instance with no field, an engine
subscription with no sign-in, an OAuth client with neither secret). Every value is synthetic.

To make them again, from a checkout with the server's venv and the test server up:

```
TEST_DATABASE_URL=postgresql://otodock:otodock@localhost:5433/<a name holding test> \
  bash proxy/tests/storage/fixtures/2.0.0/make.sh <2.0.0's revision> <a scratch folder>
```

The revision is release 2.0.0's source: the tag `v2.0.0`, or `5a8ab405c`, the commit these files were
made from. The script makes a worktree of it, a database of its own and a settings file
holding `FIXTURE_JWT` in the scratch folder, and removes all three when it ends.
