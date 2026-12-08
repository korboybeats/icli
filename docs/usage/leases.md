# Concurrent work and interaction leases

A lease coordinates automated interaction and shared device state. Commands
with terminal input always run, including when output is redirected. You can
use `icli cc set silent on` directly in your phone's terminal while an agent
holds a lease.

For piped input, scripts or SSH without a terminal, use the global override:

```sh
icli --ignore-lease cc set silent on
```

The override applies to the whole command, including batch/session steps,
probe API calls and Flex requests. A flag on one batch/session step affects
only that step, including when parsing or execution fails. Terminal input is
detected before a session redirects its input internally. Bypassed commands
do not acquire, renew, release or take over the current lease. Device-lock,
permission and destructive-action checks still apply. The override allows
commands to interrupt a runner's test.

Without terminal input or `--ignore-lease`, guarded commands without the
holder's `ICLI_LEASE` token fail with exit 75 and `error: leased`.
Background commands run without a token and never renew, acquire or release
the lease, even when called with the holder's token. Guarded holder commands
renew it; for a run that only observes the phone, send heartbeats (below).
The lease lapses after its idle time without renewal.

## A lease lives only while its holder uses the phone

Bind the lease to the process that drives the phone, so it ends the moment
that process ends, however it ends:

- `icli lease hold --owner <name>` holds the lease while it runs and its standard
  input stays open. It prints the lease (with `token`) as one JSON line. Every
  line it reads is a heartbeat. End of input releases it and prints
  `{"held":false,"released":true,...}`; a lease it loses (lapsed, released or taken
  over) prints `{"lost":true,...}` and exits 75. Run it as the command of its own
  ssh session from a host script: when the script ends, is killed or its
  connection drops, the session's input closes and the lease is released.

  ```python
  hold = subprocess.Popen(['ssh-to-phone', 'icli lease hold --owner myapp-build'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
  token = json.loads(hold.stdout.readline())['token']   # exit 75 and no token: held by another
  ...                                                  # ICLI_LEASE=<token> icli ...; hold.stdin.write('\n') as a heartbeat
  hold.stdin.close(); hold.wait()                      # release
  ```

- `icli lease acquire --owner <name> --pid <pid>` binds the lease to a running
  process, typically the shell that runs the commands: in a persistent ssh
  shell, `icli lease acquire --owner myapp-build --pid $`. The lease ends when that
  shell exits, which it does when its ssh connection drops.

A bound lease whose process is gone reads as free at once. The lease watchdog,
`icli lease watchdog`, which launchd starts (job `com.korboy.icli.lease-watchdog`,
written to `<jbroot>/var/lib/icli/lease-watchdog.plist` on first use) whenever a lease
is taken and none runs, removes such a lease within half a second, removes a
lease that lapsed, and posts lease-changed each time, so runners waiting for
that notification wake at once. It looks at the lease file and the holder
twice a second and exits 15 seconds after the last lease is gone. A `lease hold` that is killed is
freed the same way.

## Idle limit and heartbeats

Every lease, bound or not, lapses after its idle seconds without a guarded
command or heartbeat carrying its token. The limits come from
`/var/mobile/Library/Preferences/com.korboy.icli.lease.json`, read on every use:

```json
{"idle_seconds": 600, "max_idle_seconds": 86400}
```

`idle_seconds` is the limit of a lease taken without `--ttl`. A larger `--ttl` than
`max_idle_seconds` is cut to it (the reply says `ttl_clamped: true` and the
`idle_seconds` it got); `--ttl` outside 1–86400 is still refused. Lowering
`max_idle_seconds` also shortens leases already held. Without the file the
values above apply. `ICLI_LEASE_SETTINGS=<path>` names another file for the
leases one command takes, for tests: it can only lower their limits, and
whether any lease has lapsed is always decided by the real file.

A run that watches the phone without guarded commands keeps its lease with
heartbeats: a line sent to `lease hold` (costs nothing on the phone) or
`icli lease touch --token <token>` (or with `ICLI_LEASE` set). Send one well
inside the idle limit. Heartbeats do not post lease-changed, since nothing a
waiting runner watches changed; `lease touch` exits 75 when the lease is gone or
another runner holds it.

## What holds the lease

`icli lease status` (and every `leased` refusal) shows, besides `owner`,
`seconds_left`, `idle_seconds` and `mine`: `seconds_idle` (since the last
command or heartbeat with the token), `max_idle_seconds`, `bound`, and for a bound
lease `holder_pid`, `holder_alive` and `holder_process` (its name).

| Runs alongside a lease | Automated commands requiring its token or the override |
| --- | --- |
| All `fs` operations; logs and crash reports | Touch, typing, buttons, navigation, clipboard and accessibility UI queries |
| App lists, search, running/frontmost, info, handlers, schemes, binary/data paths, network/permission reads | App launch, stop, reset, install/uninstall, registration, permissions/network changes and URLs |
| Package info, extraction, status, comparison, lists, repos/add-repo and tweaks | Package install/removal, SpringBoard changes and account changes |
| Device info/jetsam, boot-logo rendering, settings getters, network/IORegistry reads | Settings changes, lock/unlock, reboot and simulated location operations |
| Service lists/status/print/dump/paths/getenv; preference reads; notify get; packet capture | Service/environment mutations, preference writes/deletes and notify post |
| Screen info, screenshots (including `--stdout`), OCR, recording and screenshot waits | `screen describe` (uses accessibility), arbitrary `probe` scripts, `flex` operations and full self-tests |
| Keychain list/database metadata and SSL killswitch status; passcode status | Keychain value retrieval/mutations and passcode changes |

Batch and session apply each command's own policy. A background batch starts
without the token; a guarded step still fails with 75 before doing its work.
New commands require the lease unless explicitly marked as background in
source. Background failures do not collect screenshot/accessibility failure
artifacts, so unrelated file work cannot trigger UI inspection. Device-lock
checks, file permissions and `--force` requirements are unchanged. File work
can still conflict when tasks edit the same files; the lease is not a file lock.

Parallel sessions ([Hidden App Sessions](parallel.md)) are authorized by their
own tokens instead: `icli parallel` and commands given `--parallel` run without
the lease and never acquire, renew or release it, and runners in different
sessions do not block each other or the lease holder.

`lease`, `status` and the owner indicator remain available to other runners.
The indicator label passes touches through and is omitted from icli captures.
