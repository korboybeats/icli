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
fixture = Path('Tests/LeaseAcquire/main.swift').read_text().replace('// PRODUCTION LEASE', lease)
(work / 'main.swift').write_text(fixture)
PY
"${SWIFTC:-swiftc}" "$work/main.swift" -o "$work/lease-acquire-tests"
"$work/lease-acquire-tests"
