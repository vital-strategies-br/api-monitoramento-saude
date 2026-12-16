# api-monitoramento-saude

API for querying relations between identifiers and health events.

## Run with Docker Compose

```bash
cp .env.example .env   # then replace every <...> placeholder
docker compose up --build
```

`.env.example` lists every setting with the production values from the
specification; lines marked `dev:` give the training server value. Keep real
keys and secrets only in `.env`, which is gitignored.

- API: http://localhost:8000
- Swagger (docs): http://localhost:8000/docs
- Healthcheck: http://localhost:8000/health

`docker-compose.yml` starts:
- PostgreSQL 16
- Flyway (migrations in `db/migration`)
- API (Gunicorn + UvicornWorker)

## Authentication (X-API-Key + HMAC)

Only Pitang's backend calls the API (Vital spec 9.1). Every call goes through, in
order: the API key, the source IP allowed for that key (`API_KEY_ALLOWED_IPS`,
403 otherwise; `REQUIRE_IP_ALLOWLIST=true` refuses keys without a list and is
mandatory in production), then the HMAC signature. The API answers no CORS and
applies no `Origin` rule. Every rejection is logged as `acesso_rejeitado` with the
key's fingerprint (never the key) and the path (never the query string);
`AUTH_REJECTION_ALERT_THRESHOLD` rejections in a row from the same key log an
ERROR `rejeicoes_consecutivas` for monitoring to alert on.

Routes that are **not** exempt require the header:
- `X-API-Key`: one of the keys in `API_KEYS` (comma-separated)

When HMAC is enabled (`ENV=prod` or `REQUIRE_HMAC=true`), these are also required:
- `X-Timestamp`: epoch in seconds (or milliseconds)
- `X-Signature`: HMAC-SHA256 (hex)

Signed string:

```
{timestamp}\n{METHOD}\n{PATH}\n{QUERY}\n{sha256(body)}
```

## Generate the parquet

`scripts/exportar_parquet.sql` runs in DuckDB against the linkage database and produces `dados_api.parquet`.

```bash
# production: real data only
duckdb -c ".read scripts/exportar_parquet.sql"

# dev: includes 2 fictitious people for smoke-testing the endpoint
duckdb -c "SET VARIABLE incluir_linhas_teste = true;" -c ".read scripts/exportar_parquet.sql"
```

The list of pilot-unit CNES codes comes from `unidades_piloto.txt`, resolved by
`scripts/conferir_unidades_piloto.sql` (read-only). When the units spreadsheet
changes, run that script and reflect the list in the export.

## Load data from parquet

The `scripts/load_parquet.py` script loads offline results into the database. The loader dependencies are already installed in the image.

The load is an idempotent upsert: the parquet is the source of truth for `gera_alerta`,
and `data_identificacao` is immutable: since V13 a new identification date inserts a new event instead of
updating the existing one (a trigger rejects any change to the date). Running the same parquet twice does not duplicate anything.
The optional `cnes_registro` column holds the CNES of the unit behind the record: the SINAN notifying unit,
or the primary care unit of the e-SUS APS visit.
Use `--dry-run` before the real load — it runs everything with the constraints and rolls back
at the end, also reporting how many events already in the database had no alert even though
the parquet indicates one.

### 1. (Recommended) Load via container

Assuming the parquet file is at ```./data/exemplo.parquet``` on the host. 

```bash
sudo docker compose run --rm -v "$(pwd)/data:/data:ro" -e DATABASE_URL='postgresql+psycopg://monitoramento:monitoramento@db:5432/monitoramento_saude' api sh -lc "python scripts/load_parquet.py --parquet /data/exemplo.parquet"
```

### 2. Local execution

First install the loader dependencies:

```bash
pip install .[loader]
```

Then run the script with the database connection string:

```bash
export DATABASE_URL='postgresql+psycopg://monitoramento:monitoramento@localhost:5432/monitoramento_saude'
python scripts/load_parquet.py --parquet /path/resultado.parquet
```


## Alert audit trail

Apply Flyway migration V11 before running this version of the API.
Positive relation responses now include `alerta_id`, a UUID that stays the same
for the same `individuo_evento` across requests. Negative responses have
`alerta_id: null`. Event selection and identification method priority are unchanged.

Example response from `POST /api/v1/relacao/violencia` for a SINAN alert:

```json
{
  "relacionado": true,
  "alerta_id": "3f6c2a1e-8b4d-4c2f-9a7e-1d2b3c4d5e6f",
  "metodo_identificacao": "notificacao_sinan",
  "data_identificacao": "2026-10-28",
  "banco_origem_identificacao": "Sinan - Violências",
  "id_registro_identificacao": "1234567890"
}
```

`alerta_id` identifies the application's alert; `id_registro_identificacao`
identifies the source database record and remains a string. The identification
date uses `YYYY-MM-DD`. When no alert is found, `relacionado` is `false` and
all five other response fields are `null`.

Since V13, `alerta_id` is the current **alert cycle** of the patient and alert
definition (see below), not a fixed id per source event. Each positive request creates
an `alerta_resposta` with the endpoint, timestamp and a snapshot of the returned
identification details. `alerta_resposta_identificador` records every distinct,
normalized identifier submitted with that request, including unmatched identifiers;
these records describe the query, not proof that each identifier belongs to the
selected person. Repeated requests create separate response records.

The audit records and positive daily counter commit together before returning
success. A failure returns HTTP 500 and rolls back both. Negative/conflict daily
metrics retain their existing behavior; they do not create alert records.
There is no backfill: historical daily totals cannot identify alerts served.
Audit foreign keys prevent deleting referenced source events or audit records.

Use `scripts/stats_alertas_servidos.sql` for counts and first/last response times
per identifier and alert. Join the response table directly for individual timestamps
and the exact identification details used at the time. Records contain sensitive
identifiers and require the same database access controls as the identifier table.
An audit record means the API prepared a positive response; network delivery and
frontend display require a separate client acknowledgement mechanism.

## Telemetry events

`POST /api/v1/telemetria/eventos` receives the alert plugin's events, sent by the
plugin backend (Pitang): alert displays, guidance steps, action buttons and the
feedback professionals record about each alert (section 8 of the Alert Plugin Final
Specification).
It uses the same `X-API-Key` + HMAC authentication as the query API. Apply Flyway
migration V12 before running this version.

Events are stored in `monitoramento.telemetria_evento`: the full event as received in
`payload`, plus `evento_id`, `evento` and `alerta_id` columns that enforce the contract,
and the `internal_id` / `created_by` / `created_on` / `updated_by` / `updated_on` audit
columns. `created_by` is the SHA-256 of the caller's API key, never the key itself.

### Responses

Every event in a batch lands in exactly one bucket, so
`aceitos + duplicados + len(rejeitados)` always equals the number of events sent.

| Situation | Result |
|---|---|
| Valid event, new `evento_id` | stored, counted in `aceitos` |
| `evento_id` already received (same call or earlier) | ignored, first one wins, counted in `duplicados` |
| Same `evento_id` with different content | as above, plus a `telemetria_duplicado_divergente` warning log (field names only) |
| Second `alerta_encerrado` for the same `alerta_id` | `rejeitados`, `campo: alerta_id` |
| Not an object, missing/invalid `evento_id` or `alerta_id`, unknown `evento`, or one of `alerta_tipo`, `alerta_origem`, `atualizacao_base_id`, `paciente_id` present | `rejeitados`, one item per event; `evento_id` is `null` when the event has no usable string `evento_id` |
| `null` in `evento_id`, `evento` or `alerta_id`, or a `null` array item (JS `undefined` in an array) | `rejeitados`, `mensagem: valor nulo não permitido` |
| `\u0000` or an unpaired surrogate in any key or string, at any depth | `rejeitados`, `campo` = path to the value (e.g. `extra.lista.1`), `mensagem: texto com caractere não permitido …` |
| `NaN`, `Infinity` or an overflowing number such as `1e400`, at any depth | `rejeitados`, `mensagem: número não permitido …` |
| `null` in any other field | accepted and stored as `null` |
| Unknown `alerta_id` | accepted (spec 8.6) |

Values the JSON parser accepts but PostgreSQL JSONB cannot store (`\u0000`,
unpaired surrogates, `NaN`/`Infinity`) are rejected per event, so they never
turn a valid batch into a 500.

As a safety net for any value validation does not foresee, a `DataError` from
PostgreSQL on the batch insert is not a 500: the batch is retried event by event,
each in a savepoint, inside the same transaction. Events PostgreSQL refuses come
back in `rejeitados` with `campo: eventos[N]` and `mensagem: evento contém valor
que o banco de dados não aceita`, and are logged as `telemetria_evento_nao_armazenavel`
with the driver error class only (never the values). The rest of the batch is
stored. Other database errors (connection, timeout) still return 500, so the
client resends the batch.

Errors always carry `detail` as a single string, in Portuguese:

| Call | Status | `detail` |
|---|---|---|
| `{"eventos": []}` | 422 | `Lote vazio: informe ao menos 1 evento` |
| `eventos` missing / not a list / malformed JSON | 422 | e.g. `eventos: campo obrigatório ausente`, `JSON malformado` |
| Body `null` or empty | 422 | `corpo da requisição ausente` |
| `{"eventos": null}` | 422 | `eventos: valor nulo não permitido` |
| Invalid UTF-8, nesting deeper than the parser allows, single quotes, `undefined` | 422 | `JSON malformado` |
| More than `TELEMETRY_MAX_BATCH_SIZE` events | 413 | `Lote acima do limite: envie no máximo 200 eventos por chamada` |
| Body larger than `MAX_REQUEST_BODY_BYTES` | 413 | `Corpo da requisição acima do limite: envie no máximo 1048576 bytes por chamada` |
| Rate limit exceeded | 429 | `Limite de requisições excedido: tente novamente em N segundos` (+ `Retry-After`) |
| Database failure | 500 | `Erro interno` (nothing from the batch is stored) |

### Limits and configuration

All limits are environment variables (defaults in `app/core/config.py` and `docker-compose.yml`):

| Variable | Default | Applies to |
|---|---|---|
| `TELEMETRY_MAX_BATCH_SIZE` | `200` | events per telemetry call (spec value; change only together with Pitang) |
| `MAX_REQUEST_BODY_BYTES` | `1048576` (1 MiB) | body of every authenticated route, checked before auth reads it |
| `RATE_LIMIT_ENABLED` | `false` | turns the per-IP rate limit on |
| `RATE_LIMIT_REQUESTS` | `120` | requests per window per client IP |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | window length |
| `RATE_LIMIT_EXEMPT_IPS` | empty | comma-separated IPs never limited (the Pitang backend outbound IP) |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | proxies trusted for `X-Forwarded-For` (read by gunicorn) |

The rate limit covers every `/api/v1` route, including the query API called by the
plugin from the health units. Counters live in each worker's memory, so the effective
ceiling is `RATE_LIMIT_REQUESTS x GUNICORN_WORKERS`. Behind a reverse proxy, list the
proxy in `FORWARDED_ALLOW_IPS`, otherwise every client appears as the proxy's IP and
shares one counter. A proxy in front of the API also needs its own body limit at least
as large as `MAX_REQUEST_BODY_BYTES` (nginx defaults to 1 MiB with `client_max_body_size`).

Go-live order for the rate limit (spec 8.6 and 10.2):
1. Pitang sends the backend's outbound IP; set it in `RATE_LIMIT_EXEMPT_IPS`.
2. Confirm `FORWARDED_ALLOW_IPS` resolves real client IPs in that environment.
3. Set `RATE_LIMIT_ENABLED=true`.
4. Only then start the historical backfill.

## Tests

```bash
pip install .[dev]
pytest
```


## Alert service (migration V13)

The API decides whether an alert is displayed, keeps the state and lets
Integra.aí administrators manage alerts (Vital spec "ClarIA alert service" and
the integration contract with Pitang). `POST /api/v1/relacao/violencia` is unchanged.
The schema follows design V2 in `docs/diagrams/db-model-v2.mmd`, the source of truth (a test
checks the migrated schema has exactly its tables and columns)
(flow: `alert-flow-v2.mmd`, rules: `display-rules-v2.mmd`).

| Route | Purpose |
|---|---|
| `POST /api/v1/alertas/exibicao` | Display decision for one professional in one unit: `exibir`, `motivo_nao_exibir`. Read only. |
| `POST /api/v1/telemetria/eventos` | Events. `alerta_exibido` and `feedback_enviado` now change the state, in the same transaction. |
| `GET /api/v1/alertas?cpf=&usuario_id=` | Cycle history of one CPF. Query string masked in logs, `Cache-Control: no-store` on every response. |
| `POST /api/v1/alertas` | Create an active alert (`tipo`, `origem`, optional `unidade_notificadora_cnes`, stored as the alert's `cnes_registro`). |
| `POST /api/v1/alertas/{alerta_id}/remover` | `ativo` -> `removido_manual`. |
| `POST /api/v1/alertas/{alerta_id}/reativar` | New cycle from `encerrado_regra` / `removido_manual`; rules restart. |

**Cycles.** Each alert is a cycle (`alert_cycle`) with state `ativo`,
`encerrado_regra`, `removido_manual` or `substituido`. Every cycle points to its
source event (`individuo_evento`); an alert created by an administrator gets its
own event with `origem_carga = manual`, which the loader never updates. A base
update (a new identification, i.e. a new event) starts a new cycle with a new
`alerta_id`, linked to the one it replaced by `anterior_id`; the loader calls
`monitoramento.sincronizar_ciclos(<rules version>)` after each load. Reloading the
same data changes nothing, so a manual removal survives until the base really
changes. V13 keeps every `alerta_id` already sent to Pitang.

**Rules.** `app/services/display_rules.py` implements spec chapter 5, with the
working proposals for D1–D10. The alert types and priorities (`ALERT_KINDS`)
and the limits (3 for red e-SUS APS after V1.4, 4 for yellow) live in that
file, keyed by `RULES_VERSION`. Each cycle pins the version it started with
(`regras_versao`): to change a limit, add a new version instead of editing `v1`.

**State from events.** `alerta_exibido` and `feedback_enviado` are recorded as
rows of `display` and `feedback`, and nothing derived is stored: the
professionals who saw an alert, its last answer and the extra display owed after
V1.3/V1.4 (until that professional's next display) are computed from those rows,
so the result does not depend on the order events arrive in. A closure is
recorded once, on the cycle, at the event that causes it; Pitang no longer
sends `alerta_encerrado`: Vital writes it in `telemetria_evento` (`created_by =
servico_alertas`), once per alert, for rule closures and manual removals, with
`motivo_encerramento`, the `feedback_id` that caused it when an answer did (V1.3,
A1.3, or V1.4 at the red limit) and `evento_causador_id`.

**Event validation (contract version 1, Final spec 8.2–8.4 and ch. 4).** Every
event must carry the common payload (`ocorrido_em` with time zone, `plugin_versao`,
`formulario_versao`, `atendimento_id`, `unidade_cnes` with 7 digits and, except
`alerta_encerrado`, `exibicao_id`, `profissional_id`, `profissional_categoria`)
and its own fields with the values of 8.4 (`botao`, `saida`, `etapa`...).
`feedback_enviado` must follow the modal's routing, and a V1.x answer must be on a
red alert, an A1.x answer on a yellow one. Anything else comes back in `rejeitados`
naming the field. Events stored before these rules that do not meet them are
counted as `invalidos` by the replay script and not applied.

**After deploying V13**, fold the telemetry already stored (pilot history):

```bash
python scripts/reprocessar_telemetria.py --dry-run
python scripts/reprocessar_telemetria.py
```

It is idempotent and ends by re-checking every active cycle against the rules.

**Answers and counts.** Each display decision about an evaluated alert is a row
of `alerta_resposta` (with `profissional_id`, `unidade_cnes`, `atendimento_id`,
`exibir`, `motivo_nao_exibir`; never the submitted identifiers), alongside the
`/relacao` answers. `metricas_diarias_endpoint` counts every display query by
`motivo_nao_exibir`, including patients with no alert.

**Management limits** (per worker process, 429 with `Retry-After`): queries per
`usuario_id` (`MANAGEMENT_QUERY_LIMIT_PER_HOUR`, 30), create/remove/reactivate per
`usuario_id` (`MANAGEMENT_WRITE_LIMIT_PER_HOUR`, 30) and every management call per
API key (`MANAGEMENT_KEY_LIMIT_PER_HOUR`, 600). Refused calls are not executed nor audited.

**Audit.** Every management call writes `audit_log` (append only, enforced by
trigger, each row chained by `sha256` of the previous one), including refused calls.

**Tests against PostgreSQL.** `tests/test_alert_service_db.py` covers the spec
scenarios end to end; it drops and recreates the `monitoramento` schema, so use
a disposable database:

```bash
docker run -d --rm --name alertas-pg -p 55432:5432 -e POSTGRES_PASSWORD=pg -e POSTGRES_DB=t postgres:16
TEST_DATABASE_URL=postgresql+psycopg://postgres:pg@localhost:55432/t pytest
```
