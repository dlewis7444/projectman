#!/usr/bin/env bash
# Sibling paa_snapshot.py is copied next to this script by deploy_paa_harness.
exec python3 "$(cd "$(dirname "$0")" && pwd)/paa_snapshot.py"
