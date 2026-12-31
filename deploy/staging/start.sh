#!/usr/bin/env bash
# Starts or updates staging with this checkout's configuration and the given images:
#
#   bash deploy/staging/start.sh <bookings image> <notifications image> <payments image>
#
# Settings and secrets are kept in .env at the root of the checkout, so that plain `docker compose`
# commands work there too. HOST, the public host name, must already be set. The secrets are
# generated on the first run and kept, except for Grafana Cloud's token, which is added by hand.
set -euo pipefail
cd "$(dirname "$0")/../.."

chmod 600 .env
for secret in {BOOKINGS,NOTIFICATIONS,PAYMENTS}_{SUPERUSER,OWNER,APP}_PASSWORD \
  RABBITMQ_{HOLDFAST,BOOKINGS,NOTIFICATIONS,PAYMENTS}_PASSWORD RABBITMQ_ERLANG_COOKIE \
  REDIS_PASSWORD JWT_SECRET; do
  grep --quiet "^$secret=" .env || echo "$secret=$(openssl rand -hex 32)" >> .env
done

sed --in-place '/^COMPOSE_FILE=/d; /_IMAGE=/d; /^CONFIGURATION=/d' .env
cat >> .env << EOF
COMPOSE_FILE=compose.yaml:compose.staging.yaml
BOOKINGS_IMAGE=$1
NOTIFICATIONS_IMAGE=$2
PAYMENTS_IMAGE=$3
EOF

# Copy the committed definitions with the real passwords. RabbitMQ runs as another user and must be
# able to read the copy, so only the permissions of its parent folders protect it.
set -o allexport
source .env
jq '.users[] |= (.password = (env["RABBITMQ_\(.name | ascii_upcase)_PASSWORD"] // error("no password for \(.name)")))' \
  deploy/rabbitmq/definitions.json > deploy/rabbitmq/definitions.staging.json
configuration=$(cat compose.staging.yaml deploy/{caddy,rabbitmq,alloy}/* | sha256sum)
echo "CONFIGURATION=${configuration:0:12}" >> .env

docker compose up --detach --remove-orphans --quiet-pull
