# Holdfast

[![CI](https://github.com/remoshan/holdfast-booking-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/remoshan/holdfast-booking-platform/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A multi-tenant booking platform for shared spaces. Organisations list desks and meeting rooms, members reserve time slots, and the system guarantees no double-booking, even when fifty people click "Book" on the same room at the same moment.

The name is the promise: a reservation hold that holds fast.

## Guarantees

1. **No double-booking.** No two active bookings overlap on the same resource. A Postgres exclusion constraint enforces this, so it holds however many requests race for the same slot.
2. **Tenant isolation.** A user can never read or change another organisation's data. Every request carries a signed access token, every query on tenant data is scoped to an organisation the caller belongs to, or to the caller, and requests from outside an organisation return `404`, so they leak nothing. Two things do show, as Security describes: whether a slug is taken, since slugs are public handles, and, by timing, whether an organisation exists whose id an outsider already holds.
3. **Holds expire.** A booking that costs something holds its slot for 10 minutes. If it is not paid for by then, a background job expires it and frees the slot, and a charge whose success arrives later is refunded in full.
4. **Retrying is safe.** A booking request sent again with the same `Idempotency-Key` returns the booking the first request made, however many copies arrive at once.
5. **Background work survives crashes.** A job runs inside the transaction that claimed it, so a worker killed mid-job leaves the job to run again, with none of its database work lost or applied twice. An event is published exactly when the change it announces commits, and a service that receives it twice acts on it once (ADR-0015). An email is the one exception: once the mail server has accepted it, anything that stops the notifications service's job committing, such as its worker dying, its database connection dropping or the server's reply arriving too late, makes the next attempt send it again (ADR-0012).
6. **Paying is safe.** A booking is charged at most once and confirmed only once its charge has succeeded, and every charge that pays for no confirmed booking, because it landed after the hold ran out or the booking was cancelled, is refunded in full, exactly once (ADR-0017). The failure-injection suite checks that this holds through every failure the saga must survive.

## Roadmap

Each phase ends with a deployable system, a merged pull request and its architecture decisions recorded below.

| Phase | Focus | Status |
| --- | --- | --- |
| 0 | Foundations: Compose, CI, migrations, health check | Done |
| 1 | Core API: CRUD, availability search, problem+json errors | Done |
| 2 | No double-booking: exclusion constraint, concurrency tests | Done |
| 3 | Authentication and per-organisation roles | Done |
| 4 | Data under pressure: indexes, query plans, pagination at depth | Done |
| 5 | Background work: expiring holds, job queue, idempotency | Done |
| 6 | Payment saga, outbox, two extracted services | Done |
| 7 | Hardening: OWASP review, rate limits, tracing, a staging server with alerts | Done |

## Tech stack

| Concern | Choice |
| --- | --- |
| Language and framework | Python 3.14, FastAPI |
| Database | PostgreSQL 18 |
| Data access and migrations | SQLAlchemy 2.1 (async, asyncpg), Alembic |
| Settings and validation | Pydantic v2, pydantic-settings |
| Authentication | JWT access tokens (PyJWT), Argon2id password hashing (argon2-cffi) |
| Background jobs | A job table in Postgres and a worker process (`FOR UPDATE SKIP LOCKED`) |
| Messaging | RabbitMQ 4.4 through aio-pika, behind a transactional outbox and inbox in Postgres |
| Rate limits | Redis 8, with fixed-window counters per client, user, email address and sign-in |
| Email | Sent by the notifications service over SMTP, from the standard library; Mailpit catches it locally |
| Observability | OpenTelemetry traces, exported over OTLP to Jaeger, and logs as lines of JSON that name their trace. Grafana Alloy sends staging's logs to Grafana Cloud, which alerts on them |
| Testing | pytest, HTTPX, Testcontainers (real Postgres, RabbitMQ, Redis and Mailpit, never SQLite), Pact for the messages between services |
| Quality gates | Ruff, mypy (strict), import-linter, pre-commit, pip-audit |
| Packaging | uv, as a workspace with one project per service and per shared library, and one for the failure-injection suite |
| Local environment | Docker Compose, Make |
| Staging | One Ubuntu server running Docker Compose behind Caddy, which gets its certificate from Let's Encrypt |
| CI and delivery | GitHub Actions, images published to the GitHub Container Registry, Grype to scan them, and Dependabot for updates |

## Getting started

Prerequisites: [Docker](https://docs.docker.com/get-docker/), [uv](https://docs.astral.sh/uv/) 0.13, from 0.13.6, and GNU Make.

```bash
git clone https://github.com/remoshan/holdfast-booking-platform.git
cd holdfast-booking-platform
make install   # create the virtualenv and install the pre-commit hooks
make up        # build and start the databases, RabbitMQ, Redis, Mailpit and Jaeger, run migrations, start the API and the workers
```

The API is then available at <http://localhost:8000>, with interactive OpenAPI docs at <http://localhost:8000/docs>. To try it there, register with `POST /auth/register`, open the link in the verification email that arrives in Mailpit, log in with `POST /auth/login`, then choose **Authorize** and paste the `access_token`. To pay for a booking that costs something, send `{"payment_method": "pm_card_ok"}` to its `…/pay`. The emails the notifications service sends, such as verification links, booking confirmations and reminders, arrive in Mailpit at <http://localhost:8025>, and RabbitMQ's management UI, at <http://localhost:15672> with `holdfast`, its administrator, as user and password, shows the messages between services. Jaeger, at <http://localhost:16686>, shows the trace of each request through the services, and `docker compose logs` shows every process's log lines (see Tracing and logs). Stop everything with `make down`.

The booking service's Postgres listens on `127.0.0.1:15432` for local tools, with `holdfast` as user, password and database. The uncommon port avoids any other Postgres on your machine, and the server is not reachable from the network. The notifications and payments services' databases are reachable only inside Compose: `docker compose exec notifications-database psql -U notifications`, and likewise with `payments`.

### Commands

| Command | What it does |
| --- | --- |
| `make install` | Install dependencies and the pre-commit hooks |
| `make up` / `make down` | Start or stop the full stack in Docker |
| `make migrate` | Apply new migrations to each service's running database |
| `make seed` | Fill the empty local database with a million bookings, in three minutes or more |
| `make explain` | Measure the hot queries with `EXPLAIN ANALYZE`, before and after their indexes |
| `make format` | Format code and apply safe lint fixes |
| `make lint` | Ruff lint and format check, plus each service's and each library's import rules, which `make imports` checks alone |
| `make typecheck` | mypy in strict mode |
| `make contracts` | Write each receiving service's contracts to `pacts/`, from its tests |
| `make test` | Run the test suites, after `make contracts` (needs Docker for Testcontainers) |
| `make check` | Lint, type-check and test: what CI runs, before it checks that the tests changed no contract in `pacts/` |
| `make audit` | Check every third-party package in `uv.lock`, for every platform, against the vulnerabilities PyPI lists, with pip-audit: CI runs it on every build, and a workflow of its own every Monday |

Run `uv sync` from the repository root. In a service's folder it would install only that service and remove the shared development tools, pre-commit among them, until the next sync from the root.

### Configuration

Each process reads only the variables it needs: the booking service's worker never holds the key that signs access tokens, and only the notifications service talks to the mail server. What the table says Compose sets is in `compose.yaml`, for local development; staging's values are in `compose.staging.yaml`.

| Variable | Used by | Description |
| --- | --- | --- |
| `DATABASE_URL` | All | SQLAlchemy URL with the asyncpg driver, e.g. `postgresql+asyncpg://user:password@host:5432/holdfast`. Each service has a database of its own. Compose connects every process as the database's superuser; on staging, each service connects as the two roles in `deploy/postgres`, its owner for the migrations and its app role for the API and the workers (ADR-0022). |
| `JWT_SECRET` | Bookings API | Key that signs access tokens: at least 32 random characters, different in every environment. Compose sets a value for local development only. |
| `PUBLIC_URL` | Bookings API | Where clients reach the API, e.g. `https://api.example.com`: the links in verification emails point there. A link's address never comes from a request's `Host` header, which a client could point at a server of its own. Compose sets `http://127.0.0.1:8000`. |
| `RABBITMQ_URL` | Every worker | Broker the services' workers exchange their messages through, logged in to as the service's own user, e.g. `amqp://bookings:password@host:5672/`: the other services accept its messages only from that user. Compose gives each worker its own |
| `SMTP_HOST`, `SMTP_PORT` | Notifications worker | Mail server that relays the emails, without TLS or authentication; Compose points them at Mailpit |
| `MAIL_FROM` | Notifications worker | Sender of every email, e.g. `Holdfast <bookings@example.com>` |
| `PROVIDER_DELAY_SECONDS` | Payments worker | How long the simulated payment provider takes to answer the first charge, and the first refund, of each booking; 0 by default. A repeat is answered at once, from the provider's books, so above the 10-second provider timeout each of those first calls times out after the provider acted, and its retry finds what was done. Compose passes it on from the shell that runs `make up`. |
| `PROVIDER_FAILURE_RATE` | Payments worker | The share of calls, from 0 to 1, that the simulated provider refuses as unavailable before it does anything; 0 by default. A refused call is retried. Compose passes it on from the shell that runs `make up`. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | The API and every worker | Where the process sends its traces, over OTLP and HTTP, e.g. `http://jaeger:4318`. It alone turns tracing on: without it, the process records no spans, and its log lines name a trace only when their work arrived carrying one, as a message or job from a process that traces does. Compose points it at Jaeger. OpenTelemetry's variables for the sampler, such as `OTEL_TRACES_SAMPLER`, the batching and the exporter's headers and timeout apply too. |
| `OTEL_SERVICE_NAME` | The API and every worker | The name the process's spans and log lines carry, such as `bookings-api`; Compose names each process |
| `REDIS_URL` | Bookings API | Where the API counts requests against its rate limits, e.g. `redis://host:6379/0`; Compose points it at its Redis. A request Redis cannot count within half a second, because it is away, slow or busy, is refused with `503` if it registers, logs in, changes a password, asks for a verification email or adds a member, and let through unlimited otherwise: booking, refreshing, and creating organisations, locations and resources. |
| `FORWARDED_ALLOW_IPS` | Bookings API | The addresses, or networks in CIDR notation, whose `X-Forwarded-For` uvicorn trusts for a request's client address, which the limits per client count; only `127.0.0.1` and `::1` by default. Behind a proxy, set it to the address the API sees the proxy connect from, such as the Compose network's gateway for a proxy on the host, or, as on staging, the fixed address of a proxy in a container. Never `*`: every client could then name its own address. |

## API

Every path that belongs to a tenant starts with `/organisations/{organisation_id}`, shortened to `…` below. Every endpoint except `/health`, registering, opening a verification link, logging in, refreshing and logging out needs an access token. The running API documents every request and response at `/docs`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Report whether the API can reach its database |
| `POST` | `/auth/register` | Create an account, and email its address a verification link |
| `GET` | `/auth/verify-email` | Verify your email address: the link emailed to you |
| `POST` | `/auth/verification-email` | Email yourself a new verification link |
| `POST` | `/auth/login` | Exchange an email and password for tokens |
| `POST` | `/auth/refresh` | Exchange a refresh token for new tokens |
| `POST` | `/auth/logout` | End the sign-in a refresh token belongs to |
| `POST` | `/auth/logout-all` | End every sign-in of yours |
| `POST` | `/auth/password` | Change your password, given the current one, ending every sign-in |
| `GET` | `/users/me` | Get the signed-in user, with when their email address was verified |
| `GET` | `/users/me/bookings` | List your held and confirmed bookings that have not ended, soonest first, in every organisation you belong to |
| `POST`, `GET` | `/organisations` | Create an organisation, or list your own |
| `GET`, `PUT`, `DELETE` | `/organisations/{organisation_id}` | Get, replace or delete an organisation |
| `POST`, `GET` | `…/members` | Add a member or list members |
| `GET`, `PUT`, `DELETE` | `…/members/{user_id}` | Get a member, change their role or remove them |
| `DELETE` | `…/members/me` | Leave the organisation |
| `POST`, `GET` | `…/locations` | Create or list locations |
| `GET`, `PUT`, `DELETE` | `…/locations/{location_id}` | Get, replace or delete a location |
| `POST`, `GET` | `…/locations/{location_id}/resources` | Create or list a location's resources |
| `GET`, `PUT`, `DELETE` | `…/resources/{resource_id}` | Get, replace or delete a resource |
| `GET` | `…/resources/{resource_id}/availability?date=YYYY-MM-DD` | Free periods on a day in the location's time zone |
| `POST`, `GET` | `…/resources/{resource_id}/bookings` | Book a resource or list its bookings |
| `GET` | `…/bookings/{booking_id}` | Get a booking |
| `POST` | `…/bookings/{booking_id}/pay` | Pay for a held booking; answers `202` while the charge runs |
| `POST` | `…/bookings/{booking_id}/cancel` | Cancel a booking |

### Conventions

- **Authentication.** Logging in returns an access token that lasts 15 minutes and a refresh token. Send the access token as `Authorization: Bearer <token>`. A refresh token works once: `POST /auth/refresh` returns a new pair, and sending a used refresh token again ends that whole sign-in. A sign-in lasts 30 days from logging in, however often it is refreshed. Changing your password ends every sign-in of yours, so that whoever else knew the old one is signed out too, and `POST /auth/logout-all` does the same without the change; access tokens already issued last out their 15 minutes.
- **Email verification.** Registering emails a link that verifies the address as soon as it is opened. Until it is, booking is refused with `403` and the `email-not-verified` problem; logging in and everything else work, so that you can set up and ask for a new link. A link works for 48 hours, and only the latest one sent: `POST /auth/verification-email` sends a new one. Opening a link again does no harm. Accounts registered before verification existed must verify too (ADR-0021).
- **Updates.** `PUT` replaces every editable field. Deleting an organisation, location or resource that still has locations, resources or bookings is refused with `409`.
- **Time.** Request timestamps must include a UTC offset, and responses are in UTC. Opening hours and booking rules use the location's time zone.
- **Text.** Names and addresses are one line of text, without control characters, since they go into emails and logs. A request body may be at most 16 KiB.
- **Money.** Prices are integers in minor units, such as cents, of the organisation's currency. The currency is set when the organisation is created and never changes.
- **Pagination.** Lists return `{"items": [...], "next_cursor": "..."}`. Pass `next_cursor` back as `cursor` for the next page; it is `null` on the last page. `limit` is 1 to 100 and defaults to 20. Items come in the order they were created, except members, who come in the order their accounts were, and your bookings, which come soonest first.
- **Paying.** `POST …/pay` takes `{"payment_method": "<token>"}`, the token a payment provider's checkout gives whoever pays, and answers `202 Accepted` with the booking and a `Location` to follow. Its `payment_status` is `charging` until the outcome arrives, normally within seconds: then `paid`, and the booking is confirmed; `declined`, and the booking is cancelled, or expired if its hold ran out meanwhile; or `refunding`, then `refunded`, for a charge that pays for nothing. Paying again returns the booking as it is now and charges nothing more. The simulated provider takes the cards listed under Background work.
- **Idempotency.** Send `Idempotency-Key` with a unique value, such as a UUID, when booking. Repeating the request with the same key returns `201` with the booking the first request made, in its current state, instead of booking again. Keys belong to the user who sends them and have at most 255 characters. Reusing a key for a different booking request returns `422`, and a request that failed leaves its key unused.
- **Rate limits.** Logging in is limited to 10 attempts for one email address in 15 minutes, and 30 from one client in a minute; registering, to 20 from one client in an hour; changing a password, to 10 attempts for one account in 15 minutes; asking for a verification email, to 5 for one account in a day; refreshing, to 10 times for one sign-in in a minute; booking, to 20 requests by one user in a minute; adding members, to 100 from one client and 50 by one user in an hour; creating organisations, to 30 from one client and 10 by one user in a day; and creating locations and resources, which count together, to 1,000 from one client and 500 by one user in an hour. A client is its address, and a whole IPv6 /64 counts as one. Every attempt counts, whether it succeeds or not, and a request over a limit is refused with `429 Too Many Requests`, whose `Retry-After` says how many seconds to wait. While the limits cannot be counted, registering, logging in, changing a password, asking for a verification email and adding members are refused with `503 Service Unavailable` and `Retry-After`, and everything else goes on unlimited (ADR-0020).

### Roles

Each member of an organisation has one role, and each role may do everything the roles to its left may.

| | Member | Admin | Owner |
| --- | :-: | :-: | :-: |
| See the organisation, its locations, resources and availability | ✓ | ✓ | ✓ |
| Book, and see, pay for or cancel their own bookings | ✓ | ✓ | ✓ |
| Leave the organisation | ✓ | ✓ | ✓ |
| See, pay for and cancel everyone's bookings | | ✓ | ✓ |
| Manage locations and resources | | ✓ | ✓ |
| See the member list, and add or remove plain members | | ✓ | ✓ |
| Change roles, and add or remove admins and owners | | | ✓ |
| Rename or delete the organisation | | | ✓ |

Whoever creates an organisation becomes its owner, and an organisation always keeps at least one owner: its last owner cannot leave, but must first make someone else an owner, or delete it. A member who leaves keeps no access, while their bookings stay with the organisation, as a removed member's do. Anyone outside the organisation gets `404` for everything in it. A member whose role is too low gets `403`, except that other people's bookings simply look missing (`404`) to a plain member.

### Booking rules

A booking must:

1. start and end on a 15-minute boundary in the location's local time;
2. fall within the location's opening hours on a single day, so there are no overnight bookings;
3. start no earlier than now and at most 30 days from today;
4. not overlap an active booking of the same resource. Postgres enforces this rule itself, so it holds even when many requests arrive at once;
5. leave its booker with at most 30 upcoming bookings in the organisation, held or confirmed ones that have not ended: about one a day across the horizon, so that no one can claim most of an organisation's calendar in small pieces. A booking may fill a whole day's opening hours, though, so in an organisation with a single resource one member can still hold most of the horizon's days. A member's bookings in an organisation take turns on a lock of their own, so that two at once cannot both pass the count.

A booking costs the resource's hourly price for the time that actually elapses, rounded half up to a whole minor unit.

### Booking lifecycle

```mermaid
stateDiagram-v2
    [*] --> held: it costs something
    [*] --> confirmed: it is free
    held --> confirmed: its charge succeeds within 10 minutes
    held --> cancelled: its charge is declined, or someone cancels it
    held --> expired: the hold runs out
    confirmed --> cancelled: before it starts
```

A booking's payment has a state of its own, since money can still move after the booking has stopped holding its slot:

```mermaid
stateDiagram-v2
    [*] --> charging: POST …/pay while the hold lasts
    charging --> paid: its success arrives while the hold lasts
    charging --> declined: the charge is declined
    charging --> refunding: its success arrives after the hold ran out, or after a cancellation
    paid --> refunding: the booking is cancelled
    refunding --> refunded: the refund is made
```

Held and confirmed bookings keep their slot; cancelled and expired bookings free it. The booker, an admin or an owner pays for a held booking with `POST …/pay` while the hold lasts, and the charge runs in the payments service: a success confirms the booking, and a decline cancels it, or expires it if the hold ran out meanwhile. A charge whose success arrives after the hold ran out, or after the booking was cancelled, is refunded in full, and so is a paid booking that is cancelled. An outcome takes a few seconds to come back, or about 30 with `pm_card_slow`, so a booking paid for in the last moments of its hold can be charged in time and still be refunded. A booking can be cancelled until it starts, even while its charge is in flight, and cancelling a booking that is already cancelled or expired changes nothing. Bookings confirmed through `POST …/confirm`, which stood in for paying until Phase 6, have a price but no payment, so cancelling one refunds nothing. The booker is emailed when a booking is confirmed, with the amount paid if it cost something; when its payment is declined, instead of a cancellation email; when it is cancelled; and when a refund is made. A confirmed booking also gets a reminder email 24 hours before it starts, unless it was confirmed less than 24 hours before its start, or it was confirmed before Phase 5 and starts within a day of migration 0008 running. A booker who has left the organisation is sent nothing, though a charge or refund of theirs still goes through.

### Errors

Every error the API answers is an [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem details document, sent as `application/problem+json`, except the `503` of `/health`, whose body is `{"status": "unavailable"}`. For example:

```json
{
  "type": "https://github.com/remoshan/holdfast-booking-platform#invalid-booking",
  "title": "Booking rule broken",
  "status": 422,
  "detail": "Bookings must start and end on a 15-minute boundary.",
  "instance": "/organisations/0199.../resources/0199.../bookings"
}
```

Errors that the HTTP status explains fully, such as `401 Unauthorized`, `403 Forbidden`, `404 Not Found` or a `409 Conflict` for a taken slug, a hold that has run out or a booking that cannot be paid for, or a `429 Too Many Requests` or `503 Service Unavailable`, use the type `about:blank`; every `401` also carries `WWW-Authenticate: Bearer`, and every `429` and `503` problem carries `Retry-After`. A `503` means that the rate limits could not be counted, or that the database could not serve the request: it could not be reached within 5 seconds, or one statement ran for 10, waiting for locks included. A body over 16 KiB is refused with `413 Content Too Large`: before any route runs when the request announces its length, and once more than 16 KiB of it have been read when it streams in without announcing it. A route that takes no body never reads one, and uvicorn throws it away. These problem types carry more meaning:

#### validation-error

`422`: the request is malformed. `errors` lists every invalid input, with a JSON `pointer` into the body, `#` for the body as a whole, or the name of the `parameter` or `header`.

#### invalid-booking

`422`: the booking breaks one of the booking rules; `detail` says which one.

#### booking-conflict

`409`: the resource is already booked for part of the requested period.

#### too-many-bookings

`409`: the booker already holds 30 upcoming bookings in the organisation. Cancelling one, or one ending, frees a place.

#### idempotency-key-reused

`422`: the `Idempotency-Key` already made a booking, for a different resource or period.

#### email-not-verified

`403`: the booker's email address is not verified yet. Open the link emailed to it when the account registered, or ask for a new one with `POST /auth/verification-email`.

### Security headers

Every response of the API carries headers that make a browser treat it as data:

| Header | Value | Why |
| --- | --- | --- |
| `Cache-Control` | `no-store` | Tokens and bookings stay out of every cache |
| `Content-Security-Policy` | `default-src 'none'; frame-ancestors 'none'` | A response loads and runs nothing, and no page may frame it |
| `Cross-Origin-Resource-Policy` | `same-origin` | No page on another site may load a response into itself |
| `Referrer-Policy` | `no-referrer` | No address leaks to another site |
| `Strict-Transport-Security` | `max-age=63072000; includeSubDomains` | A browser that has reached the API over HTTPS uses nothing else for two years |
| `X-Content-Type-Options` | `nosniff` | A browser never reads a response as another type than it says |
| `X-Frame-Options` | `DENY` | Forbids framing in browsers that predate `frame-ancestors` |

The interactive docs at `/docs` are the one page the API serves, and set a policy of their own. It allows Swagger UI's script and stylesheet from their folder on cdn.jsdelivr.net, and the one inline script that FastAPI writes to start it, by its SHA-256 hash, so no other inline script can run; the inline styles and icons that Swagger UI adds as it renders; FastAPI's favicon; and requests to the API itself. ReDoc and the page that finishes an OAuth2 flow are not served, and responses carry no `Server` header. The API sends no CORS headers, so no page on another site may read its responses.

## Background work

`make up` also starts a worker for each service. The booking service's, `python -m holdfast.bookings.worker`, runs the jobs that the API queues in the `jobs` table, in the same transaction as the change that needs them. The queue itself belongs to the messaging library in `libs/messaging`, which the services share. Once a day the worker also deletes the refresh tokens of sign-ins that have ended, whose tokens have all expired or been revoked. A sign-in with a live token keeps its used ones, because a used token sent again must still find its sign-in to end it (ADR-0008). Deleting twice changes nothing, so this cleanup needs no job of its own. The worker also settles payments: it receives the payments service's outcomes from the service's own queue, `bookings`, stores each as a job once per message id, as the inbox does (ADR-0015), and runs it under the booking's row lock, where an expiry or a cancellation may race it (ADR-0017).

Every change that another service must hear of writes a message to the `outbox` table in its own transaction, whether the API or one of the worker's jobs makes it, and the worker's relay publishes it to RabbitMQ, and deletes it once RabbitMQ confirms it has stored it (ADR-0015). A hold that runs out publishes nothing, since no service needs to know yet. Every event about a booking carries the booking's resource, location and times and the booker's email address: everything a service that sends emails needs, since no other service reads the booking service's database. A request that changes nothing, such as a retry or a second cancellation, publishes nothing, and a booker who has left the organisation is sent nothing. An event waits in the outbox until a service takes its type.

| Event | Published when | Received by |
| --- | --- | --- |
| `bookings.booking_confirmed` | A booking is confirmed: at once if it is free, or when its charge succeeds. It also carries the price and currency | Notifications, which emails the confirmation |
| `bookings.booking_cancelled` | Someone cancels a booking; a declined charge publishes `bookings.payment_failed` instead | Notifications, which emails the cancellation |
| `bookings.reminder_due` | A booking's reminder job runs, a day before it starts | Notifications, which emails the reminder unless the booking has started |
| `bookings.payment_failed` | A booking's charge is declined, unless the booking had been cancelled meanwhile. It also carries the price and currency | Notifications, which emails Payment failed |
| `bookings.refund_issued` | The payments service reports a booking's refund made. It also carries the amount and currency | Notifications, which emails Refund issued |
| `bookings.verification_requested` | An account registers, or its user asks for a new verification link. It carries the address, the link and when the link expires, instead of a booking | Notifications, which emails the link unless it has expired |

The booking service also sends the payments service commands, and gets each outcome back:

| Message | Sent when | Received by |
| --- | --- | --- |
| `bookings.charge_booking` | Someone pays for a held booking: once per booking | Payments, which charges the booking's price with the card named |
| `bookings.refund_booking` | A charge pays for nothing: it landed after the hold ran out or after a cancellation, or the paid booking was cancelled | Payments, which refunds the charge in full |
| `payments.charge_succeeded`, `payments.charge_declined`, `payments.charge_refunded` | The provider charged, declined or refunded | Bookings, which settles the booking's payment |

Each service's worker logs in to RabbitMQ as a user of its own, named after the service (`deploy/rabbitmq/definitions.json`). The broker declares the exchange, each service's queue and the bindings that route the service's message types to it, all from that file, every time it starts. A service's user may only read from its own queue and, for the booking and payments services, publish the types its name begins, such as `payments.*` for `payments`. It may declare, bind, unbind or delete no exchange or queue, and hold no more than 16 connections and 16 channels: eight workers' worth for the booking and payments services, whose workers hold two of each, and sixteen for the notifications service, whose workers hold one. RabbitMQ also takes no message over 8 KiB and no second consumer on a channel from anyone, and gives an AMQP 1.0 client one session on a connection and one link on a session (`deploy/rabbitmq/rabbitmq.conf`). So no stolen credential can divert or read what is sent to another service, send anything to a service its own never sends to, or make the broker hold more than tens of MB without publishing; what it can still do is under Security, A08. The relay names its user as each message's sender, which RabbitMQ checks against the login, and sends only the types its user's name begins, leaving any other in the outbox and logging an error. A service stores a message only if the user that sent it is the service its type begins with: a `payments.*` outcome only from `payments`. Any other delivery, such as a payment's outcome published with the booking service's credentials, is kept as an unreadable dead job before its id is recorded, so that a forgery reusing a real message's id cannot get the real one dropped as a copy. It keeps its sender, so requeuing it fails it again. A delivery RabbitMQ dead-lettered is kept the same way, but without a sender: RabbitMQ re-publishes such a message under the user that first sent it, along whatever route its queue was given, and Holdfast dead-letters nothing (ADR-0015).

The notifications service's worker, `python -m holdfast.notifications.worker`, receives the events from its own queue, `notifications`, which keeps them while the service is down. It stores each one as a job in its own database, once per event id, before acknowledging it, and the job sends the email. Each email's `Message-ID` is made from its kind and the booking's id, such as `<reminder.{booking id}@holdfast>`, or, for a verification link, the id of the event that carried it, so every attempt to send it carries the same one. The service keeps no booking data: only its jobs and the ids of the events it received in the last seven days.

The payments service's worker, `python -m holdfast.payments.worker`, takes two commands from its own queue, `payments`: `bookings.charge_booking`, to charge a booking its price with the card named, and `bookings.refund_booking`, to refund that charge in full. Each command runs as a job that asks the simulated provider, records the answer in the `charges` ledger and publishes the outcome, `payments.charge_succeeded`, `payments.charge_declined` or `payments.charge_refunded`, all in one transaction. The provider is called with the booking's id as its idempotency key, and answers a key it has seen as it did the first time, so a retry after a timeout, a lost answer or a crash finds the charge instead of making a second one (ADR-0012). It keeps its own books, in `provider_charges`, in transactions of its own, as an outside provider would. The card decides the outcome:

| Card | Outcome |
| --- | --- |
| `pm_card_ok` | Charged |
| `pm_card_slow` | Charged, but the first answer comes too late: the attempt times out after 10 seconds, and its retry, due 30 seconds after the attempt began, finds the charge |
| `pm_card_declined`, or any card the provider does not know | Declined |

`PROVIDER_DELAY_SECONDS` and `PROVIDER_FAILURE_RATE` add slow answers and outages on top, for trying failures out by hand, as with `PROVIDER_FAILURE_RATE=0.5 make up` (see Configuration).

| Service | Job | Queued when | Runs | Does |
| --- | --- | --- | --- | --- |
| Bookings | `expire_hold` | A booking that costs something is made | When its hold runs out | Expires the booking if it is still held, freeing its slot |
| Bookings | `send_reminder` | A booking is confirmed more than a day before it starts | 24 hours before it starts | Publishes `bookings.reminder_due`, unless the booking was cancelled or the booker has left the organisation |
| Bookings | The outcome's type, such as `payments.charge_succeeded` | An outcome arrives | At once | Settles the booking's payment: confirms the booking, releases it, asks for a refund or records one, and tells the booker. A copy changes nothing, and an outcome only a bug could send fails, as an alarm |
| Notifications | The event's type | An event arrives | At once | Sends the email the event calls for |
| Payments | `bookings.charge_booking` | The command arrives | At once | Charges the booking through the provider, records the outcome and reports it |
| Payments | `bookings.refund_booking` | The command arrives | At once | Refunds the booking's charge in full, records it and reports it. A refund of a charge that did not succeed fails, as an alarm, and moves no money |

A worker claims the most overdue job with `SELECT … FOR UPDATE SKIP LOCKED` and runs it inside that transaction (ADR-0012). A job that succeeds is deleted in the same transaction. A job that raises rolls back its own writes and is due again 30 seconds after the attempt began, then after 1, 2, 4 minutes and so on; after ten failures, about four hours, it is marked `dead` and kept with its last error for 30 days. An email whose send takes longer than a minute is cut off and fails in the same way. If the worker dies, Postgres rolls back its transaction and the job is due again at once. Jobs run in the order they fall due, so an expiry due just after a batch of reminders waits until they have run. Any number of workers can run side by side, since `SKIP LOCKED` hands each job to one of them, though only as many send and receive messages as the broker lets the service's user connect; the others log an error each time they try, and run jobs all the same. `docker compose stop` gives the notifications service's worker two minutes to finish the email in hand, the payments service's 30 seconds to finish its call to the provider, and the booking service's 30 seconds to finish its job or the page of the outbox it is publishing, before they exit.

Bookings confirmed before Phase 5 had no job table to queue their reminders in; migration 0008 queues them for the bookings that still start more than a day after it runs. Bookings that start sooner get no reminder.

To look at a service's dead jobs and run one again, in its database (a dead job's `run_at` is when its last attempt began):

```sql
SELECT id, kind, payload, attempts, run_at, last_error FROM jobs WHERE status = 'dead';
UPDATE jobs SET status = 'queued', attempts = 0, run_at = now() WHERE id = '<job id>';
```

A job still dead after 30 days is deleted, since its payload and its last error can hold personal data. Every worker does this when it starts and then once a day, and logs how many jobs of each kind it deleted. It leaves a job that an open transaction holds, such as one running it again, for the next day. Once a charge, a refund or a payment's outcome is gone, its booking can only be settled by hand; once an `expire_hold` job is gone, its booking keeps its slot until someone cancels it.

A buried delivery, of kind `unreadable`, is read again as sent by the user its payload keeps as `sender`. Deliveries buried before each service had a user of its own keep none, and nor do messages queued before then, which are buried as they arrive: each is refused again when requeued. To let one in, check its body first, then name the service that sent it, as in `UPDATE jobs SET payload = payload || '{"sender": "payments"}' WHERE id = '<job id>';`. Before upgrading a running stack from before then, let its queues empty. Its broker also keeps the direct exchange the older code declared, which the definitions cannot turn into the topic exchange that RabbitMQ checks each user's types against, so once the new stack is up, delete the exchange as the administrator and restart the broker, which declares it again with its bindings: `curl -u holdfast:holdfast -X DELETE http://localhost:15672/api/exchanges/%2F/holdfast`, then `docker compose restart rabbitmq`.

## Tracing and logs

`make up` also starts Jaeger, which collects the traces of the API and the workers. Paying for a booking makes one trace, from the request to the email: the request, the command to charge the booking, the charge, its outcome, the confirmation and the email are each a span of the process that did the work, the child of the span that caused it. Work that runs later still joins the trace that set it off, such as a hold's expiry ten minutes on, or a reminder a day before the booking starts.

To follow a booking, open Jaeger at <http://localhost:16686>, choose `bookings-api` as the service, enter `holdfast.booking.id=<booking id>` under Attributes and find the traces. The requests that made, paid for and cancelled the booking come up, each with everything it set off, in every service.

| Span | Made by | Stands for |
| --- | --- | --- |
| `POST /organisations/{organisation_id}/bookings/{booking_id}/pay`, and so on for every route | The bookings API | A request, unless it is a health check. One that made, paid for or cancelled a booking carries its id in `holdfast.booking.id` |
| `publish {type}`, such as `publish bookings.charge_booking` | The sender's relay | A message leaving the outbox, with its id, and its type as the routing key. A publish that fails is an error, and the relay's next pass tries again in a span of its own |
| `receive {type}` | The receiver's consumer | One attempt to store a delivery as a job, or to drop it as a copy, until its transaction ends. An attempt that fails is an error, and so is a delivery buried as unreadable |
| `run {kind}`, such as `run expire_hold` | Any worker | One attempt at a job, numbered in `holdfast.job.attempt`, until its transaction ends. An attempt that fails is an error, with its exception, as is one cancelled midway, such as when its worker's task is cancelled, as Ctrl+C does on Windows, and its retry is another span of the same trace |

Each request starts a trace of its own: the API continues no trace that its client names in a `traceparent` header, so no client can switch tracing off for what its request sets off, or send state of its own, in a `tracestate` header, along with it into the other services. Each message in an outbox and each job keeps the trace context of the transaction that wrote it, a W3C `traceparent` and never baggage, and a message carries it to its receiver in an AMQP header, so a trace outlasts the queues, the delays and a worker's crash (ADR-0018). A message or job written before migration 0013 of the booking service, or 0002 of the others, has none, so its work starts a trace of its own. Spans stop at each process's own steps: queries, emails and calls to the provider happen inside the span of their request or job, without spans of their own. Jaeger keeps traces in memory, until it restarts.

### Logs

The API and every worker write each log record as one line of JSON to standard output, which `docker compose logs` shows:

```json
{"time": "2026-12-08T09:30:00.123456+00:00", "level": "INFO", "logger": "holdfast.messaging.jobs", "message": "Job 01a2... (bookings.charge_booking) succeeded", "service": "payments-worker", "trace_id": "0af7651916cd43dd8448eb211c80319c", "span_id": "b7ad6b7169203331"}
```

A line written in a span names its trace and span, so the trace id is the correlation id: the lines of a request's work carry it in every service, and Jaeger shows the same trace. A record with an exception carries the traceback in `exception`, on the same line, and the API logs an unexpected error's traceback in the request's span. Lines written outside any span name none: a worker starting or stopping, its job loop or a daily chore failing and trying again, its relay or its consumer connecting to RabbitMQ again, the dead jobs it deleted, the messages its relay left in the outbox, and uvicorn's own report of an unexpected error, which follows the API's. The access lines come from uvicorn through the same handler, and name the path the API read, however the client encoded it, so that `/%61uth/login` counts as a login. A line the API writes while serving a request also names the request's client in `client`, the address uvicorn reports, behind trusted proxies too, so it says where the request came from even when uvicorn writes no access line, as for a client that hangs up before its answer starts. Each request that makes, pays for or cancels a booking writes `Booking <id> is <status>`, which ties the booking's id to the request's trace id (ADR-0019). Without `OTEL_EXPORTER_OTLP_ENDPOINT` a process traces nothing, so its lines name only a trace that arrived with their work. With it, a booking can be followed through the logs alone:

```bash
docker compose logs --no-log-prefix bookings-api | grep <booking id>   # its requests, each naming its trace_id
docker compose logs --no-log-prefix | grep <trace id>                  # everything one of them set off
```

On staging, the lines also leave the server, without what could quote a secret, for Grafana Cloud, whose alerts watch them (A09, under Security).

Security events have lines of their own, for those alerts and for whoever looks into one. They name users and sign-ins by id, never an email address, a password or a message's body, and those the API writes name the request's client in `client`:

| Level | Line | Written when |
| --- | --- | --- |
| `WARNING` | `Login failed for user <id>: wrong password` | A login gives an account's email with the wrong password. The reason is `the password hash changed as it was checked` if a password change committed meanwhile, or another login upgraded the hash to new Argon2 settings, which fails a correct password once |
| `WARNING` | `Login failed: no account has the email given` | A login gives an email that no account has |
| `WARNING` | `A used refresh token was sent again: sign-in <id> of user <id> is ended` | A refresh token that was already exchanged comes back, to be refreshed or to log out, until the daily purge deletes its ended sign-in: someone copied it, or a client sent it twice at once, or retried a refresh whose answer it lost. The token a client holds when its sign-in expires or is ended was never exchanged, and is refused without a line |
| `WARNING` | `Password change refused for user <id>: wrong current password` | A password change gives the wrong current password. The reason is `the password hash changed as it was checked` if another change, or a login upgrading the hash, committed meanwhile |
| `WARNING` | `A request over the <limit> limit was refused` | A request is answered `429`. The line names the limit, not the key it counts, which may be an email address. A `503` has a line of its own, `Redis could not count a hit on the <limit> limit; refusing it` |
| `ERROR` | `An unreadable delivery (routing key <type>, message id <id>, from <user>) was kept as dead job <id>` | A delivery that is not an envelope the service can store, or that the service its type names did not send, has been kept as a dead job. The user is the one RabbitMQ checked, or `no named user`, as for a delivery RabbitMQ dead-lettered |
| `ERROR` | `Only <service> may send messages of type <type>, and the relay logs in as <user>; <n> of them wait in the outbox` | A worker logs in to RabbitMQ as a user other than its service's own, so its relay leaves every message in the outbox, since each receiver would refuse it |
| `WARNING` | `Deleted <kind> jobs that had been dead for 30 days: <n>` | A worker, when it starts or once a day, deletes jobs that nobody has run again since they died. What they were to do, such as a refund, will not happen now |
| `INFO` | `User <id> registered`, `User <id> verified their email address`, `User <id> logged in, starting sign-in <id>`, `User <id> logged out of sign-in <id>`, `User <id> changed their password, ending every sign-in of theirs`, `User <id> logged out everywhere` | Each has happened |

## Security

Phase 7 walked Holdfast through the OWASP Top 10:2025, category by category: its code, its configuration and the libraries it relies on. Each finding was confirmed before it was fixed or accepted. For each category, this section says what protects Holdfast, what the walk fixed, which risks are accepted and why, and what staging adds (Staging, under Delivery).

### A01:2025 Broken Access Control

- **Controls.** Every endpoint except `/health`, the documentation, registering, opening a verification link, logging in, refreshing and logging out needs an access token, which names only the user: roles are read from the database on every request, so removing a member or changing a role takes effect at once. Every organisation-scoped use case checks the caller's membership, at the role the Roles table gives; changing or removing a member locks the organisation's row first (see Accepted). Every query on tenant data is scoped to the caller's organisation, to a resource found in it, or to the caller, and composite foreign keys keep every resource and booking inside its tenant. Outsiders get the same `404` as for an organisation that does not exist, and a permission matrix calls every organisation endpoint as five kinds of caller. Request bodies refuse unknown fields, cursors and idempotency keys can only narrow a query that is already scoped, and the API sends no CORS headers. Nothing fetches a URL that a user can influence, so there is no server-side request to forge.
- **Fixed.** A member can leave an organisation, with `DELETE …/members/me`; before, only its owners and admins could remove anyone.
- **Accepted.**
  - Organisation slugs are unique across Holdfast, so trying to create one tells a signed-in user whether a slug is taken: slugs are public handles, as a name in a URL is.
  - Owners and admins add an existing account by its email address without asking it: they manage their own organisations' members. Adding is rate-limited, and the member can leave.
  - Changing or removing a member locks the organisation's row before checking the caller's membership, and paying for or cancelling a booking locks its row before checking that the caller may see it. Each lock lasts one short transaction ending in a `404`. So an outsider who knows an organisation's id can make its membership changes, its new locations and changes to the organisation itself wait a moment, and can tell from the timing that the organisation exists.
  - `Location` headers are absolute URLs built from the request's own host and scheme. They go back only to the client that sent the request, and no response is ever cached.
- **On staging.** No process connects to a database as its superuser: each service's migrations connect as the role that owns its database, and its API and workers as one that can only read and write rows. `deploy/postgres/roles.sql` makes the two, and every service's tests run as them too (ADR-0022). Redis asks for a password, and no service can reach another's database (A02).

### A02:2025 Security Misconfiguration

- **Controls.** Locally, every published port listens on `127.0.0.1` only, and nothing publishes the notifications and payments databases, Redis or RabbitMQ's AMQP port. Each process gets only the settings it uses, no secret has a default, and a refused setting is never printed. The image is built in stages, holds one service without development tools, and runs as an unprivileged user. Debug is off: an unexpected error answers a generic `500`, and its traceback goes only to the log. Every response of the API carries the security headers, and no `Server` header; `X-Forwarded-For` is trusted only from the proxies `FORWARDED_ALLOW_IPS` names; and Ruff's security rules run on every build.
- **Fixed.** A request body may be at most 16 KiB. A larger one is refused with `413` before anything reads it if its length is announced, and as soon as it passes the limit if it is streamed; before, one request could make the API buffer gigabytes.
- **Accepted.**
  - `/docs` and the OpenAPI schema are public in every environment, as a demonstration. The repository is public, so the schema reveals nothing new; for the page's script, see A08.
  - A body of up to 16 KiB is read and parsed before a rate limit can refuse its request. The API never reads a streamed body sent to a route that takes none, and so neither limits nor buffers it.
  - The API sets no limit of its own on concurrent connections: on staging, the firewall and the proxy do. Nothing there limits the connections of all clients together, since whoever used such a limit up would shut everyone else out, and opening packets from made-up addresses would be enough. So several addresses together can still keep staging busy: four can hold all the places the proxy has at the API, by sending and reading as slowly as it allows. The firewall counts the connections it believes open, so a client that forges resets of its own can hold more than 32.
  - On staging, every service can reach the web interfaces of RabbitMQ, where its own user may not log in, and of Jaeger, which asks for no login and shows the traces of every service. The notifications service can reach Mailpit's, which holds the emails it sent.
  - What staging's proxy answers itself, such as a redirect to HTTPS, a `413` for a body over 32 KiB, a `414` for an address over 4,000 characters, or a `502`, `503` or `504` while the API is away or busy, has at most a line of text for a body, none of the API's headers and no access line.
- **On staging.**
  - The firewall lets the internet open connections only to SSH and to the TLS proxy, and to the proxy at most 32 at a time from one address. Each connection carries one request at a time, so the cap holds for requests too. The proxy gives the API at most 100 requests at once, while the others wait, for up to 30 seconds; refuses a body over 32 KiB or an address over 4,000 characters; and drops a client that sends or reads too slowly.
  - The proxy is the only container that publishes a port. Only it and Alloy, which sends the logs away, can reach the internet or look up a name there. Alloy reads the logs from the server's journal, which it cannot write, and not from Docker's socket, which would give it the whole server (ADR-0025). Each service has a Compose network of its own, with its database and whatever else it uses, so none reaches another's database. RabbitMQ's, Mailpit's and Jaeger's interfaces are published nowhere, and reached through SSH tunnels.
  - Every secret is random. The first deploy makes all but Grafana Cloud's token (Staging, step 6) on the server, where they stay, in an env file that only the deploy user and root can read. RabbitMQ's users get theirs from a definitions file written there from the committed one, with only the local passwords replaced, so that staging loads the very topology, rights and limits the tests check: a user missing its topic permission may publish every type.
  - `compose.staging.yaml` replaces the environment of every database and every Holdfast process whole. A secret forgotten there is missing, so whatever needs it does not start, in CI's rehearsal of the deploy first (Delivery), rather than running with the value anyone can read in `compose.yaml`.
  - Every container runs as an unprivileged user, read-only and without Linux capabilities, with limits on its memory, CPU and processes, and with logs that cannot fill the disk. All but the migrations start again by themselves when they die.

### A03:2025 Software Supply Chain Failures

- **Controls.** `uv.lock` pins every third-party package to an exact version, with the sha256 of every file, and the workspace's own packages never come from an index. Any uv from 0.13.6 to before 0.14, as CI and the image run, builds them with the backend it bundles; another uv would fetch that backend from PyPI, outside the lock. CI installs with `--locked`, the image with `--frozen` and then `--locked`, and a pre-commit hook refuses a stale lock. Images hold no development dependencies, and take Python only from the base image. CI runs on GitHub-hosted runners, and the local hooks run the same locked tools as CI, apart from the lock check, which runs the developer's own uv; the generic ones, such as the whitespace checks, come from the pre-commit-hooks repository, and CI does not run them.
- **Fixed.**
  - `pip-audit` checks every third-party package in the lock, for every platform and development tools included, against the vulnerabilities PyPI lists, on every build, and every Monday in a workflow of its own (`make audit`). GitHub disables that weekly workflow once a public repository has gone 60 days without activity, until someone enables it again; CI itself has no schedule, so that it stays on. Its first run found known vulnerabilities in two packages, both now upgraded: dnspython, which email-validator brings into the booking and notifications services, though its flaw needed a DNS zone file, which Holdfast never parses; and filelock, which only development tools use.
  - CI builds each image once for a commit on `main` that passed, and publishes it with its SBOM, its provenance and a signed statement of the workflow and commit that built it. Grype scans every image, on pull requests too, and the ones published last again every Monday, and fails on any vulnerability of high or critical severity that has a fix (Delivery).
  - The images Compose runs beside Holdfast's own, such as Postgres and RabbitMQ, are pinned by digest, and CI starts the same ones before an update to them is merged: the test suites all but Jaeger, Caddy, Alloy and Loki, and the rehearsal of the staging deploy all of them (Delivery).
  - Dependabot proposes updates every week to the locked packages, the images the Dockerfile starts from and Compose runs, the actions and the hook repository, once a release is three days old, but for uv's image, whose registry gives no release date. It leaves Postgres on its major version, since a new one cannot read the old one's data. It keeps the image on Python 3.14, the version CI tests: moving to a newer Python is a change of its own.
  - The actions and the hook repository are pinned by commit, and the base image and uv's image by digest, rather than by tags that can move; and builds no longer fetch the Dockerfile frontend, `docker/dockerfile:1`, from a tag.
  - CI installs uv 0.13.12, which setup-uv checks against the checksum it carries, and Python 3.14.10, and its checkout leaves no token behind for the steps after it.
- **Accepted.**
  - The Python base image holds Debian packages with known vulnerabilities that Debian has not fixed. When Grype first scanned the images, on 2026-12-23, 22 were of high or critical severity, in perl, util-linux, SQLite, ncurses, acl, the C library and GCC's libraries, and none in a package Holdfast installs. By their descriptions, each needs something Holdfast does not do, such as running perl, mounting a filesystem, opening a SQLite database or using the CP1255 character set. The scan passes over findings without a fix, so it does not announce new ones.
  - The images Compose runs beside Holdfast's own are not scanned. Testcontainers starts one more image for the test suites, Ryuk, which removes their containers, by its version's tag.
  - A scan needs Grype's database of vulnerabilities as it is that day, and the scan's action fetches Grype itself, whose checksum it checks but not its signature.
  - Dependabot moves neither CI's uv and Python, nor the images that build the published ones and list their packages, nor the members' `uv_build` bounds, nor the image's uv past its patch releases. uv builds the members with the backend it bundles only while those bounds admit it, so a new minor uv moves them all by hand, together.
  - Staging's Docker Engine and Compose come from the part of Ubuntu's archive that its community maintains, so a security fix can come late. containerd and runc, which confine the containers, come from the part Ubuntu maintains itself.
- **On staging.** Staging runs the published images, by digest, once their scan has passed. Its server's setup installs packages from Ubuntu's own archive only; the server then installs their security updates by itself every day, and restarts when one needs it.

### A04:2025 Cryptographic Failures

- **Controls.** Passwords are hashed with Argon2id at RFC 9106's low-memory parameters, off the event loop, and rehashed at login when the parameters change. Access tokens are HS256 only, with `sub`, `iat` and `exp` required and no leeway, and last 15 minutes. Refresh tokens and the tokens in verification links carry 256 random bits; the tables that check them keep only their SHA-256 hashes, matched in SQL. `JWT_SECRET` must be at least 32 characters, never prints, and only the API holds it; rate-limit keys reach Redis only as HMACs. Every response of the API carries HSTS and `Cache-Control: no-store`, and card data never reaches Holdfast. Dead jobs, whose payloads and errors can hold personal data, are deleted after 30 days. pip-audit checks argon2-cffi and PyJWT, like every third-party package in the lock, on every build, and Grype the base image's OpenSSL (A03).
- **Accepted.**
  - Access tokens carry no audience, issuer or type. One service issues and checks them with one key, and every other token Holdfast makes is a random string rather than a JWT, so nothing else can pass for one.
  - Email and the connections between the containers are unencrypted: locally and on staging, they never leave one host's Docker networks.
  - Nothing here encrypts the staging server's disk, which some providers do and others do not. Staging holds test data only.
  - A verification link's token travels in clear in the message that carries the email, through the outbox, RabbitMQ and the notifications service's job table, where a dead job keeps it for 30 days; and the access line and the trace of the request that opens the link record it, as does staging's proxy if the API leaves that request unanswered (ADR-0021). No line leaves staging with it: Alloy blanks every query string, even behind a question mark that a client encoded.
- **On staging.** The proxy serves TLS 1.2 or later, with a certificate from Let's Encrypt that it renews by itself, redirects HTTP to HTTPS, and sets `X-Forwarded-For` and `X-Forwarded-Proto`, which `FORWARDED_ALLOW_IPS` trusts from it alone.

### A05:2025 Injection

- **Controls.** Every query is built with SQLAlchemy and takes user input only as bound parameters; the only raw SQL is constants. Ruff's security rules flag SQL built from strings, shells and the like on every build. Emails are plain text, and none of their headers can carry a line break. Every line the API and the workers log is a JSON object, so no input can forge one; the migrations' few warnings are plain text, with no request input in them. No user input chooses a message type, a routing key or a job kind, messages are parsed only by pydantic with bounded nesting, and every string in a request has a bound.
- **Fixed.** Names and addresses are one line of text, without control characters, so that none can pass for a line of Holdfast's own in an email or a log. NUL characters and lone surrogates, which ended in a `500`, are refused with `422`.
- **Accepted.** A name or an address can still hold a web address, which a mail client may show as a link: it comes from the organisation's own owners and admins.
- **On staging.** The API and the workers connect as a role that can only read and write rows (ADR-0022), so that an injection, were one ever introduced, could neither change the schema, nor lift a constraint, nor reach the server's files or programs. It could still read, change and delete every row, and lock the service out, since Postgres lets every role change its own password and settings.

### A06:2025 Insecure Design

- **Controls.** The server enforces every booking rule in the location's local time, an exclusion constraint makes double-booking impossible, and the server computes every price. Paying is idempotent and only for a live hold, a late charge is refunded, refunds are whole, and holds expire on their own. Every list pages by keyset, at most 100 items at a time, and logging in, registering and booking are rate-limited before the database is touched.
- **Fixed.**
  - Creating organisations, locations and resources, adding members and refreshing tokens are rate-limited, per client and per user or per sign-in.
  - A member may hold at most 30 upcoming bookings in an organisation.
  - A member may book only once their email address is verified, so that Holdfast no longer sends booking emails to an address that someone else registered: such an address gets only the verification link, and at most 5 more a day if the account asks (ADR-0021).
  - A request body may be at most 16 KiB (A02).
- **Accepted.**
  - Adding a member needs no consent from the account, and its answer shows whether an address has an account; adding is rate-limited, and the member can leave.
  - An account registered with someone else's address keeps it, since an unverified account never lapses.
  - A currency code is checked for its shape, not against ISO 4217, and cannot change: a typo is the owner's own, and costs no one else.
  - A booking may fill a whole day's opening hours, so the cap of 30 still lets one member hold most of the horizon's days in an organisation with a single resource.
  - The refresh limit counts per sign-in, every login starts a new sign-in, and each keeps its used tokens until it ends, 30 days after logging in. The limits that guard the database let requests through unlimited while Redis cannot count (ADR-0020).
  - Bookings made before verification existed keep sending their emails, whoever made them (ADR-0021).

### A07:2025 Authentication Failures

- **Controls.** A login with an unknown address gets the same answer as a wrong password, after the same work. Logging in is limited per address and per client, registering per client, and both are refused while Redis cannot count. Passwords are 12 to 128 characters and hashed whole. Refresh tokens rotate on every use, and sending a used one ends its sign-in. Roles live in the database, not in the token.
- **Fixed.**
  - Registering emails a link that verifies the address, and an account may book only once it is verified (ADR-0021).
  - A user can change their password, given the current one, which ends every sign-in of theirs, or end them all with `POST /auth/logout-all`, and a sign-in lasts at most 30 days from logging in, however often it is refreshed.
  - Adding members, the one way a signed-in user could check, without limit, whether an address has an account, is rate-limited.
  - The hash that unknown addresses are checked against is made off the event loop.
- **Accepted.**
  - No multi-factor authentication, even for owners and admins.
  - Registering an address that already has an account answers `409`, so anyone can check whether an address has one, 20 times an hour from one client.
  - Anyone who knows an address can keep its account from logging in for up to 15 minutes at a time, as often as they like, by spending its 10 attempts (ADR-0020).
  - New passwords are not checked against lists of common or breached ones; the 12-character minimum, Argon2id and the login limits slow guessing instead.
  - An access token already issued lasts out its 15 minutes after a password change or a logout (ADR-0008).
  - Opening a verification link verifies the address, so a mail scanner that opens every link verifies it without its owner (ADR-0021).
  - A login that races another login of the same account, while the account's hash is upgraded to new Argon2 settings, fails once with the right password.

### A08:2025 Software or Data Integrity Failures

- **Controls.** A message exists exactly when its change commits, is published with confirms and persistent delivery, and is acted on once. Every delivery is checked before it is stored, and one that is not accepted is kept as a dead job. Each handler validates what it reads, and the saga refuses outcomes it did not ask for. Pact checks every contract between the services on every build, nothing is deserialised but JSON, and CI's token is read-only, except in the job that publishes the images, which runs only on `main` and never beside the scanner. Each published image carries a signed statement of the commit and the workflow that built it (Delivery).
- **Fixed.** Each service connects to RabbitMQ as a user of its own, the relay names that user as each message's sender, which RabbitMQ checks against its login, and a service accepts each type of message only from the service it names (Background work). A stolen worker credential can no longer forge another service's messages, such as a payment's outcome, and requeuing every dead job lets no forgery in. Nor can it divert, re-send or read what is sent to another service: the broker declares the exchange, the queues and their bindings, a service's user may only read from its own queue and, if the service sends messages, publish its own types, and a delivery RabbitMQ dead-lettered is refused. What it publishes reaches only the services its own sends to, and the caps on its connections, channels, consumers, AMQP 1.0 sessions and links, and on the size of a message, finished or not, keep what it can make the broker hold without publishing to tens of MB.
- **Accepted.**
  - `/docs` loads Swagger UI from jsdelivr at its latest 5.x release, without subresource integrity. Its content security policy admits nothing else, but a release or a CDN gone bad would run on the API's origin and could read a token pasted into the page.
  - A stolen worker credential can still do all its own service may with RabbitMQ. It can send any message its service sends, such as a refund of any paid booking with the booking service's. It can read, hold or drop all that is sent to its service, such as every verification link to the notifications service, which stalls that service. And it can flood the services its own sends to, which keep each message they refuse as a dead job, until RabbitMQ's disk or memory alarm holds up every relay. Without publishing, it can still make the broker hold tens of MB, by sending a message of up to 8 KiB a byte at a time and never finishing it on each of its channels and AMQP 1.0 sessions: RabbitMQ keeps every frame until the message is whole, at around 80 bytes a frame. Only a process on Compose's networks, or on the machine that runs them, reaches RabbitMQ's AMQP port.
  - The staging server does not check the images' signed statements itself: the deploy names the digests that its own run of CI just published.
  - Whoever stole the deploy key could move staging to any commit of `main`, with any image ever published for Holdfast, an old one with a known flaw included. Whoever could merge to `main` could do anything on the server.
- **On staging.** The deploy names the images by the digests CI published. Only the deploy job, on `main`, gets the key that reaches the server, and all the key can do there is deploy a commit of `main` with images of Holdfast's three packages (ADR-0024). The cookie that would let a service control RabbitMQ through its Erlang port is random too, where RabbitMQ would have made one up from the clock.

### A09:2025 Security Logging and Alerting Failures

- **Controls.** The API and every worker write each record as one line of JSON that names its trace (Logs), uvicorn's access line records every request the API answers, and a booking's requests lead to every line they set off. Durable records outlive the logs: the payments ledger, the provider's books, and dead jobs, for 30 days, with their last error.
- **Fixed.**
  - Failed logins, used refresh tokens sent again, refusals over a rate limit and unreadable messages have lines of their own, and so do registrations, verifications, logins, logouts and password changes (Security events, under Logs).
  - Every line the API writes names the request's client, even when uvicorn writes no access line.
  - A database error no longer carries the values bound to it, such as password hashes, into logs, spans and job errors, and a refused setting is never printed.
- **Accepted.**
  - Apart from the security events, no line or span names the user behind a request. A privileged change, such as a role change, leaves no line of its own, and a `403` leaves only its access line, which names no user, unless it refused a password change; the database shows what is, not who changed it.
  - A payment's outcome has no line of its own, and the ledger keeps no time of a refund; the provider's books do.
  - The traceback of an unexpected database error can quote Postgres's DETAIL line, which may hold a whole row, such as a user's, with their email address and their password's hash. An email the mail server refuses keeps its recipient's address in its job's last error, its log line and the trace of its attempt. On staging, neither leaves the server.
  - Staging's alerts see only the lines that leave it. If a database, RabbitMQ or Redis stops, they notice by what the API and the workers then log. But no alert tells of a worker that hangs, that someone stopped, or that is killed without a word, unless it then says more than 3 times in an hour that it is running. If Alloy restarts while Grafana Cloud is away, the lines it was holding never get there, though the server keeps them.
  - One client can flood staging's logs, by asking for long paths as fast as it can. Within a day, it uses up the 50 GB that Grafana Cloud takes in a month for free, and until the next month only the alert on a silent `/health` still fires. Within an hour, it pushes all older lines out of the server's journal, which keeps at most 4 GB, and with them the exceptions that are nowhere else.
  - Grafana Cloud pauses a free Grafana that nobody opens for a while, until somebody does or a deploy wakes it, and does not say whether its alerts go on meanwhile. Staging, under Delivery, says how to find out.
- **On staging.**
  - The lines of the API, the workers, the migrations and the proxy leave the server within seconds, for Grafana Cloud, which keeps them for 14 days. The server's token can only add lines there, so whoever breaks into the server cannot read or delete what has already left.
  - What could quote a secret or an email address stays in the server's journal: exceptions, the messages of libraries, lines in plain text, the proxy's errors about a single request or handshake, and, of a request's address, its query string and everything from the first encoded character on. Of a request's headers, the proxy's other lines hold only the host and the transfer encoding. What leaves names users by id and clients by address, and shows the rest of each path, whatever its client put there.
  - Grafana Cloud emails when a process crashes or logs an error, a dead job and an unreadable message included, but not for the proxy's errors about a single request or handshake, nor for a lost trace; when a worker has been without RabbitMQ or its database for 5 minutes; at the first failure of a job that moves money or settles a payment; when Redis cannot count; when `/auth` answers more than 20 requests with `401`, `429` or `503` in 5 minutes; when a used refresh token comes back; when `/health` has had no good answer for 5 minutes, which is also how a server that is down, or whose lines no longer arrive, shows; and when the API, a worker or the proxy starts more than 3 times in an hour. Each deploy hands it these alerts, from `deploy/grafana/alerts.yaml`, and CI tries each of them (Delivery).

### A10:2025 Mishandling of Exceptional Conditions

- **Controls.** An unexpected error answers a generic `500` while its traceback goes to the log, and a validation problem points at its input without repeating a value from the body. Every outside dependency is bounded: Redis by half a second, RabbitMQ by connection and confirm timeouts, mail and the payment provider by deadlines of their own. Failing work is retried and then kept as a dead job, every use case writes its changes, jobs and messages in one transaction, and a malformed or forged token is refused rather than raising.
- **Fixed.**
  - The API waits at most 5 seconds for a database connection and 10 for a statement, and answers while the database is away with `503` and `Retry-After` instead of a `500`.
  - Booking times on the first day of the year 1 or the last day of the year 9999 are refused, and an availability date there, or a day whose opening hours the UTC calendar or daylight saving move off it, shows the location closed, instead of raising.
  - An invalid time zone is refused without repeating what was sent.
- **Accepted.**
  - A money job still dies after about four hours of failing, leaving its booking charging or refunding until someone replays it, as Background work describes. After 30 days the job is deleted, with a warning, and the booking can only be settled by hand.
  - A job that crashes its worker's process, rather than raising, rolls back its own failure count with everything else, so it never becomes dead, and runs again each time a worker takes it (ADR-0012).
- **On staging.** An alert fires on a dead job, on the first failure of a job that moves money, and on a worker that a job crashes over and over (A09).

## Testing

`make test` runs the suites of every workspace member: the libraries', in `libs/messaging/tests` and `libs/observability/tests`, each service's, in `services/bookings/tests`, `services/notifications/tests` and `services/payments/tests`, and the failure-injection suite, in `tests/saga`, which runs the three services together. `uv run --all-packages --directory <member folder> pytest tests/<suite>` runs one of a member's suites, and `uv run --all-packages --directory tests/saga pytest` the failure-injection suite.

The contract suites check with Pact that the services agree on the messages between them (ADR-0015). Each receiving service's suite writes its contract with a sender to `pacts/`: an example of every message it takes, with only the fields it reads, which its own handlers must accept; a message it takes without an example fails the suite. The sender's suite produces those messages with its real code, in the envelope the relay sends, and verifies them against every contract in `pacts/` that names it, so an example it has no message for fails it too. `make test` runs `make contracts` first, so every sender verifies the contracts as the receivers' tests now write them. A test that changes a contract rewrites its file, so commit the file with the change: CI fails if the tests leave `pacts/` different from the commit, except in the versions of Pact that each file names, which an update of Pact changes.

The failure-injection suite runs the booking service's API and a worker of each service in one process, against one Postgres holding each service's database, with its roles, a real RabbitMQ, with Compose's users, Redis and Mailpit, and breaks them while bookings are paid for, declined and cancelled. The provider loses an answer, answers too slowly, refuses calls, or holds a charge until the hold runs out or the booker cancels. A worker is killed at the moment that hurts most, by cancelling its task, which rolls back what it held as a dying process would; real process kills are proven in the payments and notifications concurrency suites. The link to the broker is cut and restored, and messages arrive twice, or again under a new id long after. Each test then waits until the system has settled, with nothing waiting in an outbox or a queue and no job due soon, and checks that the three services agree on every booking: where it stands, what the payments ledger and the provider's own books hold, and which emails its booker got, with no job failing or dead. Each kind of email arrives once, unless the test killed the notifications worker, which may send one again under its Message-ID, the exception under Guarantees.

The suites start the images that `compose.yaml` names, digests included, so CI tests an update to one, such as a new Postgres, before it is merged. Jaeger is the exception: only the rehearsal of the staging deploy starts it (Delivery).

Every suite that uses a service's database gets one with the roles in `deploy/postgres`. The migrations run as its owner, and the API and the workers as the role that can only read and write rows, so a statement that needs more fails a test instead of staging (ADR-0022). Only a suite's own work on the database, such as rebuilding its schema, runs as the superuser. The messaging library's suites, which have no service, run as the superuser throughout.

| Suite | What it proves |
| --- | --- |
| `libs/messaging/tests/unit` | The envelope every message travels in: what survives a round trip, and the bodies and data it refuses, so that every envelope it accepts can be stored. The job queue's retry schedule. |
| `libs/messaging/tests/integration` | The library against a real Postgres and RabbitMQ. The job queue retries a failing job until it dies, undoes only a failing job's own writes, passes over a job another worker holds, fails a kind nobody handles like any other job, runs a dead job again after the replay statement under Background work, and deletes jobs dead for more than 30 days, logging how many of each kind and leaving one that someone holds. A message in the outbox exists only if its transaction commits and leaves in its envelope once RabbitMQ has it; a relay that loses its commit publishes it again and the receiver drops the copy; messages no queue takes wait without holding back the rest; a broker that stops answering cannot hold a page beyond its timeout; and a confirm that the client gave up on rolls the page back as a lost connection. A message becomes one job however many copies arrive; a delivery stored but never acknowledged comes back and still makes one job; a consumer without its database holds its delivery until it can store it, and hands it back if stopped meanwhile; a consumer whose queue is deleted subscribes again once the broker has it back, never declaring a queue; and a delivery that cannot be read, or nests too deeply to be stored, is kept as a dead job, which the worker reads again once requeued after a fix, and is logged at ERROR without its body. The relay names its own user as each message's sender, and leaves a message whose type names another service in the outbox, logging an error. A delivery RabbitMQ dead-lettered is kept as a dead job without a sender. A message is stored only if the service its type names sent it: one from another user, or from none, is kept as a dead job before its id is recorded, so that the real message whose id it took still gets through, is logged with the user RabbitMQ vouched for, and stays refused when requeued. The worker runs its jobs and daily chores without a broker, keeps running jobs while RabbitMQ is unreachable as its messages wait, connects again after a connection goes silent or an operation is given up on, gives up a connection attempt that hangs, still ends when its task is cancelled, forgets old message ids and deletes jobs long dead when it starts, finishes the job in hand when told to stop, carries on after an error, and sets its session limit, never below five publish timeouts. Publishing a message, receiving it from its queue and running its job each continue the trace of the work that wrote it, and only the trace travels, never baggage; a job written outside any trace starts one; a publish that fails, or an attempt that fails, even at its commit, or is cancelled, is an error in its trace, and its retry another span of it; an unreadable delivery is buried in the trace that sent it; and a delivery that fails to be stored is logged in the span of its attempt. A job whose statement fails keeps the statement in its last error, but not the values bound to it. |
| `libs/messaging/tests/concurrency` | Three workers side by side share an outbox, a queue and a job table: their relays publish each of 200 messages once, counted at the queue, and they handle 200 messages, each delivered twice, exactly once. |
| `libs/observability/tests/unit` | A process sets up tracing only when its environment names an endpoint, and then under the service name it gives. The propagator the API uses reads no trace and writes none, yet gives the spans after it a context they can use. A record is one line of JSON, naming the trace and span it was written in and the client whose request it was written for, and carrying its exception's traceback on the same line, and a process writes those lines to standard output. An access line names the path the API read, however the client encoded it. |
| `services/bookings/tests/unit` | Booking rules, holds, availability, pricing, roles, tokens and reminders, including daylight-saving changes; every transition of a booking's payment, copies and outcomes only a bug could send included; what the worker runs, how the API's process starts uvicorn, with the logs every service has and no Server header, the cap of 30 upcoming bookings, every rate limit, written out, what client a request counts as for them, and that a refusal rounds its wait up; that a location is closed on a day whose hours fall off the UTC calendar, or that daylight saving leaves no time, that the hash unknown emails are checked against is made off the event loop, and that settings never print a value they refuse. Runs in about two seconds without a database. |
| `services/bookings/tests/integration` | Every endpoint through HTTP against a real Postgres, both when the request succeeds and when it fails. A permission matrix calls every organisation endpoint as an anonymous caller, an outsider, a member, an admin and an owner, and fails if a new endpoint is missing from it. Changing a password needs the current one and ends every sign-in of its user, as logging out everywhere does, sparing other users'; a refresh keeps its sign-in's end, 30 days after logging in; a token minted while its sign-in was being ended is refused; a login or a change checked against a password that changed meanwhile fails; and logging in rehashes a password hashed with other settings than today's. Registering emails a link that verifies the address as it is opened, and a member may book only once their address is verified; only the latest link works, for 48 hours, opening it again does no harm, and a verified address needs no new link. Each security event writes its line, naming users and sign-ins by id and never an email address or a password, and the client of its request; a refresh token refused after logging out raises no alarm, a used one sent to log out is taken for a copy, and a `429` names its limit but not the email address it counts. A member of any role can leave, losing access and leaving their bookings behind, but the last owner cannot, and two owners leaving at the same moment leave one of them behind. Past 30 upcoming bookings in an organisation a member's next is refused with 409, until a cancellation, an expired hold or a booking's end frees a place, confirmed bookings and bookings in progress counting too; a retry still gets the booking its first attempt made, even two retries at once; another member's and another organisation's bookings count apart; and two bookings at the cap at once let only one through. The worker's jobs run here too, a reminder publishing its event unless the booking was cancelled or its booker has left; among them are a charge's outcome that races a hold's expiry, and payments and cancellations that wait for an expiry in progress. The worker deletes ended sign-ins as soon as it starts. A confirmation and a cancellation each publish their event, once, and holding a booking, a request that changes nothing, or a booker who has left publishes none. Paying asks for one charge however often it is sent, and refuses a booking that is not held, a hold that has run out and a card that is not a token. Each outcome of a charge is settled as the worker settles it: a success confirms a booking whose hold lasts, and is refunded otherwise, whether the expiry ran first or not; a decline frees the slot and tells the booker, even after the hold ran out, but not after a cancellation; a cancelled paid booking is refunded in full, once; a copy changes nothing; an outcome only a bug could send fails its job; a booker who has left still gets their refund, but no email; an outcome that waits on a cancellation or an expiry settles after it, a decline adding no email to a cancellation; and the database refuses a booking whose status and payment disagree. A test checks that exactly the inactive booking statuses free their slot. The three migrations that build indexes outside a transaction are run again over the leftovers of a failed run, the reminder backfill is replayed over bookings that are unreminded, reminded by a job that has died, cancelled, held, expired, or starting within a day, migration 0006 is undone over held, expired and confirmed bookings, migration 0009 is undone over jobs of kinds only a newer worker knows, and migrations 0011 and 0012 are undone only once the money in flight has settled, a charge or a refund, even one that starts while the undo waits, a refusal saying to apply the later migrations again so that it can settle, and redone over bookings in every status. The seed script runs here too, at a small scale. Each request that books, pays for or cancels a booking names it in its log, an unexpected error is logged with its traceback and hidden from the client, and the API sends its last spans as it shuts down. Too many registrations or logins from one client, a whole IPv6 /64 counting as one, too many logins to one account, changes of its password or verification emails for it, too many refreshes of one sign-in, too many member additions, organisations, locations and resources from one client or by one user, and too many booking requests by one user, are refused with 429 and Retry-After until their window ends, which starts at a key's first hit and does not move; every attempt counts, even one that adds no one, while a refused one changes nothing, so that a refused refresh token still works in the next window; Redis holds no email address or client address; and while Redis cannot count, registering, logging in, changing a password, asking for a verification email and adding members are refused with 503, and the rest goes on. Every response carries the security headers, a 500 included; the documentation page carries the policy described in Security headers and loads exactly the scripts, stylesheet and icon that policy allows, so that a FastAPI release that changes them fails a test instead of breaking the page; it answers HEAD as well, and behind a path prefix asks for the schema under that prefix; and no other page is served. Names and addresses with control characters or line breaks, a body with a JSON syntax error, a refresh token of the wrong shape, a lone surrogate, a time zone that does not exist and a booking at either end of the calendar are all 422s, never 500s, and no validation problem repeats a value from the body. A body over 16 KiB is refused as soon as it is too long, and before any route runs when the request announces its length, even a route that reads no body. While the database is unreachable or never answers, or a statement is kept waiting past its timeout, a request answers 503 with Retry-After within seconds, logging one line that leaves the statement's values out; any other database error is a 500, with its traceback. |
| `services/bookings/tests/concurrency` | That exactly one of 50 simultaneous requests for a slot, by 50 members, wins, that 20 inserts released at the same instant end in one booking and clean conflicts, never deadlocks, and that 50 simultaneous retries with one `Idempotency-Key` make one booking. 50 simultaneous payments for one booking ask for one charge. Races that must reach the database together come from members of their own, since one member's bookings take turns on the member's lock; the suite lifts the booking rate limit and the cap on upcoming bookings for the 50 retries, and for the job workers' tests, which book 40 slots each as one member. Four workers racing over 40 reminder jobs run each exactly once, and publish each reminder once; four racing over 40 paid holds, each charge's success falling due with its own booking's expiry, as half the holds run out, leave each booking confirmed, or expired and refunded exactly once. |
| `services/bookings/tests/contracts` | Its contract with the payments service: an example of each outcome, with the fields it reads, which its handlers take. As the sender, every event and command it publishes, made by its own code against a real Postgres as a user registers and bookings are confirmed, cancelled, reminded, charged, declined and refunded, matches the notifications and payments services' contracts. |
| `services/notifications/tests/unit` | The email for each event: the booking on the location's clock, with its zone on a time the clock shows twice, the amount paid, the price of a failed payment and the amount refunded, each in its currency's own unit, and a resource name with line breaks kept on the subject's one line; and the verification email, with its link and when the link stops working, in UTC. The mailer against a stand-in mail server that refuses, hangs up or drags out its replies; an address that looks like an encoded word still gets the email itself; the worker's session limit outlasts the slowest send; and settings never print a value they refuse. |
| `services/notifications/tests/integration` | Each event about a booking, stored as the worker's consumer stores it, is emailed to the booker through a real Mailpit, and a reminder that arrives once its booking has started is dropped; a verification link is emailed to the address it verifies, and one that expired before it could be sent is dropped. End to end through a real RabbitMQ with Compose's users, a confirmation the booking service's user delivers twice is emailed once, received by the service's own user. The migrations match the records, and can be undone and applied again. |
| `services/notifications/tests/concurrency` | A worker process killed while it waits on the mail server loses nothing, and its restarted successor sends the email exactly once. |
| `services/notifications/tests/contracts` | Its contract with the booking service: an example of each event, about a booking or an address to verify, with only the fields it reads, which its handlers turn into an email. |
| `services/payments/tests/unit` | What a charge command must carry, and what the worker runs: both commands, publishing their outcomes, the provider's delay and failure rate from its settings, and a session limit that outlasts the provider's timeout; and settings that never print a value they refuse. |
| `services/payments/tests/integration` | Against a real Postgres. The card decides each outcome; a key the provider has seen gets its first answer, a charge or a decline, and no second charge; a charge is refunded once, and only a charge that succeeded can be; and the settings delay a first answer past a caller's patience, while its retry is answered at once, or refuse calls. Each command is charged or declined, recorded and reported once; a second command for a booking already charged never reaches the provider; a charge or refund attempt that fails before or after the provider acted, a decline whose answer was lost included, is retried under the same key and moves money once; a first answer too slow, from a slow card or a slow provider, times out and its retry finds the charge; a command that breaks the contract fails before the provider is asked; and a refund of a charge that did not succeed fails, as an alarm. End to end through a real RabbitMQ with Compose's users, a command the booking service's user delivers twice charges once, and replies once as the service's own user. The migrations match the records, and can be undone and applied again. |
| `services/payments/tests/concurrency` | Four workers racing over ten copies of one command, with the provider slow to give its first answer so that the copies overlap, charge the booking once, and refund it once. A worker process killed after the provider charged, and before its job committed, leaves one charge and one reply. |
| `services/payments/tests/contracts` | Its contract with the booking service: an example of each command, with only the fields it reads, which its handlers take. As the sender, each outcome its handlers publish against a real Postgres, for a charge, a decline and a refund through the simulated provider, matches the booking service's contract. |
| `tests/saga` | The three services together, ending consistent after every failure injected. The booker signs up through the real verification email, which the booking service's relay publishes and the notifications service sends to Mailpit. A paid booking is confirmed, a declined card frees its slot, and a cancelled paid booking is refunded in full; a charge that lands after the hold ran out, or after the booker cancelled, is refunded if it succeeded, and if it was declined the booker hears only what they should. An answer lost or too slow, a provider that refuses calls for a while or until the hold has run out, and a refund refused at first each move money once; a charge job that died is replayed, after the hold ran out, with the statement under Background work, and refunded. The payments worker killed after the provider charged, after it refunded, or after RabbitMQ took its outcome but before it deleted it, and the bookings worker killed after storing an outcome but before acknowledging it, or while settling it, still charge, refund, settle and tell nothing twice. A payment made while the broker is down is refunded once the hold has run out, and an outcome held up by an outage confirms the booking if the broker returns within the hold, and is refunded if not. Every message published twice is acted on once, and money messages delivered again under new ids long after change nothing. A charge's success forged with the booking service's own credentials, on a broker that does not check its types, as one whose exchange is still direct, and while the real charge is in flight, is kept as a dead job and fails again when replayed, and the real decline settles the booking. Compose's broker definitions and settings bind each queue to exactly the types its service handles, give no service's user a tag, and let no service name another as a sender, publish another's types, even as a CC or BCC copy, publish through the default exchange, hold more than 16 connections or 16 channels, declare or delete the exchange, declare a queue, bind, unbind, redeclare or delete its own, or read another's; nor the notifications service publish at all, nor anyone send a message over 8 KiB or put a second consumer on a channel. Each service's database role has no rights to its tables but reading and writing rows, and is refused the rest: creating, changing, dropping or truncating a table, creating a temporary table, a large object, a function, a schema, an extension or a role, switching off constraints, becoming the owner, and reaching the server's files, programs or own databases. 20 simultaneous payments ask for one charge, and 20 racing a cancellation ask for one if any of them comes first and for none if the cancellation does. Three seeded runs of 16 bookings, with two workers of every service, workers killed and restarted, the broker cut and the provider misbehaving, end with every service agreeing. Paying for a booking is one trace, from the request to the email, each step the child of the step that caused it, and a hold that runs out is part of the trace of the request that made its booking. A request continues no trace that its client names, a health check leaves no span, and the API's lines about a booking or an unexpected error name the trace of their request. |

## Delivery

CI (`.github/workflows/ci.yml`) runs for every pull request and every push to `main`. A push that waits for a run in progress gives way to a newer one:

| Step | Pull request | `main` |
| --- | --- | --- |
| Lint, type-check, test, and check that the contracts are committed | Yes | Yes |
| Audit the locked packages | Yes | Yes |
| Build each service's image | Yes, and publishes none | Once, after both steps above pass, and publishes it |
| Scan each service's image | Yes | The published one, by its digest |
| Rehearse the deploy to staging, and try its alerts | Yes, on CI's own machine | No |
| Deploy to staging | No | The published images, once every scan has passed, if a server is set up |

The images are `ghcr.io/remoshan/holdfast-bookings`, `ghcr.io/remoshan/holdfast-notifications` and `ghcr.io/remoshan/holdfast-payments`. Each holds one service: its migrations, its worker and, for the booking service, the API. An image is tagged with its commit, and the one published last with `main` too, but whatever runs one names its digest, since a tag can move: repeating an older run, for example, moves `main` back to it. Published with each image are its SBOM, the list of every package in it; its provenance, which records how it was built and from which base image; and a statement, signed through Sigstore, that this repository's workflow built it from that commit (ADR-0023). To check an image, and to see what it holds:

```bash
gh attestation verify oci://ghcr.io/remoshan/holdfast-bookings:main --repo remoshan/holdfast-booking-platform \
  --signer-workflow remoshan/holdfast-booking-platform/.github/workflows/ci.yml --source-ref refs/heads/main
docker buildx imagetools inspect ghcr.io/remoshan/holdfast-bookings:main --format '{{ json .SBOM.SPDX }}'
```

Grype looks for known vulnerabilities in the image's Debian packages, in Python and in the packages Holdfast installs, and the scan fails on any of high or critical severity that has a fix. A weekly workflow scans the images published last again every Monday, since a vulnerability can be disclosed long after a build. An update that Dependabot proposes usually brings the fix. If there is none to take, as when only a newer minor version of Python has it, record the finding in `.grype.yaml` at the root of the repository, with the reason, and the scans pass over it:

```yaml
ignore:
  - vulnerability: CVE-2026-0000
    reason: Fixed only in Python 3.15, and Holdfast never parses such a file.
```

The rehearsal runs the script that the staging server runs, `deploy/staging/start.sh`, on a pull request's images, twice, so that a second version replaces a first. An account then registers through the TLS proxy, and its verification email must arrive. The rehearsal fails if a container crashed, as one does without a setting it needs, or if an old image is still running.

Next, `deploy/staging/alert-drill.sh` breaks that staging in the ways its alerts are for: it restarts RabbitMQ and a database, sends a used refresh token and a message nobody can read, guesses passwords at an address with a letter encoded, pays with a card the provider is slow over, fails a migration, restarts the API, the proxy and a worker over and over, and stops Redis. A Loki on CI's machine takes the lines Alloy sends and evaluates the alerts as Grafana Cloud does. Six must fire, for the services they should and no others. The two that take minutes are not waited for: the one about a worker cut off must be pending, and the one about silence is asked what it would say in ten minutes if no more lines came. A deploy or a short loss of RabbitMQ must set off none, and no email address and no token may be among the lines. The rehearsal also tests an update to Caddy, Jaeger, Alloy or Loki, which no test suite starts.

### Staging

Staging runs all of Holdfast on one server, from `compose.yaml` and what `compose.staging.yaml` changes in it, behind Caddy, which terminates TLS (ADR-0024). Its name holds its address: sslip.io resolves `203-0-113-7.sslip.io` to `203.0.113.7`. For a deploy, CI logs in over SSH and names a commit of `main` and its images. The server fetches the commit, pulls the images, stops the old API and workers, migrates the databases and starts the new version, while Caddy holds requests for up to 30 seconds. Staging holds test data only: nothing backs it up, and its emails stay in a Mailpit of its own. Its logs go to a free account at Grafana Cloud, once there is one, which emails you when something needs a look (A09, under Security).

To set it up, with any provider whose servers take cloud-init user data:

1. Make the deploy key, in a folder outside the repository and with an empty passphrase: `ssh-keygen -t ed25519 -f holdfast-deploy`.
2. Create a server with Ubuntu 26.04, an x86 processor, 4 GB of memory and an IPv4 address that will not change. In the provider's form:
   - The SSH key to log in with is one of your own. Without one, `ssh-keygen -t ed25519` makes it: its public half is `.ssh/id_ed25519.pub`, in your user folder. Do not use the deploy key here: it would then open the whole server.
   - The user data is `deploy/staging/cloud-init.yaml`, with the line in `holdfast-deploy.pub` in place of `ssh-ed25519 REPLACE-WITH-THE-DEPLOY-KEY`.
   - If the provider puts a firewall of its own in front, as AWS, Azure and Google Cloud do, open the TCP ports 22, 80 and 443 in it to every address, since CI logs in from a different one each time.

   The server sets itself up in a few minutes. Log in with `ssh ubuntu@<address>`, or as the user your provider names, such as `root`: `cloud-init status --wait` then says `status: done`.
3. In the repository's settings, create an environment named `staging`, let only the branch `main` deploy to it, and give it the secret `STAGING_SSH_KEY`, the whole contents of `holdfast-deploy`. Then delete that file.
4. Also in the repository's settings, under Secrets and variables, Actions, Variables, create two variables of the repository, not of the environment: `STAGING_HOST_KEY`, the line in the server's `/etc/ssh/ssh_host_ed25519_key.pub`, and then `STAGING_HOST`, its name, such as `203-0-113-7.sslip.io`. Every push to `main` now deploys, and so does running all jobs of its last CI run again. Without `STAGING_HOST`, CI skips the deploy.
5. Once CI has first published the images, check that the three packages are public, since the server pulls them without an account. If they are not, make them so, at the bottom of each package's settings, and run the deploy job again.
6. For the logs and alerts, open a free account at <https://grafana.com>, which asks for no payment card. Its region, such as Germany, is where the logs are kept, and cannot be changed later. Until this step is done, staging runs all the same, and its logs stay on the server.
   - On grafana.com, open your stack and then the details of its Loki, which show a URL and a user, a number.
   - In the stack's own Grafana, whose address is like `https://<stack>.grafana.net`, open Administration, Users and access, Cloud access policies. Create a policy with the scope `logs:write` alone, and add a token to it.
   - On the server, in staging's checkout (below), add these lines to `.env`, and then run `docker compose up --detach`:

     ```ini
     COMPOSE_PROFILES=logs
     LOKI_URL=<the URL>/loki/api/v1/push
     LOKI_USER=<the user>
     LOKI_TOKEN=<the token>
     ```
   - In Grafana, open Alerts & IRM, Alerting, Notification configuration, Contact points, and create one named `Holdfast email`, of the type Email, with the address you opened the account with. Send its test, and save it.
   - Under Administration, Users and access, Service accounts, add one with the role Editor, and a token to it. In the repository's settings, make that token the secret `GRAFANA_TOKEN` of the environment `staging`, and the address of the stack's Grafana the repository variable `GRAFANA_URL`. Every deploy now hands Grafana the alerts, so run the deploy job again.
   - Try it: `docker compose stop bookings-api` on the server, and within ten minutes an email must say that `/health` gives no good answer. `docker compose start bookings-api` ends that.
   - Try it again while Grafana is paused: Grafana Cloud pauses a free Grafana that nobody opens, and does not say whether its alerts go on meanwhile. Wait until the account's first 14 days, which are a trial, are over. Then leave Grafana closed and deploy nothing for a few days, until `https://<stack>.grafana.net/api/health` answers `404`; asking for that does not wake it. If no email comes then, open Grafana every few days, or have something else ask staging for `/health` too, such as an uptime monitor, which stands in for that one alert.

On the server, `sudo --login --user deploy` and then `cd holdfast` lead to the checkout staging runs from. Plain `docker compose` commands work on staging there, since its `.env` names both Compose files and holds the secrets.

| To | Do this |
| --- | --- |
| Read a process's log | `docker compose logs bookings-api`, on the server. For the API, the workers, the migrations and the proxy, `journalctl COM_DOCKER_COMPOSE_SERVICE=bookings-api --output cat`, as the user your provider gave you, also shows the lines of containers that a deploy has replaced. |
| Look into an alert | In Grafana, under Explore, with the data source `grafanacloud-<stack>-logs`, `{service_name="payments-worker"}` shows a service's lines, and `{job="holdfast"} \|= "<trace id>"` all that one request set off. What a line there calls `on the server`, the end of one cut at 1 KiB, and the proxy's errors about a single request or handshake are only in the log on the server. An email named `DatasourceError` means that Grafana could not query its own logs, not that staging has a fault. |
| Change an alert | Edit `deploy/grafana/alerts.yaml`, `deploy/staging/alert-drill.sh`, which tries each of them, and the list in A09. The next deploy replaces the alerts in Grafana, where they cannot be edited. If Grafana is asleep then, and only a person can wake it, the deploy job says so in a warning: open Grafana in a browser, tick the box, and run the job again. |
| Find out why a deploy failed | Read the deploy job's log. If only its last step failed, staging runs the new version, and Grafana the old alerts. If a container failed, `docker compose ps --all`, on the server, names it, and its own log says why. If none did, `docker compose logs caddy` says whether Caddy got its certificate. The API waits for its migration, so one that fails keeps it stopped until a deploy succeeds. |
| Open the web interfaces | `ssh -L 9025:10.213.1.201:8025 -L 9672:10.213.1.202:15672 -L 9686:10.213.1.203:16686 ubuntu@<name>`, on your machine, as the user your provider gave you. Mailpit is then at <http://localhost:9025>, RabbitMQ at <http://localhost:9672>, for the user `holdfast` with the `RABBITMQ_HOLDFAST_PASSWORD` in `.env`, and Jaeger at <http://localhost:9686>. |
| Go back to an older version | Run the deploy job of its CI run again, which GitHub allows for 30 days. If a migration came since, undo it first, on the server, while the newer version still runs: `docker compose run --rm bookings-migrate alembic downgrade <revision>`, with the newest revision the older version has, such as `0014`. The other services' migrations run in `notifications-migrate` and `payments-migrate`. |
| Start again with nothing | `docker compose down --volumes`, on the server, and then the deploy job. This deletes the databases, and the certificate, of which Let's Encrypt gives one name five a week. |

The server is set up once: a change to `cloud-init.yaml` takes a new server, or the same change by hand. All names under sslip.io share one weekly allowance of certificates, and Caddy keeps asking if it is used up. nip.io, which works the same way, has an allowance of its own: to change the name, change `HOST` in `.env` and `STAGING_HOST`, and deploy.

## Performance

Phase 4 measured every hot query against realistic volume and added only the indexes that the numbers justified (ADR-0011). Phase 5 measured the worker's poll for jobs the same way. To reproduce the measurements:

```bash
make up                              # a fresh stack, migrated to the latest revision
make seed                            # three minutes on an idle machine, ten on a busy one
docker compose stop bookings-worker  # its jobs would skew the timings, and can deadlock with the index drops
make explain                         # every query below, before and after its index
```

`make seed` builds 200 organisations from a fixed random seed, so every run has the same shape: a few large tenants and many small ones, a year of history and the 30 days ahead that the booking horizon allows. It also queues the reminder that each confirmed booking more than a day ahead would have: 34,772 jobs on the day Phase 5 measured. It refuses a database that already holds data. The seeded users are `user-00001@example.com` onwards, all with the password `holdfast-seed-password`. The seed predates the cap on upcoming bookings: its busiest bookers hold more than 30 in a large organisation, so the API refuses them another there until enough of theirs have ended.

| Table | Rows |
| --- | ---: |
| Bookings, 8% of them cancelled | 1,029,604 |
| Refresh tokens | 503,314 |
| Memberships | 17,200 |
| Users | 16,313 |
| Resources | 3,380 |
| Locations | 288 |
| Organisations | 200 |

`make explain` runs the exact SQL the application sends, captured from SQLAlchemy, with the heaviest parameters the data holds, such as the busiest resource and the user with the most bookings; only the `OFFSET` pages further down are written by hand, to compare the keyset pages with. "Before" drops the measured indexes inside a transaction that is rolled back, so both sides run on the same data. Each time is the median of seven warm runs on a development machine, in Docker Desktop on Windows. Times vary from run to run, the slow ones by as much as double, but the plans stay the same.

| Query | Before | After | Served by |
| --- | ---: | ---: | --- |
| My upcoming bookings, for the user with 3,123 bookings | 117.6 ms | 1.10 ms | `ix_bookings_active_user_id_end` |
| A resource's bookings, first page | 21.5 ms | 0.17 ms | `ix_bookings_resource_id_id` |
| The same list for a plain member, who sees only their own | 85.3 ms | 5.02 ms | `ix_bookings_resource_id_id` |
| Delete a resource that has no bookings | 154.4 ms | 0.42 ms | `ix_bookings_resource_id_id` |
| My organisations | 2.18 ms | 0.32 ms | `ix_memberships_user_id` |
| Log out of a sign-in with 202 refresh tokens | 112.3 ms | 9.04 ms | `ix_refresh_tokens_family_id` |
| A resource's availability on its busiest day | 0.21 ms | 0.20 ms | The exclusion constraint's index |
| Book a free slot | 0.85 ms | 0.70 ms | Writes two more index entries |

### What each index is for

- **`ix_bookings_active_user_id_end`** on `(user_id, upper(period)) WHERE status NOT IN ('cancelled', 'expired')`, 36 MB. "My upcoming bookings" wants a user's active bookings that have not ended. Without it, Postgres scanned all million bookings in parallel. Keyed by end time, the unfinished bookings form one short range at the end of each user's entries, so Postgres reads only those: 118 of the busiest user's 3,123, never more than the 30-day horizon allows, then sorts them by start. Keyed by start time, it could not tell where the unfinished ones begin and would read the user's whole history. Cancelled and expired bookings never appear in the list, so the index leaves them out; its condition and the exclusion constraint's are both written from `INACTIVE_STATUSES`, and migration 0007 rebuilt the index, beside the old one, when expired holds joined them.
- **`ix_bookings_resource_id_id`** on `(resource_id, id)`, 49 MB. A page of a resource's bookings walks this index from the cursor and stops after 21 entries, reading 24 buffers. Without it, Postgres walked the primary key and discarded 21,000 bookings of other resources. It also serves the foreign key from bookings to resources: Postgres does not index foreign keys by itself, so deleting an unused resource scanned every booking to prove that none referred to it. A plain member's view still reads all of the resource's bookings to find their own. That is 5 ms on the busiest resource, and members have `/users/me/bookings` for their own list, so it gets no index of its own.
- **`ix_jobs_queued_run_at`** on `(run_at) WHERE status = 'queued'`, 400 kB for 34,772 queued reminders. Every idle worker asks once a second for the most overdue queued job. Without the index, each poll read all 870 pages of the jobs table and sorted the jobs that were due, taking 10.7 ms; with it, the poll takes the first entry and stops after 5 buffers, taking 0.39 ms. Phase 5's run measured these on a busy machine, where every query took two to four times as long as in Phase 4's run, so the two times compare only with each other; the plans and buffer counts do not depend on the machine. Dead jobs are left out of the index, so however many pile up, they never slow the poll.
- **`ix_memberships_user_id`** on `(user_id)`, 528 kB. The primary key `(organisation_id, user_id)` cannot find one user's memberships, so listing your organisations scanned all 17,200 memberships, a cost that grows with every member of every organisation.
- **`ix_refresh_tokens_family_id`** on `(family_id)`, 4 MB, small because B-tree deduplication stores a repeated family id once, with a list of the rows that hold it. A logout or a replayed token revokes the whole family; without it, Postgres scanned all 503,314 tokens. Finding the 202 tokens now takes 0.6 ms. The rest is writing 202 new row versions, and a typical sign-in has only 15 tokens. A refresh also uses it to check that no token of its sign-in has been revoked, which is how a token minted while its sign-in was being ended is refused. Changing a password or logging out everywhere revokes a user's tokens by user id, which has no index of its own, so it reads the whole table as a logout did before this index: about 110 ms at the seeded half-million. Both are rare, and asked for by the user, while an index would be written on every refresh, so they get none.

**Availability needs no new index.** The exclusion constraint keeps a GiST index on `(resource_id, period)` for active bookings, which is exactly what availability asks: an index-only scan that reads 5 buffers.

**What the indexes cost.** The two new booking indexes add 85 MB to a 139 MB table, and each booking writes two more index entries: three more buffers touched per insert, a difference lost in the noise of a single insert. Migration 0005 builds the indexes with `CREATE INDEX CONCURRENTLY`, so bookings keep flowing while it runs; on this data it took 18 seconds. Phase 5's unique index on idempotency keys holds only the bookings made with a key, so a booking without one writes nothing to it; on the seed, which sends no keys, it takes 8 kB.

### Offset versus keyset pagination

The busiest resource has 2,013 bookings, so the last page of its list is about 100 pages deep.

| Depth | `OFFSET` | Keyset |
| ---: | ---: | ---: |
| 0 | 0.17 ms | 0.12 ms |
| 1,006 | 7.08 ms | 0.18 ms |
| 1,993 | 9.09 ms | 0.31 ms |

`OFFSET` has to produce every row before the page and throw it away. For a deep page Postgres stops following the index and instead fetches all of the resource's bookings, spread over about 1,900 table pages, to sort them, so the cost grows with the list. A keyset page asks for the rows after the last one seen, which the index finds directly, so every page reads about 25 buffers however deep it is. Every list in the API pages by keyset (ADR-0010).

## Architecture

Holdfast is a uv workspace with one folder per service under `services/`, the libraries they share under `libs/`, and the suite that tests the services together under `tests/`. Each service and library has its own dependencies, settings and tests, and its package in the `holdfast` namespace, such as `holdfast.bookings`; each service also has its own database, migrations and container image. The services share no code but the two libraries, messaging and observability, and talk only through RabbitMQ; import-linter forbids each service to import another.

```mermaid
flowchart LR
    client([client]) -->|HTTP| api[bookings-api]
    api --> bookingsdb[(bookings database)]
    api -->|rate-limit counts| redis[(Redis)]
    bookingsworker[bookings-worker] --> bookingsdb
    bookingsworker -->|events and commands from the outbox| rabbitmq{{RabbitMQ}}
    rabbitmq -->|bookings queue| bookingsworker
    rabbitmq -->|notifications queue| notificationsworker[notifications-worker]
    notificationsworker --> notificationsdb[(notifications database)]
    notificationsworker -->|SMTP| mailserver[mail server]
    rabbitmq -->|payments queue| paymentsworker[payments-worker]
    paymentsworker -->|outcomes from its outbox| rabbitmq
    paymentsworker --> paymentsdb[(payments database)]
    paymentsworker --> provider[simulated provider]
```

The booking service is a modular monolith with strict layers: each layer may import only the layers below it.

```mermaid
flowchart TD
    api["api: routers, schemas, problem details"] --> services["services: use cases, transactions"]
    worker["worker: runs queued jobs"] --> services
    services --> repositories["repositories: table mappings and all SQL"]
    services --> domain["domain: entities and booking rules"]
    repositories --> domain
```

The API and the worker are two entry points into the same services. import-linter enforces the layers in CI: routers never import repositories, and the domain imports no framework. `core` holds cross-cutting infrastructure: configuration, password hashing, tokens and the rate limiter. The notifications service is a worker and little else: it turns each event into an email. So is the payments service: it charges and refunds bookings through the provider when asked, and reports each outcome.

```text
holdfast-booking-platform/
├── .github/                       # CI and delivery, the weekly audit, Dependabot
├── services/
│   ├── bookings/                  # the booking service
│   │   ├── src/holdfast/bookings/
│   │   │   ├── main.py            # application factory and lifespan
│   │   │   ├── server.py          # the API's process: uvicorn, writing JSON logs
│   │   │   ├── worker.py          # background worker process
│   │   │   ├── api/               # routers, schemas, problem details, rate limits, headers, body limit
│   │   │   ├── services/          # use cases, their transactions, events, jobs and payments
│   │   │   ├── domain/            # entities and booking rules, free of frameworks
│   │   │   ├── repositories/      # table mappings and all SQL
│   │   │   └── core/              # settings, password hashing, tokens and the rate limiter
│   │   ├── migrations/            # Alembic environment and versioned migrations
│   │   ├── scripts/
│   │   │   ├── seed.py            # realistic volume for measuring queries
│   │   │   └── explain.py         # EXPLAIN ANALYZE of the hot queries
│   │   ├── tests/
│   │   │   ├── unit/              # domain rules, no database
│   │   │   ├── integration/       # through HTTP against a real Postgres
│   │   │   ├── contracts/         # its side of each contract with another service
│   │   │   └── concurrency/       # racing bookings and racing workers
│   │   └── pyproject.toml         # the service's dependencies and tool settings
│   ├── notifications/             # the notifications service
│   │   ├── src/holdfast/notifications/
│   │   │   ├── worker.py          # the worker process: events in, emails out
│   │   │   ├── events.py          # the events it receives, as it reads them
│   │   │   ├── handlers.py        # what it does with each event
│   │   │   ├── emails.py          # the email for each event
│   │   │   ├── mail.py            # sending over SMTP, with a deadline
│   │   │   ├── records.py         # its tables, all from the messaging library
│   │   │   └── config.py          # settings
│   │   ├── migrations/
│   │   ├── tests/                 # unit, integration, contract and concurrency suites
│   │   └── pyproject.toml
│   └── payments/                  # the payments service
│       ├── src/holdfast/payments/
│       │   ├── worker.py          # the worker process: commands in, outcomes out
│       │   ├── messages.py        # the commands it takes and the outcomes it sends
│       │   ├── handlers.py        # what it does with each command
│       │   ├── provider.py        # the simulated provider, with books of its own
│       │   ├── records.py         # its tables: the ledger, the provider's books, the library's
│       │   └── config.py          # settings
│       ├── migrations/
│       ├── tests/                 # unit, integration, contract and concurrency suites
│       └── pyproject.toml
├── libs/
│   ├── messaging/                 # the messaging library the services share
│   │   ├── src/holdfast/messaging/
│   │   │   ├── envelope.py        # the envelope every message travels in
│   │   │   ├── records.py         # the library's tables; each service copies the ones it uses
│   │   │   ├── jobs.py            # the job queue: retries, dead jobs, SKIP LOCKED
│   │   │   ├── outbox.py          # messages sent with the transaction of their change
│   │   │   ├── inbox.py           # messages received once each, as jobs
│   │   │   ├── tracing.py         # the trace each message and job carries
│   │   │   └── worker.py          # the worker process a service runs
│   │   ├── tests/                 # unit, integration and concurrency suites
│   │   └── pyproject.toml
│   └── observability/             # how each process traces and logs
│       ├── src/holdfast/observability/
│       │   ├── logs.py            # a line of JSON for each record, naming its trace
│       │   └── tracing.py         # the SDK set up from the environment, and NoPropagation
│       ├── tests/
│       └── pyproject.toml
├── tests/
│   └── saga/                      # the failure-injection suite: the three services together
│       ├── conftest.py            # Postgres, RabbitMQ, Redis and Mailpit, and a fresh system per test
│       ├── system.py              # the services running, a booker, and what each service holds
│       ├── faults.py              # a cut broker, a failing provider, dying workers, copies, forgeries
│       ├── invariants.py          # what the services must agree on once settled
│       ├── test_*.py              # outcomes, provider faults, crashes, outages, copies, senders, broker users, database roles, chaos, tracing
│       └── pyproject.toml
├── pacts/                         # the contracts between the services, which their tests write
├── deploy/
│   ├── alloy/                     # sends staging's logs to Grafana Cloud
│   ├── caddy/                     # staging's TLS proxy
│   ├── grafana/                   # staging's alerts
│   ├── postgres/                  # the roles a service's migrations, API and workers connect as
│   ├── rabbitmq/                  # the broker's exchange, queues, bindings, users and their rights, and its caps
│   └── staging/                   # sets up the server, starts a version on it, and tries its alerts in CI
├── compose.yaml
├── compose.staging.yaml           # what staging changes in it
├── Dockerfile                     # builds the image of any one service
├── Makefile
└── pyproject.toml                 # the workspace, shared development tools and lint rules
```

## Architecture decisions

Each structural decision is recorded once and never rewritten after acceptance; a later decision supersedes it instead. A correction that leaves the decision itself unchanged is marked as an amendment, with its date.

<details>
<summary><strong>ADR-0001: Technology stack</strong> (Accepted, 2026-10-31; amended 2026-12-27)</summary>

**Context.** Holdfast is a backend-first learning and portfolio project. Effort should go into concepts (concurrency control, tenancy, distributed workflows), not into learning a language. The booking domain needs a database that can enforce non-overlapping time ranges natively.

**Options considered.**

1. *Python with FastAPI.* Familiar, async-native, generates OpenAPI docs for free. Weaker static guarantees than JVM or .NET, mitigated with strict mypy.
2. *Java with Spring Boot.* Industry standard in enterprise shops, but a new language and framework would dominate the learning effort.
3. *C# with ASP.NET Core.* Same trade-off as Spring Boot.

For the database, PostgreSQL was the only serious candidate: range types, exclusion constraints and `SKIP LOCKED` are central to later phases, and MySQL offers none of them.

**Decision.** Python 3.14 with FastAPI, PostgreSQL 18, SQLAlchemy 2.0 in async mode over asyncpg, Alembic for migrations, Pydantic v2 at the API edge, uv for dependency management, and pytest with Testcontainers so every integration test runs against a real Postgres. *Amended 2026-12-27:* SQLAlchemy is at 2.1 now.

**Consequences.** One async stack end to end, so the Phase 2 concurrency tests exercise real parallel requests. Tests need Docker, locally and in CI. PostgreSQL 18 is required (see ADR-0003). The stack is fixed for the life of the project. *Amended 2026-12-27:* its versions are not.

</details>

<details>
<summary><strong>ADR-0002: Layered architecture and import rules</strong> (Accepted, 2026-10-31; amended 2026-12-27)</summary>

**Context.** The codebase will grow for months and gain background workers and extracted services. Business rules must stay testable without a web server or database, and tenant filtering must live in one predictable place.

**Options considered.**

1. *Ports and adapters.* The domain defines repository interfaces and repositories implement them. Maximum decoupling, but every repository needs an interface plus an implementation, and the integration tests already run against real Postgres, so fake repositories add little.
2. *Strict layers.* `api → services → repositories → domain`, each importing only downward. Less ceremony, same protection for the domain.
3. *No enforced layering.* Fastest to start, but structure erodes without a check.

**Decision.** Strict layers:

- `api` parses the request, calls exactly one service function and maps the result to a response. *Amended 2026-12-27:* refreshing tokens calls two, the first to find the sign-in that its rate limit counts (ADR-0020).
- `services` implement use cases and own transactions and permission checks.
- `repositories` hold all SQL; every query on tenant data filters by `org_id`. *Amended 2026-12-27:* the column is called `organisation_id`, and ADR-0005 names the queries that filter by something else. SQLAlchemy mappings are named `*Record` and are translated into domain entities, never returned past this layer.
- `domain` holds entities, value objects and rules, and imports nothing from FastAPI or SQLAlchemy.
- `core` holds cross-cutting infrastructure and may be used by any layer.

The `/health` endpoint is infrastructure, not a use case, so it checks the database engine directly. The rules will be enforced in CI with import-linter once the `services` and `domain` packages exist in Phase 1. *Amended 2026-12-27:* it enforces them now, as part of `make lint`.

**Consequences.** Domain rules are unit-testable in milliseconds and tenant filtering has a single home. Mapping between records and entities is extra code.

</details>

<details>
<summary><strong>ADR-0003: Primary keys are database-generated UUIDv7</strong> (Accepted, 2026-10-31)</summary>

**Context.** Every table needs a primary key, and IDs appear in URLs. Sequential integers expose how many bookings or organisations exist and invite guessing other tenants' IDs.

**Options considered.**

1. *`bigint` identity.* Compact and fast, but enumerable.
2. *UUIDv4.* Unguessable, but random values scatter B-tree inserts and bloat indexes.
3. *UUIDv7.* Unguessable to outsiders and time-ordered, so inserts stay at the right edge of the index.

**Decision.** UUIDv7 primary keys generated by PostgreSQL 18's built-in `uuidv7()` as the column default.

**Consequences.** Keys are 16 bytes instead of 8, and a key reveals its row's creation time, which is acceptable here. Clients never choose IDs. PostgreSQL 18 or newer is required in every environment.

</details>

<details>
<summary><strong>ADR-0004: Errors are RFC 9457 problem details</strong> (Accepted, 2026-10-31; amended 2026-12-27)</summary>

**Context.** Clients need one predictable shape for every failure: invalid input, missing entities, broken booking rules and server faults. FastAPI's defaults use one body for validation errors and another for everything else.

**Options considered.**

1. *FastAPI's defaults.* No code, but two shapes, and validation errors echo the rejected input back, which could leak secrets once passwords arrive.
2. *A custom envelope* such as `{"error": {"code": ..., "message": ...}}`. Simple, but every client has to learn a format that exists only here.
3. *RFC 9457 problem details.* An IETF standard that HTTP tooling already understands, with room for extension members such as `errors`.

**Decision.** Every error response is `application/problem+json`. *Amended 2026-12-27:* except the `503` of `/health`, which has the shape of its `200`, as a status rather than a problem. Services raise domain errors, and one table in `api/errors.py` maps each to a status code. *Amended 2026-12-27:* every layer raises them, repositories included. A problem that means more than its status code gets a type URI that resolves to its documentation in this README; the rest use `about:blank`. Validation problems point at each invalid input without echoing its value. *Amended 2026-12-27:* that goes for the body; `instance` holds the path as it was sent, a malformed id included. Unexpected exceptions return a generic `500` problem while the traceback goes to the server log.

**Consequences.** One error format everywhere, and OpenAPI documents every `4XX` and `5XX` response as a problem. *Amended 2026-12-27:* except `/health`'s `503`. Type URIs are part of the API contract, so they must stay stable even if the documentation moves.

</details>

<details>
<summary><strong>ADR-0005: The organisation is part of the URL path</strong> (Accepted, 2026-10-31; amended 2026-12-27)</summary>

**Context.** Every request for tenant data must name its organisation, so that repositories can scope their queries. The project brief suggested passing it in a header.

**Options considered.**

1. *An `X-Organisation-ID` header.* Shorter URLs, but organisation CRUD would still use paths, giving two styles, and the tenant would not show in URLs or access logs.
2. *A path prefix, `/organisations/{organisation_id}`.* Explicit, uniform and visible in logs and links; the pattern GitHub uses for `/orgs/{org}`. URLs get longer.
3. *A subdomain per tenant.* Needs DNS and TLS for every tenant, which is far more than this project needs.

**Decision.** The path prefix, with shallow nesting: collections sit under their parent (`…/locations/{location_id}/resources`) and single items directly under the organisation (`…/resources/{resource_id}`). Every repository query on tenant data filters by `organisation_id`, and composite foreign keys such as `(organisation_id, location_id)` stop a row from ever referencing another tenant's row. *Amended 2026-12-27:* the lists of a user's organisations and upcoming bookings, and the search for an idempotency key, filter by the user; a resource's taken periods by the resource, once it was found in its organisation. Until Phase 3 adds authentication, an `X-User-ID` header names the user making a booking.

**Consequences.** A request for another tenant's data finds nothing and returns `404`. Phase 3 only has to check that the caller is a member of the organisation in the path.

</details>

<details>
<summary><strong>ADR-0006: Bookings are UTC ranges checked against local rules</strong> (Accepted, 2026-10-31)</summary>

**Context.** Bookings must never overlap, must respect each location's opening hours in its own time zone, and must stay correct across daylight-saving changes. One organisation can have locations in several time zones.

**Options considered.**

1. *Separate start and end columns.* Familiar, but every overlap check becomes hand-written comparisons, and the Phase 2 exclusion constraint needs a single range value.
2. *A `tstzrange` column in UTC.* Postgres understands range overlap (`&&`) natively and can index and constrain it.
3. *Local wall-clock times.* Simple to display, but ambiguous across daylight-saving changes and between time zones.

**Decision.** A booking's period is a half-open `[start, end)` `tstzrange` in UTC, so back-to-back bookings do not overlap. Each location has an IANA time zone and weekly opening hours in local wall-clock time, stored as a small JSONB value on the location because they are always read and replaced together. The booking rules are checked in local time, while durations and prices use elapsed UTC time.

**Consequences.** Overlap and availability queries are range operations, ready for an exclusion constraint. A booking that spans a daylight-saving change is charged for the hours that actually pass. Overnight and multi-day bookings are not possible.

</details>

<details>
<summary><strong>ADR-0007: Postgres prevents double-booking with an exclusion constraint</strong> (Accepted, 2026-11-05; amended 2026-12-27)</summary>

**Context.** Phase 1 checked for an overlapping booking and then inserted, so two requests could both pass the check before either committed. Measured with 50 simultaneous requests for one slot, that code confirmed two to four bookings for the same hour in each of five runs.

**Options considered.**

1. *Lock the resource row with `SELECT … FOR UPDATE`, then check and insert.* Correct only while every write path remembers to take the lock first, and it queues every booking of a resource, even bookings that cannot overlap.
2. *An advisory lock per resource.* The same queueing and the same reliance on discipline, with a lock key the schema knows nothing about.
3. *`SERIALIZABLE` isolation.* Postgres detects the conflict, but every booking path then needs a retry loop for serialization failures.
4. *An exclusion constraint.* `EXCLUDE USING gist (resource_id WITH =, period WITH &&)` makes the database reject any overlapping active booking, whichever code path writes it, while bookings that do not overlap proceed in parallel. Its index also serves the availability query.

**Decision.** The exclusion constraint, which needs the `btree_gist` extension. It covers every status except `cancelled`, so a status added later blocks overlaps until it is deliberately freed; forgetting to update the constraint can never allow a double booking. *Amended 2026-12-27:* since Phase 5 it leaves out `expired` bookings too (ADR-0013). Bookings are written with `INSERT … ON CONFLICT ON CONSTRAINT ex_bookings_no_overlap DO NOTHING`, and an insert that returns no row becomes a `409`. *Amended 2026-12-27:* the insert's `ON CONFLICT DO NOTHING` names no constraint now, so that it also covers the unique index on idempotency keys (ADR-0014). A plain `INSERT` also keeps the guarantee, but colliding inserts wait for each other: in the concurrency suite's racing test it turned 38 to 57 of 190 losing requests into deadlock errors, each after a one-second wait, against none with `ON CONFLICT`.

**Consequences.** No double booking however many API instances run, which the concurrency suite proves on every CI run. Losing requests get a clean `409` at once. A new booking status needs a migration if it should free its slot. Every environment needs `btree_gist`, a trusted extension that managed Postgres services such as Neon provide.

</details>

<details>
<summary><strong>ADR-0008: Short-lived JWT access tokens with rotating refresh tokens</strong> (Accepted, 2026-11-08; amended 2026-11-20, 2026-12-19 and 2026-12-27)</summary>

**Context.** Every request must prove who sent it, replacing the temporary `X-User-ID` header of ADR-0005. The API will run as several instances, its clients are the OpenAPI page today and a web app later, and a stolen credential must be possible to cut off.

**Options considered.**

1. *Server-side sessions.* An opaque token looked up on every request. Revocation is instant, but every call costs a database query.
2. *Long-lived JWTs.* No lookups at all, but a stolen token keeps working until it expires and cannot be revoked.
3. *Short-lived JWT access tokens plus rotating refresh tokens.* Access tokens are verified with the signing key alone. Refresh tokens are opaque, stored only as hashes, and replaced on every use; sending a used one again revokes every token from that sign-in.

**Decision.** Option 3. Access tokens last 15 minutes and are signed with HS256, the only algorithm the API accepts, so a forged `alg: none` token is refused. Refresh tokens last 30 days, and each sign-in's chain of them shares a family id so that a replay revokes all of them. Passwords are hashed with Argon2id in a worker thread, an unknown email takes as long to reject as a wrong password, and old hashes are upgraded at login when the hashing settings get stronger. *Amended 2026-12-27:* an old hash is replaced whenever its settings are other than today's, stronger or not. Responses that carry tokens are marked `Cache-Control: no-store`. *Amended 2026-12-19:* a refresh no longer prolongs its sign-in: every refresh token of a sign-in expires 30 days after logging in, so the sign-in ends then however often its client refreshes, and its used tokens stop piling up. A user can now end every sign-in at once, by changing their password, given the current one, or by logging out everywhere.

**Consequences.** Authenticating a request needs no database lookup. Logging out or detecting a replay ends the refresh tokens at once, but an access token already issued stays valid for up to 15 minutes. Two clients that refresh with the same token at the same moment are treated as a replay and signed out, a deliberate trade for simplicity. Only the API holds the HS256 key, so if extracted services ever need to verify user tokens, the keys must become asymmetric. Expired refresh tokens pile up until a Phase 5 job removes them. *Amended 2026-11-20:* no job removes them. Once a day the worker deletes the tokens of every sign-in whose tokens have all expired or been revoked; a sign-in with a live token keeps its used and expired ones (see Background work).

</details>

<details>
<summary><strong>ADR-0009: Roles belong to memberships, and services enforce them</strong> (Accepted, 2026-11-08; amended 2026-12-20)</summary>

**Context.** One user can belong to several organisations with a different role in each. Permission checks must live in the service layer, not only in routers, and tenant isolation must leak nothing to outsiders.

**Options considered.**

1. *One global role per user.* Simple, but it cannot express "admin here, member there".
2. *Checks in the routers, as FastAPI dependencies.* Visible in each route's signature, but background workers and any future entry point would bypass them.
3. *A role per membership, checked at the start of every service function.* Every entry point passes the same check.

**Decision.** Option 3. Every organisation-scoped use case starts with `require_membership`, which reports outsiders as `404`, exactly like an organisation that does not exist, and members below the required role as `403`. The rules about who may manage whom and who sees every booking live in the domain's `Membership`. Any change to memberships first locks the organisation's row, so two owners who step down at the same moment cannot leave it without an owner.

**Consequences.** A permission matrix calls every organisation endpoint as five kinds of caller, and a test fails when a new endpoint is missing from it. Every service function takes the caller's id. Outsiders cannot tell an organisation that exists from one that does not. *Amended 2026-12-20:* except by timing. Changing or removing a member locks the organisation's row before the membership check, so an outsider who already holds an organisation's id gets their `404` a little later when the organisation exists (Security, A01).

</details>

<details>
<summary><strong>ADR-0010: Lists page by keyset, never by offset</strong> (Accepted, 2026-11-10; amended 2026-12-27)</summary>

**Context.** Every list endpoint returns pages, and some lists grow without end: a resource gains bookings every day it exists. Phase 1 adopted opaque cursors; Phase 4 measured the alternative at depth.

**Options considered.**

1. *`OFFSET` and `LIMIT`.* Simple, and clients can jump to any page, but Postgres produces and discards every row before the page, so deep pages get slower. A row inserted between two requests also shifts every later page, repeating or skipping an item.
2. *Keyset pagination.* Each page asks for the rows after the last one seen, which an index finds directly, so every page costs the same and new rows shift nothing. There are no page numbers or totals.

**Decision.** Keyset pagination behind an opaque cursor that holds the last item's id. Lists are sorted by their UUIDv7 id, which is creation order. *Amended 2026-12-27:* a membership has no id of its own, so members are sorted by their account's, in the order the accounts were created. Your upcoming bookings are sorted by start time and then id; their cursor still holds only the id, and the booking's start is looked up from it. On the busiest resource, the last page took 9.09 ms with `OFFSET` and 0.31 ms with a cursor.

**Consequences.** A page costs the same however deep a client reads. Clients cannot jump to a page number or show a total count. Each list needs an index that matches its order, such as `(resource_id, id)` for a resource's bookings. Cursors are opaque, so their encoding can change without breaking clients.

</details>

<details>
<summary><strong>ADR-0011: Indexes follow measured queries and are built concurrently</strong> (Accepted, 2026-11-10; amended 2026-11-16)</summary>

**Context.** An index speeds up the reads that use it, but slows every write to its table and takes space. Which queries need one only shows at volume. The bookings table must keep taking writes while an index is being added.

**Options considered.**

1. *Index every foreign key and filtered column up front.* A simple rule, but it builds indexes that no query uses and misses those that need an expression or a condition, such as a booking's end time or only active bookings.
2. *Wait for slow queries in production.* Real evidence, but only after users have suffered for it.
3. *Measure plans on seeded volume and add what the numbers justify.* A seed builds a realistic million bookings, and a script compares each hot query's plan with and without the candidate indexes.

**Decision.** Option 3, through `make seed` and `make explain`, with the results recorded under Performance. Migrations build indexes with `CREATE INDEX CONCURRENTLY`, which does not block writes but cannot run inside a transaction.

**Consequences.** Every index has a measured reason, and a query that is already fast, such as availability, gets none. Each booking now writes two more index entries. A migration that builds indexes concurrently is not atomic: a build that fails leaves an invalid index behind, and earlier builds stay done. *Amended 2026-11-16:* each such migration therefore first drops whatever a failed run may have left, so running it again recovers, and each migration commits with its own revision stamp (`transaction_per_migration`). The numbers need measuring again whenever the shape of the data changes.

</details>

<details>
<summary><strong>ADR-0012: Background jobs run from a Postgres table</strong> (Accepted, 2026-11-12; amended 2026-11-16, 2026-11-20, 2026-11-25, 2026-11-26, 2026-11-27 and 2026-12-23)</summary>

**Context.** Phase 5 needs work done later: releasing holds that are not confirmed in time and emailing reminders. A job must exist exactly when the change that needs it commits, since a hold without its expiry job would keep its slot forever. Killing a worker mid-job must lose nothing and duplicate nothing.

**Options considered.**

1. *Celery with Redis or RabbitMQ.* The usual choice in Python, with retries and scheduling built in. But the broker is a second system that cannot share the database's transaction: a job sent before a rollback still runs, and a crash between commit and sending loses it, unless an outbox sits in between. Brokers redeliver unacknowledged jobs, so every job must also tolerate running twice. It is one more service in Compose, CI and every environment.
2. *A Postgres-backed library*, such as Procrastinate. Jobs commit with the change, but the library brings its own schema, migrations and worker model, to keep in step with Alembic.
3. *A job table and a worker written here.* Jobs are rows written in the change's transaction. A worker claims one with `SELECT … FOR UPDATE SKIP LOCKED` and runs it inside that same transaction, so the job's writes commit together with its removal from the queue.

**Decision.** Option 3. Each job runs in a savepoint within the transaction that claimed it. Success deletes the job. Failure rolls back the job's writes and records the attempt, retrying after 30 seconds and doubling the wait each time; the tenth failure marks the job `dead` and keeps it for inspection. An idle worker polls every second. The worker's sessions set `idle_in_transaction_session_timeout`, so a job whose worker's machine vanished without closing its connection is freed after a minute. *Amended 2026-11-16:* after five minutes. smtplib's timeout bounds each reply of a send, not the whole send, so a reminder sent through a slow mail server could outlast one minute: Postgres would end the session mid-job, the attempt would go unrecorded, and the reminder would be sent again about every minute. The limit is now thirty times the timeout for one reply. *Amended 2026-11-20:* that timeout bounds each wait for data from the server, not each reply, so a server that kept answering slowly could hold a send, and the worker with it, for ever. A send is now cut off after a minute, and the limit is five times that; connecting cannot be cut short, but it times out for each address the host resolves to. *Amended 2026-11-25:* the queue moved into the messaging library, `holdfast.messaging`, so that every service's worker runs the same one. The database no longer checks a job's kind (migration 0009): each worker registers a handler for every kind it runs, and a job of a kind its worker has no handler for fails like any other, so that during a deploy a worker that knows the kind can still run it. Each service's worker declares its slowest job, and the idle limit is five times that, or five times the relay's ten-second publish timeout if that is longer. *Amended 2026-12-23:* a dead job is deleted 30 days after it died, since its payload and its last error can hold personal data. A job that dies has its `run_at` set to when its last attempt began, so that the 30 days never count time it spent waiting for a worker.

**Consequences.** A worker killed at any point loses nothing and applies nothing twice: Postgres rolls back its transaction, releases the lock, and the job is due again at once. The concurrency suite proves this by killing a worker process mid-job. Email is the exception: a worker that dies after the mail server accepted a reminder, but before committing, sends it again, so each reminder carries a stable `Message-ID` that mail clients can deduplicate. *Amended 2026-11-16:* so does any other failure between the server accepting a reminder and the job committing, such as a dropped database connection, or the server's reply to the message arriving after smtplib's timeout. A late reply fails the attempt, so a server that always replies late gets one copy per attempt, up to ten. A failure after that reply, such as an unanswered `QUIT`, does not fail the attempt. Each running job holds a connection and an open transaction, so jobs must stay short; a long job would need a lease instead of a lock. A job that crashes the process itself, rather than raising, rolls back its attempt count with everything else, so it would be retried forever instead of becoming dead. *Amended 2026-11-16:* a send that outlasts even the five-minute limit ends the same way. *Amended 2026-11-20:* a send no longer outlasts it: it is cut off after a minute, or as soon as it connects if connecting took longer. *Amended 2026-11-26:* the notifications service sends every email now, from a job of its own (ADR-0015), so the exception is its alone. The booking service's reminder job publishes an event instead, so all its jobs write only to its own database. *Amended 2026-11-27:* the payments service's jobs call a payment provider, which, like a mail server, acts outside the job's transaction. Each call names the booking's id as its idempotency key, and the provider answers a key it has seen as it did the first time, so a job that fails after the provider acted moves no money when it runs again.

</details>

<details>
<summary><strong>ADR-0013: Paid bookings are held, and a job queued with each hold expires it</strong> (Accepted, 2026-11-12; amended 2026-11-16, 2026-11-26 and 2026-11-27)</summary>

**Context.** A booking that costs something must keep its slot while the booker pays, but an abandoned one must free the slot after 10 minutes. Payments arrive in Phase 6, so until then something must stand in for them. The exclusion constraint (ADR-0007) blocks every status except `cancelled`.

**Options considered.**

1. *A sweep every few seconds* that expires every hold past its time. One statement, but it needs a scheduler, and it queries even when nothing is held.
2. *Lazy expiry*: treat a hold past its time as free wherever bookings are read or written. No background work, but every query must repeat the rule, and the exclusion constraint cannot, because its condition cannot depend on the current time.
3. *One job per hold*, queued in the transaction that creates the booking and due when the hold runs out.

**Decision.** Option 3. A booking with a price starts `held`, with `hold_expires_at` 10 minutes ahead, and a free booking starts `confirmed`. A hold that runs out becomes `expired` rather than `cancelled`, so clients, and Phase 6's refund of a charge that lands too late, can tell a lapsed hold from a cancellation. The new status frees its slot like `cancelled`, so migration 0006 rebuilds the exclusion constraint for `status NOT IN ('cancelled', 'expired')`. The expiry job, confirming and cancelling each lock the booking's row before changing its status, so a hold confirmed at the moment it expires ends up either confirmed or expired, never both. Confirming checks the hold's expiry itself, so a hold whose job is late still cannot be confirmed. `POST …/confirm` stands in for paying until the Phase 6 saga replaces it. *Amended 2026-11-27:* the saga has replaced it (ADR-0017). `POST …/pay` asks the payments service for the charge, and its outcome confirms the booking or releases it under the same row lock. Its hold still decides: a charge that lands after the hold has run out is refunded, even if the expiry job has not run yet.

**Consequences.** While a worker runs, a hold frees its slot within about a second of running out; with no worker, holds keep their slots, which errs on the side of never double-booking. *Amended 2026-11-16:* that second holds only while the queue is otherwise idle. Jobs run in the order they fall due, so an expiry due just after a batch of reminders waits until they are sent. *Amended 2026-11-26:* a reminder job now publishes an event rather than sending an email, so a batch of them holds an expiry up by a few milliseconds each. Postgres can neither change an exclusion constraint's condition nor build one concurrently, so migration 0006 locks the bookings table, reads included, while it rebuilds the constraint: 138 seconds with a warm cache and 274 seconds cold, for a million bookings on a development machine. It must run at a quiet time, and every future status that frees its slot costs the same. A test writes a booking in every status and checks that exactly the inactive ones leave their slot free, so a status added later cannot skip its migration.

</details>

<details>
<summary><strong>ADR-0014: Idempotency keys live on the booking they made</strong> (Accepted, 2026-11-12; amended 2026-12-18)</summary>

**Context.** A client whose booking request times out cannot tell whether the booking was made. Retrying blindly could book twice, and giving up could book nothing. The `Idempotency-Key` request header, which Stripe made common, is being standardised by the IETF.

**Options considered.**

1. *A table of keys and stored responses*, replayed byte for byte. It works for any endpoint, but needs a request fingerprint, a state for requests still in progress, and a job to delete old keys.
2. *Keys in Redis.* Fast, but another system, and a key would not commit together with its booking.
3. *A nullable `idempotency_key` column on bookings*, unique per user and written by the same `INSERT` as the booking.

**Decision.** Option 3, with the header optional. A request first looks for the user's booking with its key: for the same resource and period, it returns that booking with `201`; for a different request, it returns `422 idempotency-key-reused`. The insert's `ON CONFLICT DO NOTHING` now names no constraint, so a concurrent retry that loses the race on the key's unique index inserts nothing and returns the winner's booking instead of a conflict. A request that fails, such as one refused with `409`, writes nothing, so its key stays unused. *Amended 2026-12-18:* a member's bookings in one organisation now take turns on a lock of their own, for the cap on upcoming bookings, so a retry finds the booking its key made with its first lookup. Only the same key, sent at the same moment for another organisation, still meets the unique index, and gets `422`.

**Consequences.** One booking per key, which the concurrency suite proves with 50 simultaneous retries. There is no extra table and no job to expire keys: a key lasts as long as its booking. A retry returns the booking as it is now rather than the original response, so a hold that has expired since shows as expired. Only booking creation accepts a key so far.

</details>

<details>
<summary><strong>ADR-0015: Messages leave through an outbox and arrive as jobs</strong> (Accepted, 2026-11-26; amended 2026-12-02 and 2026-12-21)</summary>

**Context.** Phase 6 splits the work between services: email moves out of the booking service into a notifications service, and payments follow. Services share no database, so a change in one reaches another as a message. A message must leave exactly when the change it announces commits: one sent before a rollback announces a change that never happened, and one lost to a crash after the commit leaves the other service behind for good. RabbitMQ delivers a message again when a consumer stops before acknowledging it, so a receiver must also cope with copies.

**Options considered.**

1. *Publish to RabbitMQ after the commit.* Simple, but a crash or a broker outage between the commit and the publish loses the message.
2. *Change data capture*, such as Debezium reading Postgres's write-ahead log into a broker. Nothing is lost, but it brings Kafka Connect and replication slots to run and watch: far more machinery than two services need.
3. *A transactional outbox and an inbox*, in a library the services share. A message is a row of the sender's `outbox` table, written in the change's transaction. A relay in the sender's worker publishes committed rows with publisher confirms, and deletes each one once RabbitMQ has stored it. The receiver stores each delivery as a job in its own database, once per message id, before acknowledging it.

**Decision.** Option 3, as the library `holdfast.messaging`, with aio-pika as the RabbitMQ client. One direct exchange, `holdfast`, routes each message by its type, such as `bookings.booking_confirmed`, and each receiving service has one durable classic queue, bound to the types it handles. A message travels in an envelope of id, type, time and data; a delivery that is not one is kept as a dead job rather than dropped. A received message runs as a job of the receiving service, so it is retried, and kept once it dies, exactly like the service's own jobs (ADR-0012). The booking service publishes facts about bookings and orchestrates its own work; the notifications service reacts to them, knowing nothing of the booking service but the data its events carry.

**Consequences.** An event is published if, and only if, its change commits, whether the sender's worker or the broker fails. Delivery is at least once: a relay that stops after publishing a row but before deleting it publishes it again, and RabbitMQ redelivers what a consumer did not acknowledge. The inbox drops every copy that arrives within seven days of the first, so a receiver acts on each message once. Messages are not ordered, so a receiver must not rely on one event arriving before another. An event's data is a contract between the services: each receiver declares only the fields it reads and ignores the rest, so a sender may add fields but not rename or remove them. The notifications service keeps no booking data, so an email shows the booking as it was when its event was published. A service that publishes pays with an outbox table and a relay in its worker, and one that receives with a table of received ids and a consumer; a message waits for the relay's next poll, up to a second, before it leaves. *Amended 2026-12-02:* Pact now checks those contracts on every build. Each receiver's tests write an example of every message it takes, with only the fields it reads, which its own handlers must accept; the sender's tests produce each message with the real code, in the envelope the relay sends, and verify it against that example. A sender that renames or removes a field a receiver reads, or changes a message's type, fails its own tests. *Amended 2026-12-21:* each service logs in to RabbitMQ as a user of its own, named after it, and the relay names that user as each message's sender, which RabbitMQ refuses to let a user give as any but itself. A receiver stores a message only if its sender is the service its type begins with, and otherwise keeps it as an unreadable dead job, with its sender, so that no replay lets it in. The broker now declares the topology from its definitions: the exchange, each service's queue and the queue's bindings to the types the service handles, which a test keeps in step with the services' handlers. The exchange is a topic exchange, binding each type exactly as before, so that RabbitMQ can let a user publish only the types its name begins. A service's user may only read from its own queue and, if the service sends messages, publish its own types, over at most 16 connections and 16 channels, and the broker caps every client's consumers on a channel, AMQP 1.0 sessions and links, and message size: it can declare, bind, unbind or delete no exchange or queue, nor read another service's queue, so no stolen credential can divert, re-send or read what is sent to another service, or reach a service its own never sends to. It can still send what its own service sends, read, hold or drop what is sent to that service, and flood the services its own sends to. A service consumes its queue without declaring it, and connects again until the broker has it. The relay sends only the types its login's name begins, so a worker logged in as the wrong user leaves its messages waiting, with an error, rather than having RabbitMQ refuse them. A delivery RabbitMQ dead-lettered is refused as well: RabbitMQ re-publishes such a message under its first sender, along a route its queue was given, which only the administrator may give, and Holdfast asks it to dead-letter nothing. The sender is a transport rule, the same for every type, so the contracts leave it out.

</details>

<details>
<summary><strong>ADR-0016: Payments and notifications are the services extracted, and bookings stays whole</strong> (Accepted, 2026-11-27; amended 2026-12-27)</summary>

**Context.** Phase 6 splits two services out of the booking service. A split trades one transaction and calls within one process for a database, a queue, an image and eventual consistency, so it pays only for work that waits on an outside system failing on its own schedule, owns data nobody else reads, and needs nothing but asynchronous messages.

**Options considered.**

1. *A modular monolith,* with email and payments as modules and jobs of the booking service.
2. *Splitting the booking domain itself,* such as availability or accounts.
3. *Extracting the two edges that talk to outside systems:* email and payments.

**Decision.** Option 3. The notifications service owns SMTP and keeps no booking data: events in, emails out. The payments service owns the ledger of charges, the provider and, one day, its credentials, and knows a booking only by its id: commands in, outcomes out. Bookings, accounts, organisations and availability stay together: no double-booking and tenant isolation rest on one Postgres transaction, its exclusion constraint and its foreign keys, and splitting off authentication would put a network call in front of every request.

**Consequences.** A slow or failing mail server or payment provider can no longer hold up the API, a hold or its expiry, and each service deploys on its own. *Amended 2026-12-27:* each service has an image of its own, but staging always runs all three from one commit (ADR-0024). The cost is three databases, three images and three workers to run, and a payment that completes after the request that asks for it. The messages between the services become contracts that each side must keep.

</details>

<details>
<summary><strong>ADR-0017: The booking service orchestrates the payment saga, and notifications follows by choreography</strong> (Accepted, 2026-11-27)</summary>

**Context.** Paying spans two services: payments, which moves money, and bookings, which owns the hold and the slot. It has compensations: a decline releases the hold, and a charge that lands after the hold ran out, or for a booking cancelled meanwhile, is refunded. Which applies depends on the booking's status and hold at the moment the outcome arrives, and on whatever raced it, so the decision needs the booking's row and its lock.

**Options considered.**

1. *Choreography.* Each service reacts to the other's events and nobody owns the flow. Either the refund rule is split between the services, or payments must learn about holds and cancellations.
2. *Orchestration by the booking service.* It sends commands, and acts on each outcome that comes back.
3. *A separate orchestrator,* with a saga table and one more service to deploy, for a saga of two steps.

**Decision.** Option 2. The saga's state is the booking's `payment_status`, beside its `status`: `charging`, then `paid`, `declined`, or `refunding` and `refunded`. It changes under the booking's row lock, exactly where an expiry and a cancellation race an outcome. The booking service decides every step; the payments service carries each one out at most once and reports, and knows a booking only by its id. A check in the database keeps a booking with a payment confirmed exactly when it is paid, whatever code writes it, such as an old API instance during a deploy. Notifications stays choreographed: it takes the booking service's events and never sees a command.

**Consequences.** Every decision that depends on the hold is made in one place, under one lock, and tested as one state machine. The payments service can be replaced by a real provider's integration without the booking service changing. The booking service depends on the payments service's two commands and three outcomes, so their shapes are a contract. It never times out a charge itself, since only the provider knows whether money moved: a payments service that is down leaves bookings `charging`, their holds expiring on time, and a charge that lands late is refunded rather than prevented. So an outage longer than a hold ends in a charge and its refund, never in a booking confirmed without its money.

</details>

<details>
<summary><strong>ADR-0018: Each message and job carries the trace of the work that wrote it</strong> (Accepted, 2026-12-07)</summary>

**Context.** Phase 7 must trace one booking end to end. A booking's work crosses four processes and a broker, and much of it runs long after the request that set it off: a charge seconds after the request that pays, a hold's expiry ten minutes after the request that books, a reminder up to a month after the confirmation. OpenTelemetry's ready-made instrumentation follows work while it is handed on: a request into its handler, or a message from its publish into its consumer. Holdfast's work is handed on through rows instead: a message waits in an outbox until the relay polls, and a job waits in the queue until it falls due, so the trace would end at each commit.

**Options considered.**

1. *Ready-made instrumentation only,* for FastAPI, aio-pika and SQLAlchemy. Little code, but each relay pass and each job would start a trace of its own, since the context that wrote the row is gone when it is read, so one payment would be a dozen unconnected traces.
2. *The booking's id on every span,* found by searching. Each handler would have to know its booking, and the search shows a list of spans, not which one caused which.
3. *The trace context stored with each outbox row and job,* as W3C Trace Context, and continued whenever the row is published or run. The messaging library does it once, for every service.

**Decision.** Option 3. `publish` and `enqueue` store the current context in a `trace_context` column. The relay publishes each message in a producer span, `publish {type}`, that continues its row's context and sends it as the message's `traceparent` header; the consumer stores each delivery in a consumer span, `receive {type}`, that continues the header, and its job keeps that span's context; each attempt at a job runs in a span, `run {kind}`, that continues the job's. The receive and run spans end once their transaction has, so a step whose commit fails is an error, as is one cancelled midway. The context travels in the headers, not the envelope, so the contracts between the services stay as they are, and the library propagates W3C Trace Context alone, never baggage, which anyone upstream could fill. The API's spans come from FastAPI's own telemetry, which the instrumentation package would only duplicate, without its spans for each dependency and without health checks; the routes that make, pay for or cancel a booking tag their span with its id, which is how to find its trace. The API continues no trace that a request names: requests come from anywhere, and continuing one would let a client switch sampling off for everything its request sets off, or carry state of its own into every service. A new library, `holdfast.observability`, sets up OpenTelemetry's SDK in each process when `OTEL_EXPORTER_OTLP_ENDPOINT` names an endpoint, exporting over OTLP and HTTP to Jaeger, and gives the API the propagator that continues nothing. The messaging library depends only on OpenTelemetry's API, which records nothing until a process sets up the SDK.

**Consequences.** Everything a request sets off is one trace, however long its steps wait: a payment from the request to its email, or a hold's expiry ten minutes after the request that made the booking. A retried job keeps its context, so each attempt is another span of the same trace, as is a job run again after its worker died, and a trace can span a month, from a confirmation to its reminder. Each outbox row and job grows by a JSON object holding a `traceparent` of 55 characters. Rows written before the migrations that added the column, or written outside any trace, hold SQL NULL instead, and their work starts a trace of its own. Undoing the migrations below 0013 drops the columns the code writes, so the code still serving fails until they are back: a refused undo of migration 0011 says to apply them again with `alembic upgrade head`, so that the money in flight can settle. A message that no queue takes yet fails a `publish` span at every pass of every worker's relay until a service takes its type, a second apart while nothing else is being sent and back to back while other messages flow, as it logs a warning at each pass. A gateway in front of the API that traces requests would need the API to continue its traces, which a later decision would have to allow. A process that cannot reach its endpoint drops its spans and carries on: tracing cannot hold up a payment. Spans stop at the processes' own steps: queries, emails and provider calls show only as time inside their request's or job's span, which instrumenting SQLAlchemy and the provider could refine later.

</details>

<details>
<summary><strong>ADR-0019: Logs are lines of JSON on standard output that name their trace</strong> (Accepted, 2026-12-08; amended 2026-12-19)</summary>

**Context.** Phase 7 must trace a booking through the logs as well as the traces, across three services and four processes. The workers wrote lines of plain text, the API's own records went nowhere below a warning, and nothing tied a line in one service to the request that caused it in another. Every trace already carries an id across all the services (ADR-0018).

**Options considered.**

1. *Plain text, with the trace id added to the format.* Readable, but every tool that reads the logs must parse a format of our own, and a traceback spans many lines.
2. *A logging library such as structlog.* Context and processors, but a new dependency, and a second way to log beside the standard library's, which uvicorn, SQLAlchemy and aio-pika all use.
3. *OpenTelemetry's logs, exported over OTLP.* Logs and traces in one pipeline, but Jaeger stores no logs, so a log store and a collector would have to run beside it.
4. *The standard library's logging, with a formatter that writes each record as a line of JSON* naming the trace and span it was written in.

**Decision.** Option 4, in `holdfast.observability.logs`. The API and each worker write every record of INFO and above to standard output as one JSON object: its time in UTC, level, logger and message, the service that `OTEL_SERVICE_NAME` names, the trace and span ids of the span in hand, if any, and its exception's traceback, if any. The trace id is the correlation id: there is no request id of our own, since the trace's already crosses every service and leads to the trace in Jaeger. The workers set this up as they start. The API starts through `python -m holdfast.bookings.server`, which hands uvicorn the same configuration to apply in every process it starts, so that uvicorn's records, each request's access line among them, come through the same handler, and starts each request in a context of its own, so that no line can name an earlier request's trace. The API logs an unexpected error itself, in the request's span, and a request that makes, pays for or cancels a booking logs the booking's id, which ties the booking to the request's trace id.

**Consequences.** Any log shipper reads the lines as they are, and `grep` or `jq` picks out one request's lines from every service. A booking can be followed from its id through the logs alone: the lines of its requests name their trace ids, and each id finds everything its request set off. Lines written outside any span carry no trace id, such as a worker starting, or an error in its job loop, a daily chore or its connection to RabbitMQ; and a process without `OTEL_EXPORTER_OTLP_ENDPOINT` traces nothing, so its lines name only a trace that arrived with their work. An unexpected error in the API is logged twice: by the API, in the request's span, and by uvicorn, after the span has ended. A traceback stays on its line, escaped, so the raw lines are harder to read than text. The API's command is a module of ours rather than uvicorn's command line, with its host and port fixed in it. The migrations set up no logs of their own: they write only their warnings and errors, as plain text, since they are no part of any request. *Amended 2026-12-19:* a line the API writes while serving a request also names the request's client, which a middleware puts in a context variable that the formatter reads. uvicorn writes no access line for a request whose client hangs up before the answer starts, though the request runs on, so a trace id alone could not tie a security event to its client.

</details>

<details>
<summary><strong>ADR-0020: Rate limits are fixed-window counters in Redis, which logging in cannot do without</strong> (Accepted, 2026-12-09; amended 2026-12-16, 2026-12-19, 2026-12-20 and 2026-12-27)</summary>

**Context.** Phase 7 must limit logging in and booking. One attacker guesses one account's password from many clients; another tries passwords across many accounts from one client, or creates accounts by the thousand, each a password to hash; a member floods resources with bookings, and so with holds. The counts must be shared by every instance of the API, and must expire on their own.

**Options considered.**

1. *Counters in each process's memory.* Nothing more to run, but each instance counts alone, so the limit grows with the instances, and a restart forgets every count.
2. *A table of counters in Postgres*, upserted on each request. No new service, but a write on every login and every booking request, on the database that guards against double-booking, and rows that a job must delete once their window ends.
3. *Counters in Redis*: `INCR` and `EXPIRE` in one transaction. Atomic counters that expire on their own, in memory, in well under a millisecond, at the price of one more service to run.

**Decision.** Option 3, chosen over the Postgres counters of option 2, which needed nothing new to run. Each limit is a fixed window: a key's first hit starts a counter that expires when the window ends, and every request counts, whether it succeeds or not. Logging in is limited to 10 attempts for one email address in 15 minutes and 30 from one client in a minute; registering, to 20 from one client in an hour; booking, to 20 requests by one member in a minute. *Amended 2026-12-27:* by one user, in all their organisations together. A client is its address as uvicorn reports it, which behind a proxy comes from `X-Forwarded-For`, trusted only from the proxies that `FORWARDED_ALLOW_IPS` names; a whole IPv6 /64 counts as one client, since one host can hold it. A request over a limit is refused with `429 Too Many Requests` and `Retry-After`, the seconds left in its window, rounded up, before it touches the database; at login, even with the right password, so that a refusal tells a guesser nothing. Keys reach Redis as an HMAC under a key derived from `JWT_SECRET`, so Redis holds no email address or client address, nor a plain hash that a list of them could be matched against. A hit that Redis cannot count within half a second, whether it is away, slow, or busy with this process's other hits, fails securely where passwords are at stake: registering and logging in are refused with `503 Service Unavailable` and `Retry-After`. Booking fails open instead, and goes on unlimited, since its limit guards resources, not accounts. Both cases are logged.

**Consequences.** Guessing passwords cannot speed up by taking Redis down or by flooding the API until counting falls behind, but new sign-ins and registrations stop while Redis is away; signed-in users carry on, since refreshing tokens is not limited. A fixed window lets up to twice a limit through around the end of one window and the start of the next; a sliding window would stop that, at a sorted set per key. Anyone can keep one account from logging in, for up to 15 minutes at a time, by spending its attempts; the limit stops the guessing, and an account is never locked beyond its window. A restart of Redis forgets the counts, which matters little for windows of minutes. Clients behind one address, such as an office's, share its limits per client; the limit per email address is the one that protects an account. Changing `JWT_SECRET` changes every key, which only starts each count afresh. Only the API talks to Redis, so Compose keeps it off this machine's ports. *Amended 2026-12-16:* the OWASP walk added limits on adding members, 100 an hour per client and 50 per user, which fail closed, since adding an email without an account answers 404 and so tells which emails have one; on creating organisations, 30 a day per client and 10 per user; on creating locations and resources, together, 1,000 an hour per client and 500 per user; and on refreshing, 10 a minute per sign-in. Each per-user limit bounds one account, and its per-client twin one address, however many accounts it registers. The refresh limit counts per sign-in, looked up before the count, so that no one else behind an address can use it up; it slows how fast a sign-in's used tokens pile up, which only the sign-in's end bounds. All but the first fail open: they guard the database rather than accounts, and signed-in users still carry on while Redis is away. *Amended 2026-12-19:* changing a password is limited to 10 attempts for one account in 15 minutes, failing closed, since an access token taken from an account could otherwise be used to guess its current password. *Amended 2026-12-20:* asking for a verification email is limited to 5 for one account in a day, failing closed, since whoever registered someone else's address could otherwise flood it with emails (ADR-0021).

</details>

<details>
<summary><strong>ADR-0021: Registering emails a link that verifies the address as it is opened, and booking waits for it</strong> (Accepted, 2026-12-20)</summary>

**Context.** The OWASP walk found that no email address is ever verified: anyone can register with someone else's address, and every booking then emails that address about a booking its owner never made. Holdfast is an API with no client application of its own, so whatever a link in an email leads to, the API must serve it, or a client that does not exist yet.

**Options considered.**

1. *Record the risk, and verify nothing.* No code, but the emails go on reaching whoever was named.
2. *A link to a page the API serves, whose button posts the token.* Mail scanners that open every link would verify nothing, but the API would serve HTML and script of its own.
3. *A link to a client application's page, which posts the token.* The cleanest API, but no such page exists, so in development the link would lead nowhere.
4. *A link that verifies the address as it is opened,* `GET /auth/verify-email?token=…`.

**Decision.** Option 4, the owner's choice. Registering records a random 256-bit token on the account, only as its hash, with its expiry 48 hours later, and writes `bookings.verification_requested` to the outbox in the same transaction; the notifications service emails the link. The link's address comes from `PUBLIC_URL`, never from the request's `Host` header, which a client could point at a server of its own to collect the token. Opening the link marks the address verified. Opening it again changes nothing, even once it has expired, and only the latest link sent works. `POST /auth/verification-email` sends a new link, at most 5 times a day for one account, and refuses an address verified already with `409`. Until the address is verified, booking is refused with `403` and the `email-not-verified` problem, since booking is what makes Holdfast email the address. Logging in, setting up organisations and being added to them still work, so that a new user can ask for a new link and set up meanwhile. Accounts made before this decision start unverified and must ask for a link; the seed's made-up accounts are created verified.

**Consequences.** Mail scanners that open every link in an email, as some company mail systems do, verify the address without its owner's say: the cost of verifying as the link is opened. The token is in the link's query string, so the access line of the request that opens it holds it, and so does the request's trace, in Jaeger, whose spans record the query string. By then the link has done its work, unless the request failed, as while the database is away; such a link keeps working until it expires or a new one replaces it. The link also travels through the outbox, RabbitMQ and the notifications service's job table, and a dead job keeps it for 30 days. An address someone registered falsely stays taken, since an unverified account never lapses. A verification email held up past its link's expiry, by an outage, is dropped rather than sent. Bookings made before this decision keep sending their emails, whoever made them. Undoing migration 0014 drops only its index, so that applying it again keeps every account's verification.

</details>

<details>
<summary><strong>ADR-0022: A service's migrations own its database, and its API and workers may only read and write rows</strong> (Accepted, 2026-12-23)</summary>

**Context.** Every process connects to its service's database as the superuser that the Postgres image creates. Whoever got a statement of their own past the API, or stole a worker's credentials, could then drop a table, lift the constraint that prevents double booking (ADR-0007), read the server's files and run programs on it. The processes that serve requests and run jobs never need any of that; only the migrations change the schema.

**Options considered.**

1. *One superuser for everything,* relying on bound parameters alone. Nothing to set up, but one mistake costs the whole server.
2. *One role for each service, which owns its tables.* It closes the server's files and programs, but the API could still drop a table or a constraint.
3. *Two roles for each service:* an owner for the migrations, and an app role for the API and the workers, which may read and write rows.
4. *A role for each process, with rights to each table.* The tightest, but every migration would have to grant each role its rights, and the API and the worker of a service use much the same tables.

**Decision.** Option 3. `deploy/postgres/roles.sql` makes `<database>_owner` and `<database>_app`; the Postgres image runs it when it sets up an empty server, with the passwords in its environment, and an unset one fails the setup. The owner owns the database, so it can create tables and install `btree_gist`, a trusted extension, without being a superuser. Default privileges give the app role `SELECT`, `INSERT`, `UPDATE` and `DELETE` on every table the owner creates, so a migration never grants anything. The app role can create nothing in the database, not even a temporary table or a large object, and cannot truncate. Every service's tests, and the failure-injection suite, run the migrations as the owner and the services as the app role. Local Compose goes on connecting as the superuser: the image makes the roles only on an empty server, so switching would lock every existing local database out until someone made its roles by hand.

**Consequences.** A statement that needs more than row rights is refused in the tests, before it can be on staging. A migration must run as the owner: the app role would have no rights to a table that another role made, which fails closed. A `serial` key would need a grant on its sequence, but every table's key is a UUID or a natural one (ADR-0003). The roles are made once, so changing a password later means an `ALTER ROLE` by hand. A stolen app credential can still read, change and delete every row, `alembic_version` included. Postgres also lets every role change its own password and settings, and give up its rights to tables not made yet, so the thief could lock the service out until the superuser repaired the role. The API and the worker of a service share the role.

</details>

<details>
<summary><strong>ADR-0023: Each image is built once, on main, and published by digest with proof of its origin</strong> (Accepted, 2026-12-23; amended 2026-12-23)</summary>

**Context.** Phase 7 deploys Holdfast to a virtual machine. What runs there must be what CI passed, with no way to swap it on the way, and what it holds must be known, so that a vulnerability disclosed later can be traced to it. Until now CI built the images only to prove that they build, and threw them away.

**Options considered.**

1. *Build on the machine, from a checkout.* No registry to use, but the machine needs the sources and the memory to build, every environment gets an image of its own, and nothing ties one to a commit that passed.
2. *Publish by tag, such as `latest`.* Simple, but a tag can move, so a deploy cannot tell what it got.
3. *Publish each image once and name it by its digest,* with its SBOM, its provenance and a signed statement of its origin.

**Decision.** Option 3. Once a commit on `main` passes the checks and the audit, CI builds the three images with BuildKit, which attaches their SBOM and provenance, and pushes them to the GitHub Container Registry, which needs no secret but the workflow's own token. GitHub's attestation then signs, through Sigstore, that this workflow built that digest from that commit; the certificate lasts minutes, so there is no signing key to keep. Grype scans the published image in a job of its own that holds no token able to publish or sign, so a compromised scanner could not pass an image of its own off as Holdfast's, and fails on any vulnerability of high or critical severity that has a fix. The images Compose runs beside Holdfast's own are pinned by digest too, and the test suites read the ones they start from `compose.yaml`, so an update to one is tested before it is merged.

**Consequences.** Anyone can check where an image came from and what it holds. The signature proves its origin, not that it is harmless. The tests run the code, not the image: both come from the same commit and lock, but CI's Python can be another patch release than the image's. *Amended 2026-12-23:* only the rehearsal of the staging deploy starts images, and those are the pull request's, built from the same sources as the ones published after its merge (ADR-0024). An image is published before it is scanned, so whatever deploys one must wait for its scan. Building a commit again gives another digest, since the provenance records when it was built. The statement needs a public repository on GitHub's free plan, and the images hold nothing the repository does not show. BuildKit's image and the SBOM generator's are pinned by digest in the workflow, where Dependabot does not look, so they move by hand.

</details>

<details>
<summary><strong>ADR-0024: CI names a commit of main and its images, and the staging server fetches and starts them itself</strong> (Accepted, 2026-12-23; amended 2026-12-25)</summary>

**Context.** Phase 7 puts Holdfast on a server of its own, which runs the images CI published (ADR-0023) with the configuration in this repository. The repository and its CI logs are public. One person runs the server, so it must look after itself, and the key that deploys to it lies in GitHub, where a mistake in a workflow could give it away.

**Options considered.**

1. *A managed platform, or Kubernetes.* It would take over TLS, restarts and updates, but staging would then run something other than the Compose file that development and the tests share.
2. *CI copies the files over and runs Compose through SSH.* The usual way, and simple. But whoever may start containers can do all that root can, so its key would open the whole server.
3. *The server watches the registry and updates itself.* No key at all, but it would also start an image whose scan failed, or one that needs a newer configuration than it has, and CI would never hear how a deploy went.
4. *CI names a commit and three digests, and the server does the rest.*

**Decision.** Option 4, on one virtual machine. The deploy key can run one script, which the server's setup put there. It takes a commit and three digests and nothing else, fetches `main` from GitHub, refuses a commit that is not on it, and starts that commit's configuration with images of Holdfast's own packages. The server makes its own secrets, so CI never holds any but the key. *Amended 2026-12-25:* CI also holds a token for Grafana Cloud (ADR-0025).

Compose replaces the containers whose settings changed. It notices neither a changed file that a container mounts, nor that a container it keeps has lost its name on a network it made anew, so every container carries a hash of the configuration, and a change to that replaces them all. The old version stops before the migrations run, so its code never meets a newer schema, and Caddy holds requests meanwhile. Caddy also gets and renews the certificate by itself. It offers clients HTTP/1.1 only, one request at a time on a connection, since it cannot cap connections itself: the firewall's cap on one address then holds for requests too. The firewall is an nftables table of its own that sees each packet before Docker redirects it, since a firewall such as ufw never sees the ports that containers publish.

**Consequences.** A stolen deploy key can move staging to another commit of `main` and other images of Holdfast's, and do nothing else. A deploy takes the API away for as long as it takes to stop the old version, migrate and start the new one; a request that waits for more than 30 seconds gets a `502`. A migration that fails leaves the API stopped, and a version older than the newest migration cannot start until that is undone. The images must be public, and GitHub may turn away the server, which has no account there, so it keeps trying for five minutes. The script and the firewall are not part of what is deployed, so a change to one takes a new server, or the same change by hand. The server trusts `main` whole: what a commit starts there may use Docker, and so can do all that root can. There is one server: while it restarts, for an update or a new kernel, staging is away for about a minute.

</details>

<details>
<summary><strong>ADR-0025: Staging's logs leave through the server's journal, without what could quote a secret, and all its alerts come from them</strong> (Accepted, 2026-12-25)</summary>

**Context.** The security walk found that staging's logs would live and die with the server, and that nobody would hear of a failing refund or a stolen token (A09). One small server runs all of Holdfast, one person runs the server, and staging should cost its rent and no more. The lines can hold private data: an exception quotes what it failed on, up to a whole row with an email address and a password's hash, and the address of a request can hold a verification link's token.

**Options considered.**

1. *Loki and Grafana on the server itself.* Nothing leaves it, but they would take a good part of its memory, fall silent together with what they watch, and lie open to whoever breaks in.
2. *Grafana Cloud, with a collector that reads the containers' logs from Docker's socket.* The usual way, and the collector finds each container by itself. But whoever can reach the socket controls the server, even through a read-only mount, and a proxy that lets only reads through still shows the environment of every container, secrets included.
3. *Grafana Cloud, with a log driver that sends to the collector, such as Docker's syslog or fluentd.* No socket, but by default no container starts while the collector is away. With `fluentd-async` one does, and its lines then wait in Docker's memory alone, not on disk.
4. *Grafana Cloud, through the server's journal.* Docker writes to it with a driver of its own, and a collector needs only to read its files.

**Decision.** Option 4. The API, the workers, the migrations and the proxy log to the journal, and Grafana Alloy sends their lines on to Loki in Grafana Cloud. It runs as contained as everything else, as a user who may read the journal and write nothing but how far it has read. The databases, RabbitMQ and the others keep Docker's own log files, so which services' lines leave is a list in `compose.staging.yaml`, not a filter that could let one slip.

Alloy takes out what could quote a secret or an email address before it sends a line: the text of every exception, the messages of libraries, the proxy's errors about a single request or handshake, every query string, whatever follows an encoded character in a path, and every line that is not JSON, as when a process crashes. It does so whatever they hold, rather than looking for email addresses and tokens, which would let through the first one written in a way nobody thought of.

The alerts are rules on those lines, in Loki's own format. CI starts a Loki that evaluates them and breaks a rehearsed staging in the ways they are for, and a deploy hands Grafana Cloud the same file, which Grafana turns into alerts of its own. There are no metrics beside the logs: whatever is worth an email already writes a line, but for a worker that stops in silence (A09). The proxy's health check asks for `/health` as a client would, every 30 seconds, and the API's line about it serves as staging's pulse. When the pulse stops, an alert fires, whether the server, the proxy, the API, its database, Alloy or its token is to blame.

**Consequences.** A line that has left cannot be changed or deleted by whoever breaks into the server. Clients' addresses and users' ids do leave, and stay at Grafana Cloud for 14 days. An alert names a service and says what to look for, but an exception must be read on the server. A worker without RabbitMQ or its database logs an error every few seconds, as at every restart of the server, so those errors count only once they have gone on for 5 minutes. A restart can still send an email: if a worker is up before its database, its daily chores fail, and wait until the next day; and if someone logs in just as Redis stops, that login cannot be counted. While Grafana Cloud is away, Alloy keeps trying and reads no further, so lines wait in the journal, for up to a week. Those it holds are lost to Grafana if it restarts meanwhile, and so is whatever it sends with a token that Grafana Cloud refuses, though the server keeps them all. An alert depends on the words of a line, so a change to them can silence it. The drill in CI finds that out, but of the jobs that move money it fails only a charge. A client that floods staging with requests can use up what Grafana Cloud takes for free, and what the journal keeps (A09). The pulse is taken on the server, so it goes on if the internet cannot reach staging, because of its name or a firewall. Staging needs a Linux host with a journal, so Docker Desktop can no longer start it. CI also holds a token that can read the lines at Grafana Cloud and change what Grafana shows and alerts on, though nothing on the server. And Grafana Cloud's free tier pauses a Grafana that nobody opens, and does not say whether its alerts go on meanwhile, so that needs trying (Staging, under Delivery). A deploy wakes such a Grafana to hand it the alerts, and warns if only a person can.

</details>

## License

[MIT](LICENSE) © 2026 Francis Remoshan
