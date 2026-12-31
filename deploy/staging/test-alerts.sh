#!/usr/bin/env bash
# Tests the alerts in deploy/grafana/alerts.yaml. It causes every failure that they cover, and
# succeeds only if exactly the expected alerts fire and no email address or token has left the
# server. Two alerts take minutes to fire, so it only checks that they would fire.
#
# CI runs this after rehearsing a deployment, with a local Loki that receives the lines from Alloy
# and evaluates the alerts, and with one account that is still to be verified. It leaves staging
# broken.
set -Eeuo pipefail
trap 'echo "Failed at line $LINENO: $BASH_COMMAND" >&2' ERR
cd "$(dirname "$0")/../.."
source .env

# api <path> <body>: sends a request to the API, as the account once $token is set.
token=
api() {
  curl --insecure --fail --no-progress-meter --header "Authorization: Bearer $token" --json "$2" \
    "https://$HOST$1"
}

# loki <path> [<curl option>...]: queries Loki's HTTP API.
loki() {
  curl --fail --no-progress-meter --get "http://127.0.0.1:3100$1" "${@:2}"
}

# lines <query>: prints the matching log lines.
lines() {
  loki /loki/api/v1/query_range --data-urlencode "query=$1" |
    jq --raw-output '.data.result[].values[][1]'
}

# expect <state> [<alert>:<service>...]: waits until exactly these alerts are in that state.
expect() {
  for _ in {1..60}; do
    alerts=$(loki /prometheus/api/v1/rules | jq --raw-output --arg state "$1" \
      '[.data.groups[].rules[].alerts[]? | select(.state == $state).labels
        | "\(.alertname):\(.service_name)"] | sort | join(" ")')
    if [[ $alerts == "${*:2}" ]]; then return; fi
    sleep 2
  done
  echo "Alerts $1: $alerts. Expected: ${*:2}" >&2
  exit 1
}

# A deployment raises no alerts, and StagingDown ends once a successful /health request is logged.
expect firing

# StagingDown takes 5 minutes to fire, so evaluate it for a moment 10 minutes from now, as if no
# more lines arrived.
staging_down=$(loki /prometheus/api/v1/rules |
  jq --raw-output '.data.groups[].rules[] | select(.name == "StagingDown").query')
loki /loki/api/v1/query --data-urlencode "query=$staging_down" \
  --data-urlencode "time=$(date --date '10 minutes' +%s)" | jq --exit-status '.data.result != []'

# WorkerDisconnected takes 7 minutes to fire, so pending is enough. The errors that the workers log
# in the meantime must not raise ErrorLogged.
docker compose restart rabbitmq notifications-database
expect pending WorkerDisconnected:{bookings,notifications,payments}-worker

# Verify the account.
email=$(curl --fail --no-progress-meter http://10.213.1.201:8025/api/v1/message/latest)
link=$(jq --raw-output .Text <<< "$email" | grep --only-matching 'https://\S*')
curl --insecure --fail --no-progress-meter "$link"
# With another character for the question mark, the API responds with 404 but still logs the token.
for mark in %3F ';'; do
  curl --insecure --no-progress-meter "${link/\?/$mark}"
done

# RefreshTokenReused: send the same token twice. That ends the sign-in, so log in again.
credentials='{"email": "booker@example.com", "password": "rehearsal-password"}'
used=$(api /auth/login "$credentials" | jq '{refresh_token}')
api /auth/refresh "$used"
api /auth/refresh "$used" || true
token=$(api /auth/login "$credentials" | jq --raw-output .access_token)

# PaymentJobFailed: the provider's first response for this card takes longer than the payments
# worker's timeout.
organisation=/organisations/$(api /organisations \
  '{"name": "Acme", "slug": "acme", "currency": "EUR"}' | jq --raw-output .id)
day=$(date --utc --date tomorrow +%F)
weekday=$(LC_ALL=C date --utc --date tomorrow +%A)
location=$(api "$organisation/locations" "{
  \"name\": \"Central\", \"address\": \"Damrak 1, Amsterdam\", \"timezone\": \"UTC\",
  \"opening_hours\": {\"${weekday,,}\": {\"opens_at\": \"08:00\", \"closes_at\": \"18:00\"}}
}" | jq --raw-output .id)
room=$(api "$organisation/locations/$location/resources" \
  '{"name": "Room 1", "kind": "meeting_room", "capacity": 6, "hourly_price": 2000}' |
  jq --raw-output .id)
booking=$(api "$organisation/resources/$room/bookings" \
  "{\"start\": \"${day}T09:00:00Z\", \"end\": \"${day}T10:00:00Z\"}" | jq --raw-output .id)
api "$organisation/bookings/$booking/pay" '{"payment_method": "pm_card_slow"}'

# ErrorLogged: publish an unreadable message once RabbitMQ is back, and run a migration that fails.
# The migration's plain-text error quotes its argument, which is a token on two lines here, one of
# them resembling JSON.
curl --fail --no-progress-meter --retry 30 --retry-delay 2 --retry-all-errors \
  --user "holdfast:$RABBITMQ_HOLDFAST_PASSWORD" \
  http://10.213.1.202:15672/api/exchanges/%2F/amq.default/publish \
  --json '{"routing_key": "payments", "payload": "?", "payload_encoding": "string", "properties": {}}'
docker compose run --rm bookings-migrate alembic upgrade $'token=secret\n{token=secret}' || true

# AuthRefusals: 25 wrong passwords. The percent-encoded letter in the path must not hide them from
# the alert.
for _ in {1..25}; do
  api /%61uth/login '{"email": "someone@example.com", "password": "a wrong password"}' || true
done
# The proxy rejects a URI so long that the status could be cut off the API's access log line.
status=$(curl --insecure --no-progress-meter --output /dev/null --write-out '%{http_code}' \
  "https://$HOST/auth/login?$(printf '%04000d' 0)")
test "$status" = 414

# A malformed header makes the proxy log an error that quotes it, here with an email address.
curl --insecure --no-progress-meter --header 'Trailer: someone@example.com x' \
  --header 'Transfer-Encoding: chunked' --data '{}' "https://$HOST/auth/login"

# ContainerRestarting: it recognises the startup lines of the workers, uvicorn and Caddy. A worker
# ignores a stop signal while it starts, so these 5 seconds let it log its line first.
for _ in {1..3}; do
  docker compose restart --timeout 5 bookings-api caddy notifications-worker
  curl --insecure --fail --no-progress-meter --retry 10 --retry-all-errors "https://$HOST/health"
done

# RateLimiterUnavailable
docker compose stop redis
api /auth/login "$credentials" || true

expect firing AuthRefusals:bookings-api \
  ContainerRestarting:{bookings-api,caddy,notifications-worker} \
  ErrorLogged:bookings-migrate ErrorLogged:payments-worker PaymentJobFailed:payments-worker \
  RateLimiterUnavailable:bookings-api RefreshTokenReused:bookings-api

# Alloy redacted query strings, exceptions, messages of libraries and plain-text lines, so nothing
# private has reached Loki.
lines '{service_name="bookings-api"} |= `/auth/verify-email`' | grep 'verify-email?redacted HTTP'
lines '{service_name="bookings-api"} |= `/auth/verify-email`' | grep 'verify-email%redacted HTTP'
lines '{service_name="payments-worker"} |= `failed; retrying`' | grep '"exception": "redacted"'
lines '{service_name="payments-worker"} |= `aiormq.connection`' | grep '"message": "redacted"'
lines '{service_name="bookings-migrate"}' | grep '^Plain-text line redacted$'
refresh_token=$(jq --raw-output .refresh_token <<< "$used")
leaked=$(lines "{job=\"holdfast\"} |~ \`@example|token=|${link#*token=}|$token|$refresh_token\`")
test -z "$leaked"
