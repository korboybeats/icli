#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
python3 - "$work" <<'PY'
from pathlib import Path
import sys
work = Path(sys.argv[1])
status = Path('Sources/IcliKit/Status.swift').read_text()
lease = status[status.index('public enum Lease {'):status.index('/// Whether the lease indicator in SpringBoard')]
lease = lease.replace('"/var/mobile/Library/Caches/com.korboy.icli/lease.json"', 'testLeasePath')
lease = lease.replace('"/var/mobile/Library/Preferences/com.korboy.icli.lease.json"', 'testSettingsPath')
lease = lease.replace('"com.korboy.icli.lease-changed"', 'testNotification')
fixture = Path('Tests/LeaseHolder/main.swift').read_text().replace('// PRODUCTION LEASE', lease)
(work / 'main.swift').write_text(fixture)
PY
"${SWIFTC:-swiftc}" "$work/main.swift" -o "$work/lease-holder-tests"
ICLI_LEASE_TEST_DIR="$work/lease" "$work/lease-holder-tests"
