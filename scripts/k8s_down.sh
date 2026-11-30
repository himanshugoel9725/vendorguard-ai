#!/usr/bin/env bash
# Delete the local demo cluster (everything in it, including the generated API key).
set -euo pipefail
kind delete cluster --name "${CLUSTER:-vendorguard}"
