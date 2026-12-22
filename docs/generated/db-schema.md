# Database schema (generated)

Generated from `src/livepeer_builder/store/schema.py` by `lpb gen-docs`. Do not edit by hand.
Migrations live in `src/livepeer_builder/store/migrations/versions/`.

## The data model in brief

From an actor to what a job cost, with the columns that connect them. A job can try several
runners, a try can open several payments, and a payment can be charged several times. Each charge
names its payment (`payment_session_id`), so a job's cost is a sum of recorded facts, never a guess
from times or amounts ([cost classification](../contracts/payments.md#cost-classification)).

```mermaid
erDiagram
    lpb_actors {
        string tenant_id PK
        string actor_id PK
        string allocation_id
        text secret_ref
        string status
    }
    lpb_secrets {
        string ref PK
        text ciphertext
    }
    lpb_jobs {
        string id PK
        string tenant_id
        string actor_id
        string app
        string mode
        string state
        string operation_ref
    }
    lpb_attempts {
        string job_id PK, FK
        integer number PK
        text orchestrator_url
        boolean payment_sent
        string outcome
    }
    lpb_payment_sessions {
        string job_id PK, FK
        integer attempt_number PK, FK
        integer seq PK
        string payment_session_id
        integer answered
    }
    lpb_usage_rows {
        string id PK
        string payment_session_id
        string allocation_id
        string computed_fee_usd
    }
    lpb_cost_projections {
        string job_id PK, FK
        string status
        string fee_usd
    }
    lpb_attempts ||--o{ lpb_payment_sessions : "attempt_number, job_id"
    lpb_jobs ||--o{ lpb_attempts : "job_id"
    lpb_jobs ||--o| lpb_cost_projections : "job_id"
    lpb_actors |o..o{ lpb_jobs : "owns (tenant_id, actor_id)"
    lpb_actors |o..o| lpb_secrets : "secret_ref"
    lpb_payment_sessions |o..o{ lpb_usage_rows : "payment_session_id"
    lpb_actors |o..o{ lpb_usage_rows : "allocation_id"
```

Solid lines are foreign keys. Dashed lines are joins the code makes, which the database does not
enforce: charges come from the payment provider, and can arrive before or without their job.

## Entity-relationship diagram

Every table, with every column.

```mermaid
erDiagram
    lpb_access_keys {
        string key_id PK
        string token_hash
        string kind
        string actor_id
        string tenant_id
        json permissions
        string label
        datetime created_at
        datetime revoked_at
    }
    lpb_actor_sightings {
        string tenant_id PK
        string actor_id PK
        string name
        datetime first_seen_at
        datetime last_seen_at
    }
    lpb_actors {
        string tenant_id PK
        string actor_id PK
        string grant_id
        string allocation_id
        string api_key_id
        text secret_ref
        string currency
        string status
        datetime created_at
        datetime updated_at
        string label
        string credential_custody
    }
    lpb_attempts {
        string job_id PK, FK
        integer number PK
        text runner_url
        text orchestrator_url
        string allocation_id
        boolean payment_sent
        string outcome
        integer status_code
        datetime started_at
        datetime ended_at
        integer challenge_ms
        integer signing_ms
        integer response_ms
    }
    lpb_cost_cursor {
        integer id PK
        text resume_cursor
        json filters
    }
    lpb_cost_projections {
        string job_id PK, FK
        string status
        string fee_eth
        string fee_usd
        integer row_count
        json attempts
        datetime first_observed_at
        datetime updated_at
        integer evidence_version
        integer revision
    }
    lpb_event_floor {
        integer id PK
        biginteger floor
    }
    lpb_event_log {
        integer id PK
        biginteger next_sequence
        string epoch
    }
    lpb_events {
        biginteger sequence PK
        string id
        string type
        integer schema_version
        datetime occurred_at
        string tenant_id
        string actor_id
        string job_id
        string operation_ref
        json payload
    }
    lpb_job_requests {
        string job_id PK, FK
        json request
        largebinary raw_body
        json actor
    }
    lpb_job_results {
        string job_id PK, FK
        largebinary content
        text content_type
        integer size_bytes
        string sha256
        datetime expires_at
    }
    lpb_jobs {
        string id PK
        string tenant_id
        string actor_id
        string operation_ref
        string request_fingerprint
        string mode
        string app
        string capability
        string model
        string state
        json failure
        json result
        json usage
        datetime created_at
        datetime completed_at
        integer evidence_version
        string retry_of
        string superseded_by
        datetime started_at
        integer claims
        integer claims_given_back
        boolean cost_open
    }
    lpb_operations {
        string tenant_id PK
        string actor_id PK
        string operation_ref PK
        string command
        string fingerprint
        string state
        integer fencing_token
        json context
        json result
        datetime started_at
        datetime completed_at
    }
    lpb_payment_answers {
        integer id PK
        string job_id
        integer attempt_number
        integer seq
        string answer
        string payment_session_id
        string answered_by
        text reason
        datetime answered_at
    }
    lpb_payment_sessions {
        string job_id PK, FK
        integer attempt_number PK, FK
        integer seq PK
        string manifest_id
        string payment_session_id
        string match_status
        string payment_state
        integer answered
        integer unanswered
        string settled
    }
    lpb_purged_fees {
        string allocation_id PK
        string fee_eth
        string fee_usd
        biginteger row_count
    }
    lpb_purged_sessions {
        string id PK
    }
    lpb_purged_usage {
        string id PK
        string payment_session_id
        boolean counted
    }
    lpb_secrets {
        string ref PK
        text ciphertext
        datetime created_at
    }
    lpb_sessions {
        string id PK
        string job_id FK
        string tenant_id
        string actor_id
        string app
        string state
        string ending
        integer max_duration_s
        integer idle_timeout_s
        text keepalive_path
        string relay
        text control_secret_ref
        datetime created_at
        datetime opened_at
        datetime closed_at
    }
    lpb_usage_rows {
        string id PK
        string event_id
        string status
        string manifest_id
        string allocation_id
        string payment_session_id
        string request_id
        string pipeline
        string computed_fee_eth
        string computed_fee_usd
        string currency
        datetime created_at
        datetime synced_at
    }
    lpb_usage_set_aside {
        string id PK
        string reason
        string computed_fee_eth
        string computed_fee_usd
        datetime set_aside_at
        string content
    }
    lpb_attempts ||--o{ lpb_payment_sessions : "attempt_number, job_id"
    lpb_jobs ||--o{ lpb_attempts : "job_id"
    lpb_jobs ||--o{ lpb_sessions : "job_id"
    lpb_jobs ||--o| lpb_cost_projections : "job_id"
    lpb_jobs ||--o| lpb_job_requests : "job_id"
    lpb_jobs ||--o| lpb_job_results : "job_id"
    lpb_actors |o..o{ lpb_jobs : "owns (tenant_id, actor_id)"
    lpb_actors |o..o| lpb_secrets : "secret_ref"
    lpb_sessions |o..o| lpb_secrets : "control_secret_ref"
    lpb_payment_sessions |o..o{ lpb_usage_rows : "payment_session_id"
    lpb_actors |o..o{ lpb_usage_rows : "allocation_id"
```

Solid lines are foreign keys, and dashed lines are joins the code makes.

## `lpb_access_keys`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `key_id` | VARCHAR(64) | no | PK |
| `token_hash` | VARCHAR(64) | no | unique |
| `kind` | VARCHAR(32) | no |  |
| `actor_id` | VARCHAR(200) | no |  |
| `tenant_id` | VARCHAR(200) | no |  |
| `permissions` | JSON | no |  |
| `label` | VARCHAR(200) | no |  |
| `created_at` | DATETIME | no |  |
| `revoked_at` | DATETIME | yes |  |

## `lpb_actor_sightings`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `tenant_id` | VARCHAR(200) | no | PK |
| `actor_id` | VARCHAR(200) | no | PK |
| `name` | VARCHAR(200) | no |  |
| `first_seen_at` | DATETIME | no |  |
| `last_seen_at` | DATETIME | no |  |

## `lpb_actors`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `tenant_id` | VARCHAR(200) | no | PK |
| `actor_id` | VARCHAR(200) | no | PK |
| `grant_id` | VARCHAR(200) | no |  |
| `allocation_id` | VARCHAR(200) | no | unique |
| `api_key_id` | VARCHAR(200) | no |  |
| `secret_ref` | TEXT | no |  |
| `currency` | VARCHAR(3) | no |  |
| `status` | VARCHAR(16) | no |  |
| `created_at` | DATETIME | no |  |
| `updated_at` | DATETIME | no |  |
| `label` | VARCHAR(200) | no |  |
| `credential_custody` | VARCHAR(16) | no |  |

## `lpb_attempts`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `job_id` | VARCHAR(36) | no | PK, FK |
| `number` | INTEGER | no | PK |
| `runner_url` | TEXT | yes |  |
| `orchestrator_url` | TEXT | yes |  |
| `allocation_id` | VARCHAR(200) | yes |  |
| `payment_sent` | BOOLEAN | no |  |
| `outcome` | VARCHAR(16) | no |  |
| `status_code` | INTEGER | yes |  |
| `started_at` | DATETIME | no |  |
| `ended_at` | DATETIME | yes |  |
| `challenge_ms` | INTEGER | yes |  |
| `signing_ms` | INTEGER | yes |  |
| `response_ms` | INTEGER | yes |  |

## `lpb_cost_cursor`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | INTEGER | no | PK |
| `resume_cursor` | TEXT | yes |  |
| `filters` | JSON | no |  |

## `lpb_cost_projections`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `job_id` | VARCHAR(36) | no | PK, FK |
| `status` | VARCHAR(16) | no |  |
| `fee_eth` | VARCHAR(64) | no |  |
| `fee_usd` | VARCHAR(64) | yes |  |
| `row_count` | INTEGER | no |  |
| `attempts` | JSON | no |  |
| `first_observed_at` | DATETIME | yes |  |
| `updated_at` | DATETIME | no |  |
| `evidence_version` | INTEGER | no |  |
| `revision` | INTEGER | no |  |

## `lpb_event_floor`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | INTEGER | no | PK |
| `floor` | BIGINT | no |  |

## `lpb_event_log`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | INTEGER | no | PK |
| `next_sequence` | BIGINT | no |  |
| `epoch` | VARCHAR(36) | no |  |

## `lpb_events`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `sequence` | BIGINT | no | PK |
| `id` | VARCHAR(200) | no | unique |
| `type` | VARCHAR(32) | no |  |
| `schema_version` | INTEGER | no |  |
| `occurred_at` | DATETIME | no |  |
| `tenant_id` | VARCHAR(200) | no |  |
| `actor_id` | VARCHAR(200) | no |  |
| `job_id` | VARCHAR(36) | no |  |
| `operation_ref` | VARCHAR(200) | yes |  |
| `payload` | JSON | no |  |

Indexes:

- `lpb_events_actor` (tenant_id, actor_id, sequence)
- `lpb_events_tenant` (tenant_id, sequence)

## `lpb_job_requests`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `job_id` | VARCHAR(36) | no | PK, FK |
| `request` | JSON | no |  |
| `raw_body` | BLOB | yes |  |
| `actor` | JSON | no |  |

## `lpb_job_results`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `job_id` | VARCHAR(36) | no | PK, FK |
| `content` | BLOB | no |  |
| `content_type` | TEXT | no |  |
| `size_bytes` | INTEGER | no |  |
| `sha256` | VARCHAR(64) | no |  |
| `expires_at` | DATETIME | yes |  |

Indexes:

- `lpb_job_results_expires` (expires_at)

## `lpb_jobs`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | VARCHAR(36) | no | PK |
| `tenant_id` | VARCHAR(200) | no |  |
| `actor_id` | VARCHAR(200) | no |  |
| `operation_ref` | VARCHAR(200) | yes |  |
| `request_fingerprint` | VARCHAR(64) | yes |  |
| `mode` | VARCHAR(16) | no |  |
| `app` | VARCHAR(200) | no |  |
| `capability` | VARCHAR(200) | yes |  |
| `model` | VARCHAR(200) | yes |  |
| `state` | VARCHAR(16) | no |  |
| `failure` | JSON | yes |  |
| `result` | JSON | yes |  |
| `usage` | JSON | yes |  |
| `created_at` | DATETIME | no |  |
| `completed_at` | DATETIME | yes |  |
| `evidence_version` | INTEGER | no |  |
| `retry_of` | VARCHAR(36) | yes |  |
| `superseded_by` | VARCHAR(36) | yes |  |
| `started_at` | DATETIME | yes |  |
| `claims` | INTEGER | no |  |
| `claims_given_back` | INTEGER | no |  |
| `cost_open` | BOOLEAN | no |  |

Indexes:

- `lpb_jobs_cost_open` (completed_at)
- `lpb_jobs_operation_ref` (tenant_id, actor_id, operation_ref) unique
- `lpb_jobs_owner_created` (tenant_id, actor_id, created_at)
- `lpb_jobs_state` (state)

## `lpb_operations`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `tenant_id` | VARCHAR(200) | no | PK |
| `actor_id` | VARCHAR(200) | no | PK |
| `operation_ref` | VARCHAR(200) | no | PK |
| `command` | VARCHAR(32) | no |  |
| `fingerprint` | VARCHAR(64) | no |  |
| `state` | VARCHAR(16) | no |  |
| `fencing_token` | INTEGER | no |  |
| `context` | JSON | no |  |
| `result` | JSON | yes |  |
| `started_at` | DATETIME | no |  |
| `completed_at` | DATETIME | yes |  |

## `lpb_payment_answers`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | INTEGER | no | PK |
| `job_id` | VARCHAR(36) | no |  |
| `attempt_number` | INTEGER | no |  |
| `seq` | INTEGER | no |  |
| `answer` | VARCHAR(16) | no |  |
| `payment_session_id` | VARCHAR(200) | yes |  |
| `answered_by` | VARCHAR(200) | no |  |
| `reason` | TEXT | no |  |
| `answered_at` | DATETIME | no |  |

Indexes:

- `lpb_payment_answers_job` (job_id)

## `lpb_payment_sessions`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `job_id` | VARCHAR(36) | no | PK, FK |
| `attempt_number` | INTEGER | no | PK, FK |
| `seq` | INTEGER | no | PK |
| `manifest_id` | VARCHAR(200) | no |  |
| `payment_session_id` | VARCHAR(200) | yes |  |
| `match_status` | VARCHAR(16) | no |  |
| `payment_state` | VARCHAR(16) | no |  |
| `answered` | INTEGER | yes |  |
| `unanswered` | INTEGER | yes |  |
| `settled` | VARCHAR(16) | yes |  |

Indexes:

- `lpb_payment_sessions_session` (payment_session_id) unique

## `lpb_purged_fees`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `allocation_id` | VARCHAR(200) | no | PK |
| `fee_eth` | VARCHAR(64) | no |  |
| `fee_usd` | VARCHAR(64) | yes |  |
| `row_count` | BIGINT | no |  |

## `lpb_purged_sessions`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | VARCHAR(200) | no | PK |

## `lpb_purged_usage`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | VARCHAR(200) | no | PK |
| `payment_session_id` | VARCHAR(200) | yes |  |
| `counted` | BOOLEAN | no |  |

Indexes:

- `lpb_purged_usage_session` (payment_session_id)

## `lpb_secrets`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `ref` | VARCHAR(64) | no | PK |
| `ciphertext` | TEXT | no |  |
| `created_at` | DATETIME | no |  |

## `lpb_sessions`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | VARCHAR(36) | no | PK |
| `job_id` | VARCHAR(36) | no | FK |
| `tenant_id` | VARCHAR(200) | no |  |
| `actor_id` | VARCHAR(200) | no |  |
| `app` | VARCHAR(200) | no |  |
| `state` | VARCHAR(16) | no |  |
| `ending` | VARCHAR(16) | yes |  |
| `max_duration_s` | INTEGER | no |  |
| `idle_timeout_s` | INTEGER | no |  |
| `keepalive_path` | TEXT | yes |  |
| `relay` | VARCHAR(16) | no |  |
| `control_secret_ref` | TEXT | yes |  |
| `created_at` | DATETIME | no |  |
| `opened_at` | DATETIME | yes |  |
| `closed_at` | DATETIME | yes |  |

Indexes:

- `lpb_sessions_owner` (tenant_id, actor_id, created_at)
- `lpb_sessions_state` (state)

## `lpb_usage_rows`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | VARCHAR(200) | no | PK |
| `event_id` | VARCHAR(200) | yes |  |
| `status` | VARCHAR(16) | no |  |
| `manifest_id` | VARCHAR(200) | yes |  |
| `allocation_id` | VARCHAR(200) | yes |  |
| `payment_session_id` | VARCHAR(200) | yes |  |
| `request_id` | VARCHAR(200) | yes |  |
| `pipeline` | VARCHAR(200) | yes |  |
| `computed_fee_eth` | VARCHAR(64) | yes |  |
| `computed_fee_usd` | VARCHAR(64) | yes |  |
| `currency` | VARCHAR(8) | yes |  |
| `created_at` | DATETIME | no |  |
| `synced_at` | DATETIME | no |  |

Indexes:

- `lpb_usage_rows_allocation` (allocation_id)
- `lpb_usage_rows_session` (payment_session_id)

## `lpb_usage_set_aside`

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | VARCHAR(200) | no | PK |
| `reason` | VARCHAR(64) | no |  |
| `computed_fee_eth` | VARCHAR(64) | yes |  |
| `computed_fee_usd` | VARCHAR(64) | yes |  |
| `set_aside_at` | DATETIME | no |  |
| `content` | VARCHAR(2000) | no |  |
