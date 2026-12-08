import Foundation
import Darwin
import notify

// The lease, its holder modes and its watchdog below are extracted verbatim from
// production, with only the lease file, the settings file and the lease-changed
// notification redirected to this fixture. Holders and the watchdog are this
// binary again; the watchdog starts with the arguments launchd gives it.
let environment = ProcessInfo.processInfo.environment
let directory = URL(fileURLWithPath: environment["ICLI_LEASE_TEST_DIR"] ?? FileManager.default.temporaryDirectory
    .appendingPathComponent(UUID().uuidString).path)
let testLeasePath = directory.appendingPathComponent("lease.json").path
let testSettingsPath = directory.appendingPathComponent("settings.json").path
let testNotification = environment["ICLI_LEASE_TEST_NOTIFICATION"] ?? "com.korboy.icli.test.\(UUID().uuidString)"
func icli_notify_post(_ name: String, _ hasState: Bool, _ state: UInt64, _ delivered: inout Bool) -> Bool {
    delivered = notify_post(name) == NOTIFY_STATUS_OK
    return delivered
}
enum IcliError: Error { case locked; case failed(String); case commandFailed([String: Any]) }
// PRODUCTION LEASE

func line(_ value: [String: Any]) {
    let data = (try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])) ?? Data()
    try? FileHandle.standardOutput.write(contentsOf: data + Data("\n".utf8))
}
func exitStatus(_ body: () throws -> Any) -> Int32 {
    do { _ = try body(); return 0 }
    catch IcliError.commandFailed(let payload) { return Int32(payload["status"] as? Int ?? 1) }
    catch { return 1 }
}

let arguments = CommandLine.arguments
/// launchd's part in production: start the watchdog, detached from this process.
func launchWatchdog() {
    var attributes: posix_spawnattr_t?
    posix_spawnattr_init(&attributes)
    posix_spawnattr_setflags(&attributes, Int16(POSIX_SPAWN_SETSID | POSIX_SPAWN_CLOEXEC_DEFAULT))
    var actions: posix_spawn_file_actions_t?
    posix_spawn_file_actions_init(&actions)
    for fd: Int32 in 0 ... 2 { posix_spawn_file_actions_addopen(&actions, fd, "/dev/null", fd == 0 ? O_RDONLY : O_WRONLY, 0) }
    let args = [arguments[0], "lease", "watchdog"]
    let argv: [UnsafeMutablePointer<CChar>?] = args.map { strdup($0) } + [nil]
    let env: [UnsafeMutablePointer<CChar>?] = ProcessInfo.processInfo.environment.filter { $0.key != "ICLI_LEASE" }
        .map { strdup("\($0.key)=\($0.value)") } + [nil]
    var pid: pid_t = 0
    _ = posix_spawn(&pid, args[0], &actions, &attributes, argv, env)
    posix_spawn_file_actions_destroy(&actions)
    posix_spawnattr_destroy(&attributes)
    argv.forEach { free($0) }
    env.forEach { free($0) }
}
Lease.watchdogLauncher = launchWatchdog
Lease.watchdogLinger = 1
switch arguments.count > 1 ? arguments[1] : "" {
case "lease" where arguments.count == 3 && arguments[2] == "watchdog":
    Lease.watch()
    exit(0)
case "hold":
    exit(exitStatus { exit(try holdLease(owner: arguments[2], seconds: nil, force: false, print: line)) })
default:
    break
}

var failures: [String] = []
func check(_ condition: Bool, _ message: String) {
    if !condition { failures.append(message); print("FAIL \(message)") }
}
func settings(idle: Double, max: Double) {
    try! JSONSerialization.data(withJSONObject: ["idle_seconds": idle, "max_idle_seconds": max])
        .write(to: URL(fileURLWithPath: testSettingsPath))
}
/// Seconds until the condition held, polling every 10 ms; nil after the timeout.
func within(_ timeout: Double, _ condition: () -> Bool) -> Double? {
    let start = Date()
    while Date().timeIntervalSince(start) < timeout {
        if condition() { return Date().timeIntervalSince(start) }
        usleep(10000)
    }
    return condition() ? Date().timeIntervalSince(start) : nil
}
var noteToken: Int32 = 0
precondition(notify_register_check(testNotification, &noteToken) == NOTIFY_STATUS_OK)
/// Whether lease-changed was posted since the last call.
func posted() -> Bool {
    var changed: Int32 = 0
    notify_check(noteToken, &changed)
    return changed != 0
}
func leaseFileGone() -> Bool { !FileManager.default.fileExists(atPath: Lease.path) }
func fmt(_ value: Double?) -> String { value.map { String(format: "%.2f s", $0) } ?? "never" }

struct Child {
    var pid: pid_t
    var input: Int32
    var output: Int32
}
func start(_ args: [String]) -> Child {
    var inPipe: [Int32] = [0, 0], outPipe: [Int32] = [0, 0]
    precondition(pipe(&inPipe) == 0 && pipe(&outPipe) == 0)
    var attributes: posix_spawnattr_t?
    posix_spawnattr_init(&attributes)
    posix_spawnattr_setflags(&attributes, Int16(POSIX_SPAWN_CLOEXEC_DEFAULT))
    defer { posix_spawnattr_destroy(&attributes) }
    var actions: posix_spawn_file_actions_t?
    posix_spawn_file_actions_init(&actions)
    posix_spawn_file_actions_adddup2(&actions, inPipe[0], 0)
    posix_spawn_file_actions_adddup2(&actions, outPipe[1], 1)
    posix_spawn_file_actions_adddup2(&actions, 2, 2)
    let argv: [UnsafeMutablePointer<CChar>?] = args.map { strdup($0) } + [nil]
    let env: [UnsafeMutablePointer<CChar>?] = ProcessInfo.processInfo.environment.map { strdup("\($0.key)=\($0.value)") } + [nil]
    var pid: pid_t = 0
    let status = posix_spawn(&pid, args[0], &actions, &attributes, argv, env)
    posix_spawn_file_actions_destroy(&actions)
    argv.forEach { free($0) }
    env.forEach { free($0) }
    precondition(status == 0, "spawn \(args[0]): \(status)")
    close(inPipe[0])
    close(outPipe[1])
    return Child(pid: pid, input: inPipe[1], output: outPipe[0])
}
/// One JSON line the child printed, waiting at most timeout seconds.
func readLine(_ child: Child, _ timeout: Double = 15) -> [String: Any]? {
    var bytes: [UInt8] = []
    let end = Date().addingTimeInterval(timeout)
    while Date() < end {
        var fds = pollfd(fd: child.output, events: Int16(POLLIN), revents: 0)
        guard poll(&fds, 1, 100) > 0 else { continue }
        var byte: UInt8 = 0
        guard read(child.output, &byte, 1) == 1 else { return nil }
        if byte == UInt8(ascii: "\n") {
            return try? JSONSerialization.jsonObject(with: Data(bytes)) as? [String: Any]
        }
        bytes.append(byte)
    }
    return nil
}
func reap(_ pid: pid_t, _ timeout: Double = 10) -> Int32? {
    var status: Int32 = 0
    var result: Int32? = nil
    _ = within(timeout) {
        if waitpid(pid, &status, WNOHANG) == pid {
            result = status & 0x7F == 0 ? (status >> 8) & 0xFF : 128 + (status & 0x7F)
            return true
        }
        return false
    }
    return result
}
func token(of lease: [String: Any]?) -> String? { lease?["token"] as? String }

try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
setenv("ICLI_LEASE_TEST_DIR", directory.path, 1)
setenv("ICLI_LEASE_TEST_NOTIFICATION", testNotification, 1)
setenv("ICLI_LEASE_SETTINGS", testSettingsPath, 1)
unsetenv("ICLI_LEASE")
let me = arguments[0]
var times: [String] = []

// c. --ttl above the settings' maximum is cut to it, and says so; without --ttl
// the settings' idle time applies; beyond 86400 is still refused.
settings(idle: 2, max: 4)
let clamped = try acquireLease(owner: "clamp", seconds: 100, force: false)
check(clamped["idle_seconds"] as? Double == 4 && clamped["ttl_clamped"] as? Bool == true
    && clamped["max_idle_seconds"] as? Double == 4, "ttl 100 not cut to max 4: \(clamped)")
check(Lease.stored()?["idle_seconds"] as? Double == 4, "stored idle is not the maximum")
check((clamped["expires_at"] as? Double ?? 0) - (clamped["last_used_at"] as? Double ?? 0) <= 4.001, "expiry beyond the maximum")
Lease.release(token: token(of: clamped)!)
let defaulted = try acquireLease(owner: "default", seconds: nil, force: false)
check(defaulted["idle_seconds"] as? Double == 2 && defaulted["ttl_clamped"] as? Bool == false, "default idle is not the setting's 2: \(defaulted)")
Lease.release(token: token(of: defaulted)!)
check(exitStatus { try acquireLease(owner: "huge", seconds: 90000, force: false) } == 1, "ttl above 86400 accepted")
// A lease taken under a higher maximum lapses by a lowered one.
settings(idle: 100, max: 100)
let early = try acquireLease(owner: "lowered", seconds: 50, force: false)
settings(idle: 2, max: 2)
check(Lease.describe(Lease.stored()!)["idle_seconds"] as? Double == 2, "lowered maximum not shown")
let loweredLapse = within(4) { Lease.current() == nil }
check(loweredLapse != nil, "lease taken with 50 s did not lapse by the lowered maximum of 2 s")
Lease.release(token: token(of: early)!)
times.append("lowered maximum 2 s: lapsed after \(fmt(loweredLapse))")
// ICLI_LEASE_SETTINGS only lowers this process's own lease; it can neither
// raise the maximum nor make another runner's lease look lapsed.
settings(idle: 30, max: 60)
let lowerPath = directory.appendingPathComponent("lower.json").path
try JSONSerialization.data(withJSONObject: ["idle_seconds": 1000, "max_idle_seconds": 1000]).write(to: URL(fileURLWithPath: lowerPath))
setenv("ICLI_LEASE_SETTINGS", lowerPath, 1)
let raised = try acquireLease(owner: "raised", seconds: 500, force: false)
check(raised["idle_seconds"] as? Double == 60 && raised["ttl_clamped"] as? Bool == true, "ICLI_LEASE_SETTINGS raised the maximum: \(raised)")
Lease.release(token: token(of: raised)!)
unsetenv("ICLI_LEASE_SETTINGS")
let others = try acquireLease(owner: "others", seconds: nil, force: false)
try JSONSerialization.data(withJSONObject: ["idle_seconds": 1, "max_idle_seconds": 1]).write(to: URL(fileURLWithPath: lowerPath))
setenv("ICLI_LEASE_SETTINGS", lowerPath, 1)
usleep(1_500_000)
check(Lease.current()?["owner"] as? String == "others", "a lower ICLI_LEASE_SETTINGS made another runner's lease lapse")
check(exitStatus { try acquireLease(owner: "thief", seconds: nil, force: false) } == 75, "a lower ICLI_LEASE_SETTINGS took another runner's lease")
let own = try? acquireLease(owner: "x", seconds: nil, force: true)
check(own?["idle_seconds"] as? Double == 1, "ICLI_LEASE_SETTINGS did not lower this process's own lease")
_ = others
Lease.release(token: token(of: own)!)
setenv("ICLI_LEASE_SETTINGS", testSettingsPath, 1)

// b. A lease nobody uses lapses at its idle limit: the watchdog removes it and
// posts lease-changed.
settings(idle: 2, max: 4)
let idle = try acquireLease(owner: "idle", seconds: nil, force: false)
_ = posted()
let idleLapse = within(6) { leaseFileGone() }
check(idleLapse != nil && idleLapse! > 1.5 && idleLapse! < 3.5, "idle lease removed after \(fmt(idleLapse)), expected about 2 s")
check(posted(), "idle lapse posted no lease-changed")
check(exitStatus { try touchLease(token: token(of: idle)) } == 75, "heartbeat after lapse did not exit 75")
times.append("idle limit 2 s: watchdog removed the lease after \(fmt(idleLapse)), lease-changed posted")

// Heartbeats keep it past the idle limit without posting; it lapses after they stop.
let beating = try acquireLease(owner: "heartbeat", seconds: nil, force: false)
usleep(300_000)
_ = posted()
var kept = true
for _ in 0 ..< 10 {
    usleep(500_000)
    kept = kept && exitStatus { try touchLease(token: token(of: beating)) } == 0 && Lease.current() != nil
}
check(kept, "heartbeats every 0.5 s did not keep a 2 s lease for 5 s")
check(!posted(), "a heartbeat posted lease-changed")
check(exitStatus { try touchLease(token: "wrong") } == 75, "heartbeat with a wrong token did not exit 75")
let beatLapse = within(6) { leaseFileGone() }
check(beatLapse != nil && beatLapse! < 3.5, "lease kept by heartbeats lapsed \(fmt(beatLapse)) after the last one")
times.append("heartbeats: held 5 s past a 2 s limit, lapsed \(fmt(beatLapse)) after the last")

settings(idle: 30, max: 60)
// a. A lease bound to a process ends when it is killed (kill -9).
let sleeper = start(["/bin/sleep", "60"])
let bound = try acquireLease(owner: "bound", seconds: nil, force: false, holder: sleeper.pid)
check(bound["bound"] as? Bool == true && bound["holder_pid"] as? Int == Int(sleeper.pid) && bound["holder_alive"] as? Bool == true,
      "bound acquire does not show its holder: \(bound)")
check(leaseStatus()["holder_process"] as? String == "sleep", "status does not name the holder process")
usleep(500_000)
_ = posted()
kill(sleeper.pid, SIGKILL)
let killed = within(5) { leaseFileGone() }
check(killed != nil && killed! < 2, "bound lease removed \(fmt(killed)) after kill -9 of its holder")
check(posted(), "holder kill posted no lease-changed")
_ = reap(sleeper.pid)
times.append("acquire --pid, holder kill -9: freed after \(fmt(killed)), lease-changed posted")

// A bound lease whose process is gone is free for the next runner at once,
// even without a watchdog.
Lease.watchdogLauncher = nil
let ghost = start(["/bin/sleep", "60"])
_ = try acquireLease(owner: "ghost", seconds: nil, force: false, holder: ghost.pid)
kill(ghost.pid, SIGKILL)
_ = reap(ghost.pid)
check(leaseStatus()["held"] as? Bool == false, "status shows a lease whose holder is gone as held")
let taken = try acquireLease(owner: "next", seconds: nil, force: false)
check(Lease.current()?["owner"] as? String == "next", "lease of a dead holder not taken")
Lease.release(token: token(of: taken)!)
Lease.watchdogLauncher = launchWatchdog

// The persistent-shell form: a lease bound to the shell ($$) ends when its
// input closes (the ssh connection dropped) and the shell exits.
let shell = start(["/bin/sh"])
_ = try acquireLease(owner: "shell", seconds: nil, force: false, holder: shell.pid)
usleep(500_000)
_ = posted()
close(shell.input)
let shellGone = within(5) { leaseFileGone() }
check(shellGone != nil && shellGone! < 2, "lease bound to a shell removed \(fmt(shellGone)) after its input closed")
check(posted(), "shell exit posted no lease-changed")
_ = reap(shell.pid)
times.append("acquire --pid $$, shell input closed: freed after \(fmt(shellGone))")

// lease hold: the token line, then killed with kill -9.
let holdA = start([me, "hold", "hold-kill"])
let heldA = readLine(holdA)
check(token(of: heldA) != nil && token(of: heldA) == token(of: Lease.current())
      && Lease.current()?["holder_pid"] as? Int == Int(holdA.pid), "hold did not print and bind its lease: \(String(describing: heldA))")
usleep(500_000)
_ = posted()
kill(holdA.pid, SIGKILL)
let holdKilled = within(5) { leaseFileGone() }
check(holdKilled != nil && holdKilled! < 2, "held lease removed \(fmt(holdKilled)) after kill -9 of hold")
check(posted(), "hold kill posted no lease-changed")
_ = reap(holdA.pid)
times.append("lease hold, kill -9: freed after \(fmt(holdKilled))")

// lease hold: its input closed (as when the ssh connection drops) releases it.
let holdB = start([me, "hold", "hold-eof"])
check(readLine(holdB) != nil, "hold printed no lease")
usleep(300_000)
_ = posted()
close(holdB.input)
let eofGone = within(5) { leaseFileGone() }
let lastB = readLine(holdB)
check(eofGone != nil && eofGone! < 2, "held lease removed \(fmt(eofGone)) after its input closed")
check(lastB?["released"] as? Bool == true && lastB?["held"] as? Bool == false, "hold did not report the release: \(String(describing: lastB))")
check(reap(holdB.pid) == 0, "hold did not exit 0 after release")
check(posted(), "hold release posted no lease-changed")
times.append("lease hold, input closed: released after \(fmt(eofGone)), exit 0")

// lease hold: lines on its input are heartbeats; without them it lapses and
// hold exits 75.
settings(idle: 2, max: 4)
let holdC = start([me, "hold", "hold-beat"])
check(readLine(holdC) != nil, "hold printed no lease")
var stayed = true
for _ in 0 ..< 10 {
    usleep(500_000)
    _ = "\n".withCString { write(holdC.input, $0, 1) }
    stayed = stayed && Lease.current()?["owner"] as? String == "hold-beat"
}
check(stayed, "lines on hold's input did not keep a 2 s lease for 5 s")
let beatEnd = within(6) { leaseFileGone() }
let lastC = readLine(holdC)
check(beatEnd != nil && beatEnd! < 3.5, "held lease lapsed \(fmt(beatEnd)) after the last heartbeat line")
check(lastC?["lost"] as? Bool == true, "hold did not report the loss: \(String(describing: lastC))")
check(reap(holdC.pid) == 75, "hold did not exit 75 after losing the lease")
close(holdC.input)
times.append("lease hold, heartbeat lines: held 5 s past a 2 s limit, lapsed \(fmt(beatEnd)) after the last, exit 75")
settings(idle: 30, max: 60)

// One watchdog at a time: a second one waits for the first; with no lease
// left, the watchdog exits (its lock is free again).
let one = try acquireLease(owner: "single", seconds: nil, force: false)
check(within(5) { Lease.watchdogRunning() } != nil, "no watchdog runs for a new lease")
launchWatchdog()
usleep(500_000)
check(Lease.current()?["owner"] as? String == "single", "a second watchdog disturbed the lease")
Lease.release(token: token(of: one)!)
let watchdogGone = within(10) { !Lease.watchdogRunning() }
check(watchdogGone != nil, "a watchdog was still running 10 s after the last lease was gone (linger 1 s)")
times.append("watchdog: exited \(fmt(watchdogGone)) after the last lease was released")
var leftover: Int32 = 0
while waitpid(-1, &leftover, WNOHANG) > 0 {}
try? FileManager.default.removeItem(at: directory)

times.forEach { print($0) }
if !failures.isEmpty {
    print("FAIL lease holder: \(failures.count) failures")
    exit(1)
}
print("PASS lease holder: bound leases end with their process (kill -9, closed input), idle leases lapse at the settings' limit, heartbeats keep them, --ttl is cut to the maximum, lease-changed is posted each time, no watchdog outlives its lease")
