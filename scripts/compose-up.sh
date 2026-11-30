#!/bin/bash
# Start (or recreate) the ride-optimizer container with the limits that
# podman-compose 1.5 can't express in docker-compose.yml (#690):
#
#   --memory-swap   mem_limit + 256MB: caps the swap the container may use.
#                   podman's default is 2x mem_limit, i.e. another 1.5G,
#                   which let the worker fill the Pi's whole 1GB swap.
#                   (podman-compose ignores compose's memswap_limit.)
#   --stop-timeout  30s, above gunicorn's 20s graceful_timeout, so a
#                   restart doesn't end in SIGKILL. (podman-compose only uses
#                   stop_grace_period for `down`, not for the container.)
#
# Used by deploy/ride-optimizer.service and scripts/pi-auto-update.sh.
# Extra arguments go to `podman-compose up -d`, e.g. --force-recreate.
#
# Check:  podman inspect ride-optimizer --format \
#           '{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.HostConfig.CpuShares}} {{.Config.StopTimeout}}'
#         -> 1610612736 1879048192 512 30

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

MEMORY_SWAP="${RIDE_OPTIMIZER_MEMORY_SWAP:-1792m}"
STOP_TIMEOUT="${RIDE_OPTIMIZER_STOP_TIMEOUT:-30}"

exec podman-compose \
    --podman-run-args="--memory-swap=${MEMORY_SWAP} --stop-timeout=${STOP_TIMEOUT}" \
    up -d "$@"
