# Holdfast

[![CI](https://github.com/remoshan/holdfast-booking-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/remoshan/holdfast-booking-platform/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A multi-tenant booking platform for shared workspaces. Organisations list desks and meeting
rooms, members reserve and pay for time slots, and the database itself **guarantees that no slot
is ever booked twice**, even when fifty requests for it arrive at the same moment.

Holdfast is an API without a front end. Three Python services, each with its own PostgreSQL
database, coordinate payments **through a saga over RabbitMQ** and stay consistent through
crashes, duplicate messages and outages.

---

## Table of contents

- [The problem](#the-problem)
- [Features](#features)
- [Architecture](#architecture)
- [How a booking works](#how-a-booking-works)
- [Messaging and background jobs](#messaging-and-background-jobs)
- [Tech stack](#tech-stack)
- [Getting started](#getting-started)
- [Development](#development)
- [Configuration](#configuration)
- [API reference](#api-reference)
- [Security](#security)
- [Observability](#observability)
- [Testing](#testing)
- [Continuous integration and delivery](#continuous-integration-and-delivery)
- [Staging deployment](#staging-deployment)
- [Performance](#performance)
- [Design decisions](#design-decisions)
- [Project structure](#project-structure)
- [Known limitations](#known-limitations)
- [References](#references)
- [License](#license)

---

## The problem

Booking a room looks like a single `INSERT`. In production it has to survive conditions that a
simple implementation gets wrong:

1. **Races.** Two people book the same slot at the same moment. Checking for a free slot and then
   inserting lets both through: with 50 simultaneous requests for one slot, that approach confirmed
   two to four bookings in each of five measured runs.
2. **Abandoned checkouts.** Someone reserves a slot and never pays. The slot must become free again
   automatically.
3. **Payments that fail halfway.** A charge can succeed after the reservation expired, or its
   response can be lost. The customer must be charged at most once, and refunded if the booking did
   not go through.
4. **Crashes, retries and duplicates.** Processes stop mid-task, brokers deliver messages twice and
   clients repeat requests. None of these may lose work or do it twice.

Holdfast solves each of these with an explicit mechanism, and its test suite checks every one: it
races real requests, kills worker processes, cuts the broker connection and replays messages.

---

## Features

- **No double booking.** A PostgreSQL exclusion constraint rejects overlapping bookings, whichever
  code path writes them and however many API instances run.
- **Multi-tenancy with roles.** Every organisation has members, admins and owners. Outsiders get
  `404` for everything in it, as if it did not exist.
- **Expiring holds.** A booking with a price holds its slot for 10 minutes. If it is not paid for in
  that time, a background job releases the slot.
- **Payment saga.** A booking with a price is charged at most once and confirmed only after its
  charge succeeds. A charge that arrives too late, or a cancelled booking, is refunded in full.
- **Safe retries.** Repeating a booking request with the same `Idempotency-Key` returns the booking
  that the first request made.
- **Reliable background work.** Jobs and messages commit in the same transaction as the change that
  causes them, so a crash can neither lose nor invent one.
- **Email notifications.** Address verification, confirmation, cancellation, reminder, failed
  payment and refund.
- **Time zones.** Opening hours and booking rules use each location's local time. Prices use elapsed
  time, which stays correct across daylight-saving changes.
- **Security.** Argon2id password hashing, rotating refresh tokens with reuse detection, rate
  limits, strict security headers and a review against the OWASP Top 10:2025.
- **Observability.** One OpenTelemetry trace covers everything that a request sets off, across all
  services and up to the email, and the JSON log lines of that work name the trace.
- **Automated delivery.** Images are built once, signed and scanned, then deployed by digest to a
  staging server if one is set up.

---

## Architecture

```mermaid
flowchart TB
    client(["Client"]) -->|"HTTP, JSON"| api

    subgraph bookings["Booking service"]
        api["API<br/>FastAPI"]
        bdb[("PostgreSQL<br/>bookings")]
        bworker["Worker<br/>jobs, messages"]
    end
    redis[("Redis<br/>rate limits")]
    api --> redis
    api --> bdb
    bworker --> bdb
    bworker <-->|"commands, events /<br/>payment outcomes"| broker{{"RabbitMQ<br/>topic exchange"}}

    subgraph payments["Payments service"]
        pworker["Worker"]
        pdb[("PostgreSQL<br/>payments")]
    end
    subgraph notifications["Notifications service"]
        nworker["Worker"]
        ndb[("PostgreSQL<br/>notifications")]
    end
    broker <-->|"commands /<br/>outcomes"| payments
    broker -->|"events"| notifications
    pworker --> pdb
    pworker --> provider["Payment provider<br/>(simulated)"]
    nworker --> ndb
    nworker --> smtp["Mail server<br/>(Mailpit)"]
```

| Service | Processes | Responsibility |
|---|---|---|
| Booking service | `bookings-api`, `bookings-worker` | Accounts, organisations, availability and bookings. Decides every step of the payment saga |
| Payments service | `payments-worker` | Charges and refunds bookings through the payment provider and keeps the ledger |
| Notifications service | `notifications-worker` | Turns events into emails. Its database holds only its jobs and the ids of received messages |

Services never call each other and never read each other's database. They exchange messages through
RabbitMQ and share only two libraries: `libs/messaging` (job queue, outbox and inbox) and
`libs/observability` (tracing and logging).

### Layers of the booking service

The booking service has strict layers. Each layer may import only the layers below it, and the
routers may not import the repositories directly. import-linter fails the build when a change breaks
a rule. The package `core`, which holds the settings, password hashing, tokens and rate limiter, is
outside the layers and imports none of them.

```mermaid
flowchart TD
    api["<b>api</b><br/>routers, schemas, error mapping"] --> services
    api --> domain
    worker["<b>worker</b><br/>background jobs, messages"] --> services
    services["<b>services</b><br/>use cases, transactions, permissions"] --> repositories
    services --> domain
    repositories["<b>repositories</b><br/>table mappings, queries"] --> domain
    domain["<b>domain</b><br/>entities and booking rules, no framework"]
```

### Data model

The diagram shows the booking service's tables with their main columns.

```mermaid
erDiagram
    organisations ||--o{ memberships : has
    users ||--o{ memberships : holds
    users ||--o{ refresh_tokens : "signs in with"
    organisations ||--o{ locations : owns
    locations ||--o{ resources : contains
    resources ||--o{ bookings : "is booked by"
    users ||--o{ bookings : makes

    organisations {
        uuid id PK
        text name
        text slug UK
        text currency "ISO 4217 code"
    }
    users {
        uuid id PK
        text email UK
        text password_hash "Argon2id"
        timestamptz email_verified_at
    }
    memberships {
        uuid organisation_id PK, FK
        uuid user_id PK, FK
        text role "member, admin or owner"
    }
    refresh_tokens {
        uuid id PK
        uuid user_id FK
        uuid family_id "one per sign-in"
        text token_hash UK
        timestamptz expires_at
        timestamptz used_at
        timestamptz revoked_at
    }
    locations {
        uuid id PK
        uuid organisation_id FK
        text timezone "IANA name"
        jsonb opening_hours
    }
    resources {
        uuid id PK
        uuid organisation_id FK
        uuid location_id FK
        text kind "desk or meeting_room"
        int capacity
        int hourly_price "minor units"
    }
    bookings {
        uuid id PK
        uuid organisation_id FK
        uuid resource_id FK
        uuid user_id FK
        tstzrange period "no overlap per resource"
        text status
        text payment_status
        int price "minor units"
        timestamptz hold_expires_at
        text idempotency_key "unique per user"
    }
```

Resources and bookings refer to their parents through composite foreign keys that include
`organisation_id`, so a row can never point into another tenant. Every service's database also has a
`jobs` table and a `received_messages` table, and the two services that send messages have an
`outbox`. The payments service adds its ledger, `charges`, and the records of the simulated
provider, `provider_charges`.

---

## How a booking works

### Lifecycle

```mermaid
stateDiagram-v2
    direction LR
    [*] --> held: has a price
    [*] --> confirmed: free
    held --> confirmed: charge succeeds
    held --> cancelled: card declined or user cancels
    held --> expired: 10 minutes pass
    confirmed --> cancelled: user cancels before the start
    confirmed --> [*]: takes place
    cancelled --> [*]
    expired --> [*]
```

Held and confirmed bookings occupy their slot. Cancelled and expired ones free it. Money can still
move after that, so the payment has a state of its own:

```mermaid
stateDiagram-v2
    direction LR
    [*] --> charging: payment requested
    charging --> paid: succeeds in time
    charging --> declined: card declined
    charging --> refunding: succeeds after expiry or cancellation
    paid --> refunding: booking cancelled
    refunding --> refunded: refund issued
```

A check constraint in the database keeps the two in step: a booking with a payment is confirmed
exactly when it is paid.

### Payment saga

A booking and its charge are stored in different databases, so no single transaction can cover both.
A saga keeps them consistent instead: a series of local transactions, in which a refund undoes a
charge that came too late. The booking service orchestrates it. It sends commands to the payments
service and decides, under a lock on the booking's row, what each outcome means.

```mermaid
sequenceDiagram
    autonumber
    actor C as Client
    participant A as Bookings API
    participant W as Bookings worker
    participant P as Payments worker
    participant X as Payment provider
    participant N as Notifications worker

    C->>A: book a slot
    A-->>C: 201, held for 10 minutes
    C->>A: pay for the booking
    A-->>C: 202, payment is charging
    W->>P: bookings.charge_booking
    P->>X: charge (idempotency key = booking id)
    alt succeeds while the hold lasts
        P->>W: payments.charge_succeeded
        W->>W: confirm the booking
        W->>N: bookings.booking_confirmed
        N-->>C: confirmation email
    else declined
        P->>W: payments.charge_declined
        W->>W: cancel the booking, free the slot
        W->>N: bookings.payment_failed
        N-->>C: payment failed email
    else succeeds after the hold expired or the booking was cancelled
        P->>W: payments.charge_succeeded
        W->>P: bookings.refund_booking
        P->>X: refund in full
        P->>W: payments.charge_refunded
        W->>N: bookings.refund_issued
        N-->>C: refund email
    end
```

The provider receives the booking's id as its idempotency key. A retry after a timeout, a lost
response or a crash therefore finds the first charge instead of making a second one.

---

## Messaging and background jobs

```mermaid
flowchart TB
    subgraph sender["Sending service"]
        direction LR
        change["Business change"] -->|"same transaction"| outbox[("outbox")] --> relay["Relay"]
    end
    subgraph receiver["Receiving service"]
        direction LR
        consumer["Consumer"] -->|"once per message id"| jobs[("jobs")] --> runner["Job runner"]
    end
    sender -->|"publish, wait for the confirmation, delete the row"| mq{{"RabbitMQ"}}
    mq -->|"deliver, acknowledged once stored"| receiver
```

The relay, the consumer and the job runner are tasks of the service's worker process.

- **Outbox.** A message is a row written in the transaction of the change it announces, so it is
  published if, and only if, that change commits.
- **Inbox.** The receiver stores each delivery as a job, once per message id, before acknowledging
  it. RabbitMQ may deliver a message twice, but the service acts on it once.
- **Jobs.** A worker claims the most overdue job with `FOR UPDATE SKIP LOCKED` and runs it inside
  the same transaction. If the worker crashes, PostgreSQL rolls back and the job is due again.
- **Retries.** A failed job is retried after 30 seconds, and the wait doubles each time. After ten
  failures, about four hours, it is marked `dead` and kept for 30 days.

| Message | From, to | Meaning |
|---|---|---|
| `bookings.charge_booking` | Bookings, payments | Charge the booking's price |
| `bookings.refund_booking` | Bookings, payments | Refund the booking's charge in full |
| `payments.charge_succeeded` | Payments, bookings | The charge went through |
| `payments.charge_declined` | Payments, bookings | The card was declined |
| `payments.charge_refunded` | Payments, bookings | The refund was made |
| `bookings.booking_confirmed` | Bookings, notifications | Email a confirmation |
| `bookings.booking_cancelled` | Bookings, notifications | Email a cancellation |
| `bookings.reminder_due` | Bookings, notifications | Email a reminder, 24 hours before the start |
| `bookings.payment_failed` | Bookings, notifications | Email that the payment failed |
| `bookings.refund_issued` | Bookings, notifications | Email that the refund was made |
| `bookings.verification_requested` | Bookings, notifications | Email a verification link |

The booking service also queues two jobs of its own: `expire_hold`, due when a hold runs out, and
`send_reminder`, due a day before a confirmed booking starts.

RabbitMQ declares the exchange, the queues and their bindings from
`deploy/rabbitmq/definitions.json`. Each service logs in as its own user, which may read only its
own queue and publish only its own message types. A message whose sender does not match its type, or
that cannot be read, is stored as a dead job of kind `unreadable` instead of being processed.

### Replaying a dead job

Dead jobs stay in the service's `jobs` table with their last error. After fixing the cause, queue
one again in that service's database, which opens as shown under [Development](#development):

```sql
SELECT id, kind, payload, attempts, run_at, last_error FROM jobs WHERE status = 'dead';

UPDATE jobs SET status = 'queued', attempts = 0, run_at = now() WHERE id = '<job id>';
```

---

## Tech stack

| Concern | Choice | Notes |
|---|---|---|
| Language and API | Python 3.14, FastAPI, Pydantic v2 | Request and response models double as the OpenAPI schema |
| Database | PostgreSQL 18 | One database per service. Range types, exclusion constraints and `uuidv7()` |
| Data access | SQLAlchemy 2.1 (async, asyncpg), Alembic | The booking service keeps its queries in the repository layer |
| Messaging | RabbitMQ 4.4, aio-pika | Behind a transactional outbox and inbox |
| Background jobs | A PostgreSQL table | Commits together with the change that queues the job |
| Rate limits | Redis 8 | Fixed-window counters |
| Authentication | PyJWT, argon2-cffi | HS256 access tokens, opaque refresh tokens |
| Email | `smtplib` | Mailpit captures every email, locally and on staging |
| Observability | OpenTelemetry, Jaeger, JSON logs | Grafana Alloy and Grafana Cloud on staging |
| Testing | pytest, Testcontainers, Pact | Real PostgreSQL, RabbitMQ, Redis and Mailpit in containers |
| Quality | Ruff, mypy (strict), import-linter, pre-commit, pip-audit | The same checks run locally and in CI |
| Packaging | uv workspace | One project per service and library, one lock file |
| Delivery | Docker Compose, GitHub Actions, GitHub Container Registry (GHCR), Grype, Caddy | Dependabot proposes updates weekly |

---

## Getting started

### Prerequisites

Running Holdfast takes only two tools. Everything else runs in containers.

- [Git](https://git-scm.com/downloads)
- [Docker](https://docs.docker.com/get-started/get-docker/) with Compose v2 or newer. Docker
  Desktop for Windows and macOS includes it. On Linux, install the
  [Compose plugin](https://docs.docker.com/compose/install/linux/) and
  [allow your user to run Docker](https://docs.docker.com/engine/install/linux-postinstall/).

The stack needs about 1 GB of memory and 3 GB of disk space. Ports 8000, 8025, 15432, 15672 and
16686 must be free on your machine.

### 1. Clone the repository

```bash
git clone https://github.com/remoshan/holdfast-booking-platform.git
cd holdfast-booking-platform
```

### 2. Start everything

Docker must be running. On Windows and macOS, open Docker Desktop first. Then run:

```bash
docker compose up --build --detach
```

The same command works in PowerShell, Command Prompt and any Unix shell. The first run downloads the
images and builds the services, which takes a few minutes. Compose then creates the databases,
applies the migrations and starts the API and the workers. No configuration is needed.

### 3. Check that it runs

The API is ready a few seconds after the previous command returns. In Windows PowerShell, type
`curl.exe` instead of `curl`, which is an alias for another command there:

```bash
curl http://localhost:8000/health
```

```json
{"status":"ok"}
```

| Address | What it shows |
|---|---|
| http://localhost:8000/docs | Interactive API documentation |
| http://localhost:8025 | Mailpit, with every email the system sends |
| http://localhost:16686 | Jaeger, with the trace of each request except health checks |
| http://localhost:15672 | RabbitMQ's management interface. User and password: `holdfast` |

### 4. Make a first booking

Open http://localhost:8000/docs. For each step, open the endpoint, choose **Try it out**, fill in
the ids and the body, and choose **Execute**.

1. **Register** with `POST /auth/register`. Passwords need at least 12 characters.

   ```json
   { "email": "ada@example.com", "password": "correct-horse-battery" }
   ```

2. **Verify the address.** Open the email in [Mailpit](http://localhost:8025) and follow its link.

3. **Log in** with `POST /auth/login` and the same body. Copy the `access_token`, choose
   **Authorize** at the top of the page, paste it and choose **Authorize** again. The token lasts
   15 minutes. If a later step returns `401`, log in again, choose **Authorize** and **Logout**, and
   paste the new one.

4. **Create an organisation** with `POST /organisations`, and copy its `id`.

   ```json
   { "name": "Harbour Works", "slug": "harbour-works", "currency": "GBP" }
   ```

5. **Create a location** with `POST /organisations/{organisation_id}/locations`, and copy its `id`.
   Days that are left out are closed. In the next steps, `…` stands for
   `/organisations/{organisation_id}`.

   ```json
   {
     "name": "Main building",
     "address": "1 Quay Street, London",
     "timezone": "Europe/London",
     "opening_hours": {
       "monday": { "opens_at": "08:00", "closes_at": "18:00" },
       "tuesday": { "opens_at": "08:00", "closes_at": "18:00" },
       "wednesday": { "opens_at": "08:00", "closes_at": "18:00" },
       "thursday": { "opens_at": "08:00", "closes_at": "18:00" },
       "friday": { "opens_at": "08:00", "closes_at": "18:00" }
     }
   }
   ```

6. **Create a resource**, a desk or a meeting room, with `POST …/locations/{location_id}/resources`,
   and copy its `id`. The price is in pence, so this room costs £25 an hour.

   ```json
   { "name": "Boardroom", "kind": "meeting_room", "capacity": 8, "hourly_price": 2500 }
   ```

7. **Book it** with `POST …/resources/{resource_id}/bookings`. Use a weekday between tomorrow and 30
   days from now. The new booking has the status `held`. Copy its `id`.

   ```json
   { "start": "<yyyy-mm-dd>T10:00:00Z", "end": "<yyyy-mm-dd>T11:00:00Z" }
   ```

8. **Pay for it** within 10 minutes, with `POST …/bookings/{booking_id}/pay`.

   ```json
   { "payment_method": "pm_card_ok" }
   ```

9. **See the result.** A few seconds later, `GET …/bookings/{booking_id}` returns the booking as
   `confirmed` and `paid`, and the confirmation email is in Mailpit.

The card decides the outcome of the simulated payment. A booking is paid for only once, so book
another hour to try another card:

| Card | Outcome |
|---|---|
| `pm_card_ok` | Charged immediately |
| `pm_card_slow` | The first attempt times out. The retry finds the charge, so confirming takes about 35 seconds |
| `pm_card_declined`, or any other | Declined, and the slot becomes free |

### 5. Stop

```bash
docker compose down
```

The databases and RabbitMQ's queues stay in Docker volumes. The emails in Mailpit and the traces in
Jaeger are lost. To delete the volumes as well, use `docker compose down --volumes`.

### Troubleshooting

| Problem | Solution |
|---|---|
| `Cannot connect to the Docker daemon` or `failed to connect to the docker API` | Start Docker Desktop, or the Docker service on Linux |
| A port is `already allocated`, `already in use` or `not available` | Stop the program that uses the port, or change the first port number in `compose.yaml`. For port 8000, change `PUBLIC_URL` there as well |
| The API does not respond | `docker compose ps --all` shows which service stopped, and `docker compose logs <service>` shows why. The three `-migrate` services always stop, with exit code 0 if they succeeded |
| Registering or logging in returns `503` | Redis or the database is stopped or too slow. Run `docker compose up --detach` and try again |

---

## Development

Working on the code needs two more tools:

| Tool | Windows | macOS | Debian and Ubuntu |
|---|---|---|---|
| [uv](https://docs.astral.sh/uv/) 0.13.6 or newer | `winget install astral-sh.uv` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| GNU Make | `winget install ezwinports.make` | `xcode-select --install` | `sudo apt install make` |

Open a new terminal, so that it finds both tools, and run in the repository:

```bash
make install
```

This creates `.venv` with every dependency and installs the pre-commit hooks. uv downloads Python
3.14 if it is missing.

| Command | Description |
|---|---|
| `make install` | Install the dependencies and the pre-commit hooks |
| `make up`, `make down` | Build and start the full stack, or stop it |
| `make migrate` | Apply new migrations to the running databases |
| `make format` | Format the code and apply safe lint fixes |
| `make lint` | Run Ruff and the import rules |
| `make typecheck` | Run mypy in strict mode |
| `make contracts` | Regenerate the contracts between services in `pacts/` |
| `make test` | Run every test suite. Needs Docker |
| `make check` | Lint, type-check and test, as CI does |
| `make audit` | Check the locked packages for known vulnerabilities |
| `make seed` | Fill an empty database with a million bookings |
| `make explain` | Measure the main queries with and without their indexes |

To run one suite of one service or library:

```bash
uv run --all-packages --directory services/bookings pytest tests/unit
```

Run `uv sync` from the repository root only. In a service's folder it would install that service
alone and remove the shared development tools.

The booking database is available to local tools at `127.0.0.1:15432`, with `holdfast` as user,
password and database name. The other two are reachable only inside Compose. Each database container
has `psql`, so these commands open all three without installing it:

```bash
docker compose exec bookings-database psql -U holdfast
docker compose exec payments-database psql -U payments
docker compose exec notifications-database psql -U notifications
```

---

## Configuration

`compose.yaml` sets every required variable for local development, so there is **no `.env` file to
create**. Each process receives only the settings it uses, and refuses to start if a required one is
missing or invalid.

| Variable | Used by | Purpose |
|---|---|---|
| `DATABASE_URL` | API, workers, migrations | The service's own database, as a SQLAlchemy URL with the `asyncpg` driver |
| `JWT_SECRET` | API | Signs access tokens. At least 32 random characters, different in every environment |
| `PUBLIC_URL` | API | Base address of the links in verification emails |
| `REDIS_URL` | API | Where rate limits are counted |
| `FORWARDED_ALLOW_IPS` | API | Proxies whose `X-Forwarded-For` is trusted. Only loopback by default. Never use `*` |
| `RABBITMQ_URL` | Workers | The broker, with the service's own user |
| `SMTP_HOST`, `SMTP_PORT` | Notifications worker | The mail server, without TLS or authentication |
| `MAIL_FROM` | Notifications worker | Sender of every email |
| `PROVIDER_DELAY_SECONDS` | Payments worker | How long the simulated provider takes to respond. Default `0` |
| `PROVIDER_FAILURE_RATE` | Payments worker | Share of provider calls that fail, from 0 to 1. Default `0` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | API, workers | Where traces are sent. Tracing is off without it |
| `OTEL_SERVICE_NAME` | API, workers | Name of the process in traces and logs |

The two provider settings are passed through from your shell, which makes failures easy to try out:

```bash
PROVIDER_FAILURE_RATE=0.5 docker compose up --detach
```

In PowerShell, where the variable then stays set for the whole session:

```powershell
$env:PROVIDER_FAILURE_RATE = "0.5"; docker compose up --detach
```

Half of the calls to the provider then fail, and each is retried after 30 seconds or more. To go
back, run `docker compose up --detach` without the variable. In PowerShell, remove it first with
`Remove-Item Env:PROVIDER_FAILURE_RATE`.

---

## API reference

The running API documents every request and response at **`/docs`**. Below, `…` stands for
`/organisations/{organisation_id}`.

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Whether the API can reach its database |
| `POST` | `/auth/register` | Create an account and email a verification link |
| `GET` | `/auth/verify-email` | Verify an address. Opened from the email |
| `POST` | `/auth/verification-email` | Send a new verification link |
| `POST` | `/auth/login` | Exchange an email and password for tokens |
| `POST` | `/auth/refresh` | Exchange a refresh token for new tokens |
| `POST` | `/auth/logout` | End one sign-in |
| `POST` | `/auth/logout-all` | End every sign-in of the user |
| `POST` | `/auth/password` | Change the password and end every sign-in |
| `GET` | `/users/me` | The signed-in user |
| `GET` | `/users/me/bookings` | The user's upcoming bookings in every organisation |
| `POST` `GET` | `/organisations` | Create an organisation, or list your own |
| `GET` `PUT` `DELETE` | `/organisations/{organisation_id}` | Read, replace or delete an organisation |
| `POST` `GET` | `…/members` | Add or list members |
| `GET` `PUT` `DELETE` | `…/members/{user_id}` | Read a member, change their role or remove them |
| `DELETE` | `…/members/me` | Leave the organisation |
| `POST` `GET` | `…/locations` | Create or list locations |
| `GET` `PUT` `DELETE` | `…/locations/{location_id}` | Read, replace or delete a location |
| `POST` `GET` | `…/locations/{location_id}/resources` | Create or list a location's resources |
| `GET` `PUT` `DELETE` | `…/resources/{resource_id}` | Read, replace or delete a resource |
| `GET` | `…/resources/{resource_id}/availability?date=YYYY-MM-DD` | Free periods on a local calendar day |
| `POST` `GET` | `…/resources/{resource_id}/bookings` | Book a resource, or list its bookings |
| `GET` | `…/bookings/{booking_id}` | Read a booking |
| `POST` | `…/bookings/{booking_id}/pay` | Pay for a held booking. Returns `202` |
| `POST` | `…/bookings/{booking_id}/cancel` | Cancel a booking |

### Conventions

- **Authentication.** Every login starts a sign-in, which lasts at most 30 days. Send
  `Authorization: Bearer <access_token>`. Access tokens last 15 minutes. A refresh token works once,
  and using it again ends the whole sign-in.
- **Email verification.** A new account can log in and set up an organisation, but not book, until
  its address is verified. Links work for 48 hours, and only the latest one is valid.
- **Updates and deletions.** `PUT` replaces every editable field. `DELETE` returns `409` for an
  organisation with locations, a location with resources and a resource that was ever booked.
- **Time.** Timestamps in requests need a UTC offset. Responses are in UTC.
- **Money.** Prices are integers in minor units, such as pence, of the organisation's currency.
- **Pagination.** Lists return `items` and `next_cursor`. Pass the cursor back as `cursor` to get
  the next page. `limit` ranges from 1 to 100 and defaults to 20.
- **Idempotency.** Send an `Idempotency-Key` header of up to 255 characters when booking. A repeated
  request returns the first booking in its current state.
- **Size.** Request bodies are limited to 16 KiB.

### Booking and paying

`POST …/resources/{resource_id}/bookings` returns `201 Created`:

```json
{
  "id": "01a2dfed-4afb-7a52-9d0c-3f1f5a0c2b44",
  "organisation_id": "01a2dfe5-3f24-7c43-8a51-0c6f8a7d1e02",
  "resource_id": "01a2dfea-42a1-7e19-b3f4-5a9d7c8e6f10",
  "user_id": "01a2dfe1-7802-7b8a-9e2f-1d3c5b7a9f08",
  "start": "2027-01-15T10:00:00Z",
  "end": "2027-01-15T11:00:00Z",
  "status": "held",
  "price": 2500,
  "hold_expires_at": "2027-01-04T09:10:00.123456Z",
  "payment_status": null,
  "created_at": "2027-01-04T09:00:00.123456Z"
}
```

`POST …/bookings/{booking_id}/pay` returns `202 Accepted` with `"payment_status": "charging"`. The
charge runs in the background, so poll the URL in the `Location` header until the status changes.
Paying again returns the booking and charges nothing more.

### Booking rules

A booking must:

1. start and end on a 15-minute boundary in the location's local time
2. fall within the opening hours of a single day
3. start in the future, at most 30 days from today
4. not overlap a held or confirmed booking of the same resource
5. leave the member with at most 30 upcoming bookings in the organisation

A booking costs the resource's hourly price for the time that actually passes, rounded half up to a
whole minor unit.

### Roles

| Permission | Member | Admin | Owner |
|---|:-:|:-:|:-:|
| View the organisation, its locations, resources and availability | Yes | Yes | Yes |
| Book, and view, pay for or cancel their own bookings | Yes | Yes | Yes |
| Leave the organisation | Yes | Yes | Yes |
| View, pay for and cancel everyone's bookings | | Yes | Yes |
| Manage locations and resources | | Yes | Yes |
| List members, and add or remove plain members | | Yes | Yes |
| Change roles, and add or remove admins and owners | | | Yes |
| Rename or delete the organisation | | | Yes |

An organisation always keeps at least one owner. Outsiders get `404` for everything in it. A member
whose role is too low gets `403`, or `404` for another member's booking.

### Rate limits

| Request | Limit | While Redis is unavailable |
|---|---|---|
| Log in | 10 in 15 minutes per email address, 30 a minute per client | Refused with `503` |
| Register | 20 an hour per client | Refused with `503` |
| Change the password | 10 in 15 minutes per user | Refused with `503` |
| Request a verification email | 5 a day per user | Refused with `503` |
| Add a member | 50 an hour per user, 100 an hour per client | Refused with `503` |
| Book | 20 a minute per user | Allowed |
| Refresh tokens | 10 a minute per sign-in | Allowed |
| Create an organisation | 10 a day per user, 30 a day per client | Allowed |
| Create a location or resource | 500 an hour per user, 1,000 an hour per client | Allowed |

A request over a limit returns `429` with a `Retry-After` header. A client is an IPv4 address or an
IPv6 `/64` network.

### Errors

Every error except the `503` of `/health` is an
[RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem details document with the media type
`application/problem+json`:

```json
{
  "type": "https://github.com/remoshan/holdfast-booking-platform#invalid-booking",
  "title": "Booking rule broken",
  "status": 422,
  "detail": "Bookings must start and end on a 15-minute boundary.",
  "instance": "/organisations/01a2dfe5-3f24-7c43-8a51-0c6f8a7d1e02/resources/01a2dfea-42a1-7e19-b3f4-5a9d7c8e6f10/bookings"
}
```

| Status | When |
|---|---|
| `401` | The access token is missing, invalid or expired, the refresh token or verification link is no longer valid, or the email address or password is wrong |
| `403` | The caller's role is too low, their email address is not verified, or their current password is wrong |
| `404` | The item does not exist, belongs to an organisation the caller is not in, or is another member's booking |
| `409` | The request conflicts with the current state, such as a taken slug or an expired hold |
| `413` | The body is larger than 16 KiB |
| `422` | The request is malformed or breaks a rule |
| `429` | A rate limit is exceeded. Carries `Retry-After` |
| `503` | The database or the rate limiter is unavailable. Carries `Retry-After` |

Most errors use the type `about:blank`. These types carry more meaning:

#### validation-error

`422`: the request is malformed. `errors` lists every invalid input with a JSON `pointer` into the
body, or the name of the `parameter` or `header`.

#### invalid-booking

`422`: the booking breaks one of the first three [booking rules](#booking-rules). `detail` says
which one.

#### booking-conflict

`409`: the resource is already booked for part of the requested period.

#### too-many-bookings

`409`: the member already has 30 upcoming bookings in the organisation.

#### idempotency-key-reused

`422`: the `Idempotency-Key` already made a booking for a different resource or period.

#### email-not-verified

`403`: the caller's email address is not verified. Open the link that was emailed on registration,
or request a new one with `POST /auth/verification-email`.

---

## Security

The code, configuration and dependencies were reviewed against the
[OWASP Top 10:2025](https://owasp.org/Top10/2025/):

| Category | Main controls |
|---|---|
| A01 Broken Access Control | Roles are read from the database on every request. Every tenant query is scoped to an organisation the caller belongs to. A permission matrix test calls every endpoint within an organisation as five kinds of caller |
| A02 Security Misconfiguration | Secrets have no defaults. The services' images run without root. On staging every container does, with a read-only file system, no Linux capabilities and resource limits. Bodies are capped at 16 KiB |
| A03 Software Supply Chain Failures | Packages are locked by hash, images are pinned by digest and actions by commit. pip-audit and Grype run on every build and every week. Published images carry a software bill of materials (SBOM) and a signed attestation |
| A04 Cryptographic Failures | Argon2id password hashes. Refresh and verification tokens are 256-bit random values, and the tables that check them hold only their SHA-256 hashes |
| A05 Injection | Bound parameters everywhere. Names and addresses must be one line without control characters. On staging, the application's database role can only read and write rows |
| A06 Insecure Design | Double booking is impossible at the database level. Prices are computed by the server. Holds, bookings per member and list sizes are bounded |
| A07 Authentication Failures | Rotating refresh tokens with reuse detection. Login limits per email address and per client. Identical responses and equal work for unknown email addresses and wrong passwords |
| A08 Software or Data Integrity Failures | Each service has its own broker user, and receivers check the sender of every message. Contracts between services are verified on every build |
| A09 Security Logging and Alerting Failures | Failed logins, token reuse and exceeded rate limits are logged with the client's address. The lines name users by id, never by email address, and contain no passwords. Staging alerts by email |
| A10 Mishandling of Exceptional Conditions | Every external call has a timeout. Unexpected errors return a generic `500`. Login limits fail closed |

Every response also carries these headers:

| Header | Value |
|---|---|
| `Cache-Control` | `no-store` |
| `Content-Security-Policy` | `default-src 'none'; frame-ancestors 'none'` |
| `Cross-Origin-Resource-Policy` | `same-origin` |
| `Referrer-Policy` | `no-referrer` |
| `Strict-Transport-Security` | `max-age=63072000; includeSubDomains` |
| `X-Content-Type-Options` | `nosniff` |
| `X-Frame-Options` | `DENY` |

The page at `/docs` has a policy of its own, which runs only Swagger UI's script and the page's own
inline script. The main accepted risks are listed under [Known limitations](#known-limitations).

---

## Observability

**Traces.** Everything a request sets off belongs to one trace, including work that runs later: the
trace context is stored with every job and message and continued when it runs. To follow a booking,
open Jaeger at http://localhost:16686, choose the service `bookings-api` and enter
`holdfast.booking.id=<booking id>` under **Attributes**.

**Logs.** The API and the workers write one JSON object per line to standard output:

```json
{"time": "2027-01-04T09:01:31.456789+00:00", "level": "INFO", "logger": "holdfast.messaging.jobs", "message": "Job 01a2dfee-aa67-7d06-a1f7-2e8c5b9d4a63 (bookings.charge_booking) succeeded", "service": "payments-worker", "trace_id": "0af7651916cd43dd8448eb211c80319c", "span_id": "b7ad6b7169203331"}
```

The trace id is the correlation id across services. The first command finds the trace ids of a
booking, the second every line of one trace. In PowerShell, use `Select-String` instead of `grep`:

```bash
docker compose logs --no-log-prefix bookings-api | grep <booking id>
docker compose logs --no-log-prefix | grep <trace id>
```

**Security events** have their own log lines: failed logins, reused refresh tokens, refused password
changes, exceeded rate limits, unreadable messages, and every registration, verification, login,
logout and password change.

---

## Testing

```bash
make test
```

There are 802 tests, and a full run takes 10 to 15 minutes on a development machine. Where a test
needs PostgreSQL, RabbitMQ, Redis or Mailpit, Testcontainers starts a real container from the image
version in `compose.yaml`. Nothing is mocked at the database or broker level.

| Suite | Location | What it covers |
|---|---|---|
| Unit | `*/tests/unit` | Booking rules, pricing, daylight saving, roles, tokens, settings and emails, without a database |
| Integration | `*/tests/integration` | Every endpoint over HTTP, every job and message handler, rate limits, security headers, and migrations applied, undone and applied again |
| Concurrency | `*/tests/concurrency` | 50 simultaneous requests for one slot make one booking. 50 retries with one key make one booking. Racing workers run each job once. A payments worker killed after the provider has charged leaves one charge. A notifications worker killed before the mail server has accepted the email leaves one email |
| Contracts | `*/tests/contracts` | Each receiver publishes the messages it accepts to `pacts/`, and each sender verifies its real messages against them, with Pact |
| Failure injection | `tests/saga` | All three services together, while workers die, the broker disconnects, the provider fails or stalls, and messages arrive twice or forged |

After every injected failure, the saga suite waits for the system to settle and then checks that the
three services agree about every booking: its status, the ledger, the provider's records and the
emails that were sent.

The services' tests connect to their databases with the same restricted roles as staging, so a
statement that needs more rights fails in the tests first.

---

## Continuous integration and delivery

```mermaid
flowchart LR
    pr(["Pull request"]) --> check["Lint, type-check, test"]
    pr --> audit["Audit dependencies"]
    pr --> rehearse["Build and scan images,<br/>rehearse the deployment,<br/>test the alerts"]
    main(["Push to main"]) --> check2["Lint, type-check, test"]
    main --> audit2["Audit dependencies"]
    check2 & audit2 --> publish["Build once, sign,<br/>publish to GHCR"]
    publish --> scan["Scan by digest"]
    scan --> deploy["Deploy to staging"]
```

- **Pull requests** run every check, build and scan the images, deploy them twice to a staging
  environment inside the CI runner and test every alert there.
- **Pushes to `main`** build each image once, publish it with an SBOM, provenance and a signed
  attestation, scan it by digest and deploy it. Without a staging server, the deployment is skipped.
- **Every Monday**, a workflow audits the locked packages and scans the published images again.
  Dependabot opens update pull requests every week.

With the [GitHub CLI](https://cli.github.com), anyone can verify where a published image came from.
The command needs a GitHub account, so run `gh auth login` first. In PowerShell, write it on one
line, without the backslashes:

```bash
gh attestation verify oci://ghcr.io/remoshan/holdfast-bookings:main \
  --repo remoshan/holdfast-booking-platform \
  --signer-workflow remoshan/holdfast-booking-platform/.github/workflows/ci.yml \
  --source-ref refs/heads/main
```

The scan fails on vulnerabilities of high or critical severity that have a fix. To accept one, name
it and the reason in a file called `.grype.yaml` at the root of the repository:

```yaml
ignore:
  - vulnerability: CVE-2026-0000
    reason: Why it does not affect Holdfast.
```

---

## Staging deployment

Staging runs the full stack on one Ubuntu server, from `compose.yaml` and the changes in
`compose.staging.yaml`.

```mermaid
flowchart TB
    users(["Clients"]) -->|"HTTPS"| caddy
    ci(["GitHub Actions"]) -->|"SSH: commit and image digests"| start
    ghcr[("GHCR")] -->|"images"| start

    subgraph server["Server"]
        caddy["Caddy<br/>TLS proxy"] --> api["API"]
        start["Deployment script"] --> api
        start --> workers["Workers"]
        api --> stores[("PostgreSQL, Redis,<br/>RabbitMQ")]
        workers --> stores
        api -.->|"logs"| journal[("System journal")]
        workers -.->|"logs"| journal
        journal --> alloy["Grafana Alloy"]
    end
    alloy -->|"redacted logs"| grafana["Grafana Cloud<br/>alerts"]
```

CI sends the server a commit of `main` and three image digests. The server fetches the commit, pulls
the images, stops the old version, applies the migrations and starts the new one, while Caddy holds
incoming requests for up to 30 seconds. The SSH key that CI uses can do nothing else.

### Setting it up

`ci.yml`, `audit.yml` and `deploy/staging/cloud-init.yaml` name this repository and its images. To
deploy a fork, replace those names first.

1. **Create a deployment key** outside the repository, with an empty passphrase:

   ```bash
   ssh-keygen -t ed25519 -f holdfast-deploy
   ```

2. **Create a server** with Ubuntu 26.04, an x86 processor, 4 GB of memory and a fixed IPv4 address.
   Give it your own SSH key for logging in, not the deployment key. As user data, paste
   `deploy/staging/cloud-init.yaml` with the contents of `holdfast-deploy.pub` in place of
   `ssh-ed25519 REPLACE-WITH-THE-DEPLOY-KEY`. If the hosting provider has its own firewall, open TCP
   ports 22, 80 and 443. The server is ready when `cloud-init status --wait` prints `status: done`.

3. **Create the environment** `staging` in the repository's settings, limit it to the branch `main`,
   and add the contents of `holdfast-deploy` as the secret `STAGING_SSH_KEY`. Then delete that file.

4. **Add two repository variables.** `STAGING_HOST_KEY` holds the contents of
   `/etc/ssh/ssh_host_ed25519_key.pub` on the server. `STAGING_HOST` is the server's name, which
   [sslip.io](https://sslip.io) derives from its address: `203-0-113-7.sslip.io` resolves to
   `203.0.113.7`.

5. **Push to `main`.** Check that the three packages on GHCR are public, since the server pulls them
   without an account.

6. **Connect Grafana Cloud** (optional). Create a free account and an access policy token with the
   scope `logs:write`. On grafana.com, the details of Loki, the log store of your Grafana Cloud
   stack, show its URL and user. Add these lines to `.env` in the server's checkout (see
   [Operating it](#operating-it)) and run `docker compose up --detach`:

   ```ini
   COMPOSE_PROFILES=logs
   LOKI_URL=<the Loki URL>/loki/api/v1/push
   LOKI_USER=<the Loki user>
   LOKI_TOKEN=<the token>
   ```

   For the alerts, create an email contact point named `Holdfast email` in Grafana, and a service
   account with the role Editor. Store its token as the environment secret `GRAFANA_TOKEN`, and
   Grafana's address as the repository variable `GRAFANA_URL`. The next deployment installs the
   alerts. To test them, run `docker compose stop bookings-api` on the server. An email arrives
   within ten minutes. Then run `docker compose start bookings-api`.

### Alerts

The rules in `deploy/grafana/alerts.yaml` match the log lines that reach Grafana Cloud, which sends
an email when one fires. CI tests them with `deploy/staging/test-alerts.sh`.

| Alert | Fires when |
|---|---|
| `ErrorLogged` | A process logs an error or crashes, a job is dead or a message is unreadable |
| `WorkerDisconnected` | A worker has had no connection to its database or RabbitMQ for 5 minutes |
| `PaymentJobFailed` | A job that charges, refunds or settles a payment fails, even if it will be retried |
| `RateLimiterUnavailable` | Redis is unavailable, so logins and registrations are refused |
| `AuthRefusals` | More than 20 requests to `/auth` are refused within 5 minutes |
| `RefreshTokenReused` | A refresh token is used twice, which can mean it was stolen |
| `StagingDown` | `/health` has not succeeded for 5 minutes, or no logs arrive |
| `ContainerRestarting` | The API, a worker or the proxy starts more than three times within an hour |

Grafana Cloud pauses a free instance that nobody opens for a while, and does not document whether
its alerts keep running, so open it every few days.

### Operating it

On the server, `sudo --login --user deploy` and `cd holdfast` lead to the checkout, where plain
`docker compose` commands act on staging.

| Task | Command or action |
|---|---|
| Read a log | `docker compose logs bookings-api` |
| Search all logs | In Grafana, under Explore: `{service_name="payments-worker"}`, or `{job="holdfast"} \|= "<trace id>"` |
| Find a failed container | `docker compose ps --all` |
| Open Mailpit, RabbitMQ and Jaeger | `ssh -L 9025:10.213.1.201:8025 -L 9672:10.213.1.202:15672 -L 9686:10.213.1.203:16686 <user>@<host>`, as the user that the hosting provider set up, then `http://localhost:9025`, `:9672` or `:9686`. RabbitMQ's user is `holdfast`, and its password is `RABBITMQ_HOLDFAST_PASSWORD` in `.env` |
| Roll back | Run the deployment job of an older CI run again, which GitHub allows for 30 days. If a migration was added since, undo it first with `docker compose run --rm <service>-migrate alembic downgrade <revision>`, where `<service>` is `bookings`, `payments` or `notifications`, and `<revision>` is the newest one that the older version has |
| Use another host name | Change `HOST` in `.env` and the variable `STAGING_HOST`, then run the deployment job again. If the weekly allowance of certificates for sslip.io is used up, the same name under nip.io works |
| Start from scratch | `docker compose down --volumes`, then run the deployment job again. This also deletes the TLS certificate, and Let's Encrypt issues only five a week for one name |

---

## Performance

Each index named below was added because a measurement justified it. The figures come from a
database with 1,029,604 bookings, 503,314 refresh tokens and 200 organisations, as the median of
seven warm runs in Docker Desktop on a development machine. The job poll was measured in a separate
run on a busier machine, so its two times compare only with each other.

| Query | Without index | With index | Index |
|---|---:|---:|---|
| A user's upcoming bookings | 117.6 ms | 1.10 ms | `ix_bookings_active_user_id_end` |
| A resource's bookings, first page | 21.5 ms | 0.17 ms | `ix_bookings_resource_id_id` |
| Delete a resource without bookings | 154.4 ms | 0.42 ms | `ix_bookings_resource_id_id` |
| A user's organisations | 2.18 ms | 0.32 ms | `ix_memberships_user_id` |
| Log out of a sign-in with 202 tokens | 112.3 ms | 9.04 ms | `ix_refresh_tokens_family_id` |
| Poll for the next job, 34,772 queued | 10.7 ms | 0.39 ms | `ix_jobs_queued_run_at` |
| Availability of the busiest resource | 0.21 ms | 0.20 ms | None needed: the exclusion constraint's index serves it |

Lists use keyset pagination, so deep pages stay fast:

| Rows skipped | `OFFSET` | Keyset |
|---:|---:|---:|
| 0 | 0.17 ms | 0.12 ms |
| 1,006 | 7.08 ms | 0.18 ms |
| 1,993 | 9.09 ms | 0.31 ms |

The measurements can be reproduced on an empty database. If yours already holds data, delete it
first with `docker compose down --volumes`. The worker is stopped so that its jobs do not disturb
the measurements:

```bash
make up
make seed
docker compose stop bookings-worker
make explain
docker compose start bookings-worker
```

Seeding takes 3 to 10 minutes. The seeded users are `user-00001@example.com` and onwards, with the
password `holdfast-seed-password`.

---

## Design decisions

These are the project's architecture decision records (ADRs), grouped by topic. Each gives the
decision and the reason, and the cost where it matters.

### Foundations

**ADR-0001: Python, FastAPI and PostgreSQL.** The domain needs a database that can enforce
non-overlapping time ranges by itself. PostgreSQL has range types and exclusion constraints, and
FastAPI brings an async stack with generated API documentation. Tests need Docker, because they run
against the real database.

**ADR-0002: Strict layers.** `api`, `services`, `repositories` and `domain` import only downwards.
Ports and adapters would add an interface for every repository without a second implementation to
justify it. The cost is mapping between table records and domain entities.

**ADR-0003: UUIDv7 primary keys, generated by the database.** Unlike integers, they cannot be
enumerated. Unlike UUIDv4, they are time-ordered, so inserts do not scatter across the index. A key
reveals when its row was created.

**ADR-0004: Errors are RFC 9457 problem details.** One standard format replaces FastAPI's two. Types
link to this README and are part of the API contract.

**ADR-0005: The organisation is part of the URL path.** The tenant is visible in URLs and access
logs, unlike in a header. Composite foreign keys enforce the same boundary in the database.

### Bookings

**ADR-0006: Periods are UTC ranges, checked against local rules.** A `tstzrange` makes overlap a
native operator. Opening hours stay in local time, and prices use elapsed time.

**ADR-0007: An exclusion constraint prevents double booking.** Row locks and advisory locks only
work while every code path remembers to take them, and they also serialise bookings that cannot
overlap. Inserts use `ON CONFLICT DO NOTHING`, because plain inserts that collide wait for each
other and can deadlock. The cost is that adding a status that frees its slot means rebuilding the
constraint, which locks the table for minutes at a million bookings.

**ADR-0010: Lists use keyset pagination.** Deep pages stay fast, and new rows do not shift the pages
that follow. There are no page numbers and no totals.

**ADR-0011: Indexes follow measurements.** Candidates are compared on a million bookings, and
migrations build them with `CREATE INDEX CONCURRENTLY`, so writes continue while they run.

**ADR-0013: Holds expire through a job queued with each hold.** A periodic sweep would query even
when nothing is held. Treating overdue holds as free without a job is not possible, because an
exclusion constraint cannot depend on the current time. If no worker runs, slots stay blocked, which
is the safe direction.

**ADR-0014: Idempotency keys are a column of the booking.** The key commits with the booking it
made, so there is no second table to keep consistent or clean up. A retry returns the booking as it
is now, not the original response.

### Accounts

**ADR-0008: Short-lived access tokens and rotating refresh tokens.** Access tokens need no database
lookup. A refresh token that is used twice may have been stolen, so it ends the sign-in, even if the
client only repeated a request. An issued access token stays valid for up to 15 minutes after
logging out.

**ADR-0009: Roles belong to memberships, and the service layer enforces them.** One user can have a
different role in every organisation. Every use case within an organisation checks the role itself,
so no route can skip it. The cost is one query per request, but a changed role takes effect
immediately.

**ADR-0020: Rate limits are fixed-window counters in Redis.** All API instances share them, and they
expire by themselves. Limits that protect accounts fail closed, and those that protect capacity fail
open. The cost is one more service to run, and up to twice a limit can pass where two windows meet.

**ADR-0021: Opening the emailed link verifies the address.** The API has no front end that could
serve a confirmation page. The cost is that a mail scanner that opens links verifies the address
too.

### Services and messaging

**ADR-0012: Background jobs live in a PostgreSQL table.** A job commits with the change that needs
it, which a separate broker cannot offer. Each running job holds a database connection, so jobs must
stay short.

**ADR-0015: Messages leave through an outbox and arrive as jobs.** Publishing after the commit loses
messages in a crash, and change data capture needs far more infrastructure. Delivery is at least
once, and receivers discard duplicates by message id.

**ADR-0016: Only payments and notifications are separate services.** Both wait for external systems
that fail on their own schedule. Bookings, accounts and availability stay together, because the
constraints that prevent double booking and isolate tenants work only within one database. The cost
is three databases to operate, and payments that complete after the request that asks for them.

**ADR-0017: The booking service orchestrates the payment saga.** Every decision depends on the state
of the hold, so it is made in one place, under one lock. Notifications are choreographed: they react
to events and never receive commands. The cost is that a charge that succeeds too late is refunded
rather than prevented, because only the provider knows whether money moved.

### Operations

**ADR-0018: Messages and jobs carry their trace context.** Automatic instrumentation loses the trace
whenever work waits in a table. The API ignores trace headers from clients, so they cannot influence
sampling.

**ADR-0019: Logs are JSON lines on standard output.** The standard library's logging is enough, and
the trace id serves as the correlation id. Tracebacks stay on their line, escaped.

**ADR-0022: Two database roles per service.** Migrations run as the owner. The API and the workers
use a role that can only read and write rows, so an injected statement could not change the schema
or reach the server's files and programs, though it could still change every row. Staging and the
services' tests use these roles. The local stack connects as the superuser.

**ADR-0023: Images are built once and identified by digest.** What was scanned is exactly what is
deployed. Tags can move, so no deployment relies on them. The cost is that each image is published
before it is scanned.

**ADR-0024: The staging server deploys itself on CI's request.** Giving CI access to Docker on the
server would give it root. The deployment key can only name a commit of `main` and three digests of
Holdfast's images. The server trusts `main` fully, so whoever can merge to it controls the server.

**ADR-0025: Alerts are built on logs alone.** There are no separate metrics to operate. Alloy reads
the system journal, because access to the Docker socket would give it control of the server, and
removes everything that could contain a secret before a line leaves. The cost is that a worker that
hangs raises no alert.

---

## Project structure

```
.github/
├── workflows/ci.yml             checks, image builds, deployment
├── workflows/audit.yml          weekly vulnerability scan
└── dependabot.yml               weekly dependency updates

services/
├── bookings/
│   ├── src/holdfast/bookings/
│   │   ├── main.py              application factory
│   │   ├── server.py            API process
│   │   ├── worker.py            worker process
│   │   ├── api/                 routers, schemas, middleware, error mapping
│   │   ├── services/            use cases, permissions, events, jobs, payment saga
│   │   ├── repositories/        table mappings and queries
│   │   ├── domain/              entities and booking rules
│   │   └── core/                settings, password hashing, tokens, rate limiter
│   ├── migrations/              Alembic migrations
│   ├── scripts/                 seed data and query measurements
│   └── tests/                   unit, integration, concurrency, contracts
├── notifications/
│   ├── src/holdfast/notifications/
│   │   ├── worker.py            worker process
│   │   ├── config.py            settings
│   │   ├── events.py            events it receives
│   │   ├── handlers.py          what it does with each event
│   │   ├── emails.py            text of each email
│   │   ├── mailer.py            SMTP delivery
│   │   └── records.py           table mappings
│   ├── migrations/
│   └── tests/
└── payments/
    ├── src/holdfast/payments/
    │   ├── worker.py            worker process
    │   ├── config.py            settings
    │   ├── messages.py          commands and outcomes
    │   ├── handlers.py          charge and refund logic
    │   ├── provider.py          simulated payment provider
    │   └── records.py           table mappings
    ├── migrations/
    └── tests/

libs/
├── messaging/                   envelope, job queue, outbox, inbox, worker
└── observability/               tracing set-up and JSON logging

tests/saga/                      failure-injection suite for all three services
pacts/                           message contracts between the services

deploy/
├── staging/                     server set-up, deployment script, alert test
├── postgres/roles.sql           database roles
├── rabbitmq/                    exchange, queues, users, permissions, limits
├── caddy/Caddyfile              TLS proxy
├── alloy/config.alloy           log shipping and redaction
└── grafana/alerts.yaml          alert rules

compose.yaml                     local stack
compose.staging.yaml             staging overrides
Dockerfile                       one image per service
Makefile                         development commands
pyproject.toml                   workspace, development tools, lint rules
```

---

## Known limitations

These are deliberate, and documented rather than hidden.

**The payment provider is simulated.** It keeps its own records, honours idempotency keys and can be
slow or unavailable, but it moves no money.

**There is no front end.** Holdfast is an API with interactive documentation.

**Bookings cannot span two days.** They must fit within one day's opening hours.

**Access tokens outlive a logout.** They are verified without a database lookup, so an issued token
keeps working for up to 15 minutes.

**No multi-factor authentication.** New passwords are not checked against lists of leaked passwords
either.

**A forgotten password cannot be reset.** Changing it needs the current one. An address that someone
else registered therefore stays taken.

**Registering and adding a member reveal whether an address has an account.** Registering a known
address returns `409`, and adding an unknown one as a member returns `404`. Both are
[rate-limited](#rate-limits).

**An account can be locked out for 15 minutes at a time.** Anyone who knows its email address can
use up its login attempts. The limit exists to stop password guessing.

**An email can arrive more than once.** It is sent again if the mail server accepts it, but the
notifications worker then stops, loses its database connection or gets the server's reply too late.
All copies have the same `Message-ID`.

**Logging in and registering stop while Redis is unavailable.** Failing open would let an attacker
disable the limits. Signed-in users can still book and pay, but cannot change their password, add
members or request a verification email.

**A payment that fails for four hours needs a manual replay.** See
[Replaying a dead job](#replaying-a-dead-job).

**`/docs` loads Swagger UI from a CDN.** The content security policy allows no scripts from other
sites, but the files have no integrity hash.

**Staging is a single server.** It has no redundancy and no backups, and holds test data only. Its
emails stay in its own Mailpit.

---

## References

- [PostgreSQL: Exclusion constraints](https://www.postgresql.org/docs/current/ddl-constraints.html#DDL-CONSTRAINTS-EXCLUSION)
- [Saga pattern](https://microservices.io/patterns/data/saga.html) and
  [Transactional outbox pattern](https://microservices.io/patterns/data/transactional-outbox.html),
  Chris Richardson
- [RFC 9457: Problem Details for HTTP APIs](https://www.rfc-editor.org/rfc/rfc9457)
- [RFC 9106: Argon2 Memory-Hard Function](https://www.rfc-editor.org/rfc/rfc9106)
- [W3C Trace Context](https://www.w3.org/TR/trace-context/)
- [OWASP Top 10:2025](https://owasp.org/Top10/2025/)

---

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 Francis Remoshan.

---

<p align="center"><sub>Built by <a href="https://francis-remoshan.vercel.app/">Francis Remoshan</a>.</sub></p>
