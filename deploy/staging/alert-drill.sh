#!/usr/bin/env bash
# Breaks staging in the ways its alerts are for (deploy/grafana/alerts.yaml), and fails unless each
# alert fires for the services it should and no other does, or if an email address or a token left
# the server. Two alerts take minutes to fire, so it only checks that they are about to. CI runs it
# after its rehearsal of a deploy, where a Loki of its own takes the lines Alloy sends and evaluates
# the alerts, and where one account awaits its verification. It leaves staging broken.
set -Eeuo pipefail
trap 'echo "Failed at line $LINENO: $BASH_COMMAND" >&2' ERR
cd "$(dirname "$0")/../.."
source .env

# api <path> <body>: what the API answers to the account, once it has a token.
token=
api() {
  curl --insecure --fail --no-progress-meter --header "Authorization: Bearer $token" --json "$2" \
    "https://$HOST$1"
}

# loki <path> [<parameter>...]
loki() {
  curl --fail --no-progress-meter --get "http://127.0.0.1:3100$1" "${@:2}"
}

# lines <query>: the lines Loki holds.
lines() {
  loki /loki/api/v1/query_range --data-urlencode "query=$1" |
    jq --raw-output '.data.result[].values[][1]'
}

# expect <state> [<alert>:<service>...]: waits until these are the alerts in that state.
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

# A deploy sets off none. Nor is staging silent, once a good answer from /health has arrived.
expect firing

# StagingSilent takes 5 minutes, so ask what it would say in 10, if no more lines came.
silence=$(loki /prometheus/api/v1/rules |
  jq --raw-output '.data.groups[].rules[] | select(.name == "StagingSilent").query')
loki /loki/api/v1/query --data-urlencode "query=$silence" \
  --data-urlencode "time=$(date --date '10 minutes' +%s)" | jq --exit-status '.data.result != []'

# WorkerCutOff is pending, as it would fire if this went on. The errors that the workers log
# meanwhile must not set off ErrorLogged.
docker compose restart rabbitmq notifications-database
expect pending WorkerCutOff:{bookings,notifications,payments}-worker

email=$(curl --fail --no-progress-meter http://10.213.1.201:8025/api/v1/message/latest)
link=$(jq --raw-output .Text <<< "$email" | grep --only-matching 'https://\S*')
curl --insecure --fail --no-progress-meter "$link"
# Without its question mark, the API finds nothing there, but writes the whole of it to a line.
for mark in %3F ';'; do
  curl --insecure --no-progress-meter "${link/\?/$mark}"
done

# UsedRefreshToken: the same token, twice. The second time ends the sign-in, so the account logs in
# again.
credentials='{"email": "booker@example.com", "password": "rehearsal-password"}'
used=$(api /auth/login "$credentials" | jq '{refresh_token}')
api /auth/refresh "$used"
api /auth/refresh "$used" || true
token=$(api /auth/login "$credentials" | jq --raw-output .access_token)

# MoneyJobFailed: the provider takes longer over this card, the first time, than the payments worker
# waits for it.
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

# ErrorLogged: a message that no service can read, once RabbitMQ is back, and a migration that
# fails, which quotes what it was given in plain text, here a token on two lines, one of which looks
# like JSON.
curl --fail --no-progress-meter --retry 30 --retry-delay 2 --retry-all-errors \
  --user "holdfast:$RABBITMQ_HOLDFAST_PASSWORD" \
  http://10.213.1.202:15672/api/exchanges/%2F/amq.default/publish \
  --json '{"routing_key": "payments", "payload": "?", "payload_encoding": "string", "properties": {}}'
docker compose run --rm bookings-migrate alembic upgrade $'token=secret\n{token=secret}' || true

# AuthRefusals: a guessed password, 25 times, at an address that hides the guesses by encoding a
# letter. An address so long that the API's line about it could lose its status must not get that
# far.
for _ in {1..25}; do
  api /%61uth/login '{"email": "someone@example.com", "password": "a wrong password"}' || true
done
answer=$(curl --insecure --no-progress-meter --output /dev/null --write-out '%{http_code}' \
  "https://$HOST/auth/login?$(printf '%04000d' 0)")
test "$answer" = 414

# The proxy's error about a request quotes what it could not read of it, here an email address.
curl --insecure --no-progress-meter --header 'Trailer: someone@example.com x' \
  --header 'Transfer-Encoding: chunked' --data '{}' "https://$HOST/auth/login"

# ContainerRestarting, by the words of a worker, of uvicorn and of Caddy. A worker that is stopped
# as it starts ignores that, and so has 5 seconds to say that it is running.
for _ in {1..3}; do
  docker compose restart --timeout 5 bookings-api caddy notifications-worker
  curl --insecure --fail --no-progress-meter --retry 10 --retry-all-errors "https://$HOST/health"
done

# RedisCannotCount.
docker compose stop redis
api /auth/login "$credentials" || true

expect firing AuthRefusals:bookings-api \
  ContainerRestarting:{bookings-api,caddy,notifications-worker} \
  ErrorLogged:bookings-migrate ErrorLogged:payments-worker MoneyJobFailed:payments-worker \
  RedisCannotCount:bookings-api UsedRefreshToken:bookings-api

# What is private stayed on the server: what a request asked for, encoded or not, an exception, the
# message of a library and a line in plain text.
lines '{service_name="bookings-api"} |= `/auth/verify-email`' | grep 'verify-email?redacted HTTP'
lines '{service_name="bookings-api"} |= `/auth/verify-email`' | grep 'verify-email%redacted HTTP'
lines '{service_name="payments-worker"} |= `failed; retrying`' | grep '"exception": "on the server"'
lines '{service_name="payments-worker"} |= `aiormq.connection`' | grep '"message": "on the server"'
lines '{service_name="bookings-migrate"}' | grep '^A line in plain text, on the server$'
refresh_token=$(jq --raw-output .refresh_token <<< "$used")
private=$(lines "{job=\"holdfast\"} |~ \`@example|token=|${link#*token=}|$token|$refresh_token\`")
test -z "$private"
