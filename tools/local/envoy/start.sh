#!/bin/sh
set -eu
sed "s|@WEB_URL@|${WEB_URL%/}|" /etc/frikkinwave/envoy.yaml > /tmp/envoy.yaml
exec envoy --config-path /tmp/envoy.yaml --log-level warning
