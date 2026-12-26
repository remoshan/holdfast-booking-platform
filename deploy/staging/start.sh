#!/usr/bin/env bash
# Starts staging, or moves it, on this checkout's configuration and the images named:
#
#   bash deploy/staging/start.sh <bookings image> <notifications image> <payments image>
#
# .env, at the root of the checkout, holds what compose.staging.yaml takes, so that plain
# `docker compose` commands work there too. HOST, the name clients reach staging by, must already
# be in it. Each secret but Grafana Cloud's token gets a random value the first time and keeps it.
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

# The committed definitions, with each user's password replaced. RabbitMQ reads the file as a user
# of its own, so only the folders above it can keep it from the server's other users.
set -o allexport
source .env
jq '.users[] |= (.password = (env["RABBITMQ_\(.name | ascii_upcase)_PASSWORD"] // error("no password for \(.name)")))' \
  deploy/rabbitmq/definitions.json > deploy/rabbitmq/definitions.staging.json
configuration=$(cat compose.staging.yaml deploy/{caddy,rabbitmq,alloy}/* | sha256sum)
echo "CONFIGURATION=${configuration:0:12}" >> .env

docker compose up --detach --remove-orphans --quiet-pull
