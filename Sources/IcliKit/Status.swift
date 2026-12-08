import Darwin
import Foundation
import IcliPrivate

private func orNull(_ value: Any?) -> Any { value ?? NSNull() }

/// What each lock source said: SpringBoard's live answer (null when it did not
/// answer), the com.apple.springboard.lockstate state, which a respring that
/// leaves the UI unlocked does not rewrite, and, only when those disagree,
/// whether the keybag is locked (null when it was not read).
func lockSources(_ lock: IcliLockStatus) -> [String: Any] {
    ["springboard": lock.springboard_answered ? lock.springboard_locked : NSNull(),
     "notification": lock.notification_locked, "agree": !lock.sources_disagree,
     "keybag": lock.keybag_checked ? lock.keybag_locked : NSNull()]
}

/// The warning for commands that run while the sources disagree.
func lockDisagreementMessage(_ lock: IcliLockStatus) -> String {
    "lock sources disagree: SpringBoard reports \(lock.springboard_locked ? "locked" : "unlocked") but "
        + "com.apple.springboard.lockstate reports \(lock.notification_locked ? "locked" : "unlocked"); "
        + "treated as unlocked"
}

private func bootTime() -> Int? {
    var boot = timeval()
    var size = MemoryLayout<timeval>.size
    guard sysctlbyname("kern.boottime", &boot, &size, nil, 0) == 0 else { return nil }
    return Int(boot.tv_sec)
}

/// Everything a test step checks before it acts, from one call: lock and
/// screen, what is in front, whether the keyboard, an overlay or an owner-only
/// prompt is up, and SpringBoard's PID and the boot time, whose change means
/// a respring or a reboot happened in between.
public func deviceStatus() -> [String: Any] {
    icli_private_init()
    let lock = icli_lock_status()
    let metrics = icli_screen_metrics()
    var result: [String: Any] = [
        "locked": lock.locked, "screen_off": lock.screen_off, "lock_sources": lockSources(lock),
        "orientation": Int(metrics.orientation), "frontmost": frontmostApp(),
    ]
    let shell = try? systemShellPID()
    result["springboard_pid"] = orNull(shell.map { Int($0) })
    result["boot_time"] = orNull(bootTime())
    let style = icli_appearance_get()
    result["appearance"] = orNull(style == 1 ? "light" : style == 2 ? "dark" : nil)
    guard !lock.screen_off else { return result }
    func visible(_ pid: Int32) -> [[String: Any]] {
        ((try? axElements(pid: pid, maxElements: 2000))?["elements"] as? [[String: Any]] ?? [])
            .filter { $0["visible"] as? Bool == true }
    }
    let system = shell.map(visible) ?? []
    var app: [[String: Any]] = []
    if !lock.locked, let front = try? onScreenPID(), front != shell { app = visible(front) }
    let overlay = app.isEmpty ? [] : system.filter { (elementCoordinate($0["y"]) ?? 0) > statusBarBottom }
    result["system_overlay"] = !overlay.isEmpty
    result["overlay"] = overlay.prefix(8).compactMap { ($0["label"] as? String).flatMap { $0.isEmpty ? nil : $0 } }
    result["keyboard_shown"] = app.contains { ($0["traits"] as? Int ?? 0) & 0x20 != 0 }
    result["prompt"] = orNull(promptKind(in: screenText(system + app)))
    return result
}

/// An exclusive claim on the device for one runner, so another agent's input
/// does not land in the middle of its test. Without a lease nothing changes;
/// while one is held, automated interaction and state-changing commands without
/// its token fail with `leased`. The CLI bypasses this for terminal input or
/// --ignore-lease. Background and bypassed commands do not check or renew it.
///
/// A lease lives while its runner uses the phone. Every guarded command that
/// carries the token, and every heartbeat, moves its idle limit forward; a lease
/// nothing has used for its idle seconds lapses. A lease bound to a process
/// (`lease hold`, `lease acquire --pid`) also ends the moment that process exits,
/// is killed or loses its ssh connection: from then on it reads as free. The
/// lease watchdog, which launchd starts for a new lease, removes it then, or
/// when it lapses, and posts lease-changed, so waiting runners hear of it at once.
public enum Lease {
    public static let path = "/var/mobile/Library/Caches/com.korboy.icli/lease.json"
    /// While this file exists the lease indicator in SpringBoard stays hidden.
    public static let indicatorOffPath = "/var/mobile/Library/Caches/com.korboy.icli/indicator-off"
    /// The idle limits, a JSON object the device owner edits, read on every use:
    /// {"idle_seconds": 600, "max_idle_seconds": 86400}. idle_seconds is the
    /// idle limit of a lease taken without --ttl; --ttl is cut to
    /// max_idle_seconds, and a lease taken before the maximum was lowered lapses
    /// by the lower one. ICLI_LEASE_SETTINGS names another file for the leases
    /// this process takes, for tests: it can only lower their limits, and when
    /// another runner's lease lapses is always read from this file.
    public static let settingsPath = "/var/mobile/Library/Preferences/com.korboy.icli.lease.json"
    /// Posted after every change to the lease file or the indicator switch;
    /// the lease indicator in SpringBoard reads the file again when it fires.
    static let changedNotification = "com.korboy.icli.lease-changed"

    static func announce() {
        var delivered = false
        _ = icli_notify_post(changedNotification, false, 0, &delivered)
    }
    /// Set by the lease and status commands, which must run whoever holds it.
    public static var exempt = false
    /// Process/step override, set by the CLI for terminal input or --ignore-lease.
    /// It never changes the existing holder's lease or bypasses device-lock checks.
    public static var bypass = false
    public static let exitStatus = 75
    public static let defaultIdleSeconds = 600.0
    public static let defaultMaxIdleSeconds = 86400.0
    /// Starts the watchdog (`icli lease watchdog`) when none runs; the CLI sets it to
    /// start the launchd job, since icli itself starts no process. nil: no watchdog,
    /// and a dead holder's or lapsed lease still reads as free.
    public static var watchdogLauncher: (() -> Void)?

    struct Limits {
        var idle: Double
        var maxIdle: Double
    }

    /// The settings file's limits; a missing file or value keeps the default.
    /// `own`: the limits for a lease this process takes, lowered by ICLI_LEASE_SETTINGS.
    static func limits(own: Bool = false) -> Limits {
        let real = readLimits(settingsPath)
        guard own, let test = ProcessInfo.processInfo.environment["ICLI_LEASE_SETTINGS"], !test.isEmpty else { return real }
        let lowered = readLimits(test)
        let maxIdle = min(lowered.maxIdle, real.maxIdle)
        return Limits(idle: min(lowered.idle, maxIdle), maxIdle: maxIdle)
    }

    static func readLimits(_ file: String) -> Limits {
        var idle = defaultIdleSeconds, maxIdle = defaultMaxIdleSeconds
        if let data = FileManager.default.contents(atPath: file),
           let settings = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        {
            func seconds(_ key: String) -> Double? {
                guard let value = (settings[key] as? NSNumber)?.doubleValue, value.isFinite, value >= 1 else { return nil }
                return min(value, 86400)
            }
            maxIdle = seconds("max_idle_seconds") ?? maxIdle
            idle = seconds("idle_seconds") ?? idle
        }
        return Limits(idle: min(idle, maxIdle), maxIdle: maxIdle)
    }

    /// Acquire, renewal and release each read the lease file and write it back.
    /// They run under an exclusive flock on this file, so of runners racing for a
    /// free device exactly one takes it, and a renewal never writes back a lease
    /// that was released or taken over after it was read.
    static var lockPath: String {
        ((path as NSString).deletingLastPathComponent as NSString).appendingPathComponent("lease.lock")
    }

    static func locked<T>(_ body: () throws -> T) throws -> T {
        let directory = (path as NSString).deletingLastPathComponent
        try FileManager.default.createDirectory(
            atPath: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700],
        )
        // flock needs only a read-only descriptor; 0644 lets mobile lock a file root created.
        let fd = open(lockPath, O_RDONLY | O_CREAT | O_CLOEXEC, 0o644)
        guard fd >= 0 else { throw IcliError.failed("lease lock \(lockPath): \(String(cString: strerror(errno)))") }
        defer { close(fd) }
        if geteuid() == 0 {
            chown(directory, 501, 501)
            fchown(fd, 501, 501)
        }
        while flock(fd, LOCK_EX) != 0 {
            guard errno == EINTR else {
                throw IcliError.failed("lease lock \(lockPath): \(String(cString: strerror(errno)))")
            }
        }
        return try body()
    }

    /// The lease file as written, live or not.
    static func stored() -> [String: Any]? {
        guard let data = FileManager.default.contents(atPath: path) else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }

    /// The live lease: before its deadline, and its holder process still running.
    static func current() -> [String: Any]? {
        guard let lease = stored(), live(lease) else { return nil }
        return lease
    }

    static func live(_ lease: [String: Any], _ limits: Limits = limits()) -> Bool {
        deadline(lease, limits) > Date().timeIntervalSince1970 && holderAlive(lease) != false
    }

    /// When the lease lapses: its stored expiry, or sooner when the settings now
    /// allow less idle time than it was taken with.
    static func deadline(_ lease: [String: Any], _ limits: Limits) -> Double {
        let expires = lease["expires_at"] as? Double ?? 0
        return min(expires, lastUsed(lease) + limits.maxIdle)
    }

    static func lastUsed(_ lease: [String: Any]) -> Double {
        lease["last_used_at"] as? Double ?? lease["acquired_at"] as? Double ?? 0
    }

    /// A process's start time, or nil when no process has that PID; one that has
    /// exited and waits to be reaped counts as gone.
    static func processStart(_ pid: pid_t) -> Double? {
        guard pid > 0 else { return nil }
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        guard sysctl(&mib, 4, &info, &size, nil, 0) == 0, size > 0, info.kp_proc.p_pid == pid,
              Int32(info.kp_proc.p_stat) != SZOMB
        else { return nil }
        let start = info.kp_proc.p_starttime
        return Double(start.tv_sec) + Double(start.tv_usec) / 1_000_000
    }

    static func processName(_ pid: pid_t) -> String? {
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        guard sysctl(&mib, 4, &info, &size, nil, 0) == 0, size > 0, info.kp_proc.p_pid == pid else { return nil }
        return withUnsafeBytes(of: info.kp_proc.p_comm) { String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self) }
    }

    /// Whether the process a bound lease lives with still runs (the same process,
    /// not a later one given its PID); nil for a lease bound to none.
    static func holderAlive(_ lease: [String: Any]) -> Bool? {
        guard let pid = lease["holder_pid"] as? Int else { return nil }
        guard let started = processStart(pid_t(pid)) else { return false }
        if let recorded = lease["holder_started"] as? Double, abs(recorded - started) > 0.001 { return false }
        return true
    }

    public static var callerToken: String? { ProcessInfo.processInfo.environment["ICLI_LEASE"] }

    static func idleSeconds(_ lease: [String: Any]) -> Double {
        if let idle = lease["idle_seconds"] as? Double { return idle }
        // A lease written before idle_seconds existed lasted its whole TTL.
        return (lease["expires_at"] as? Double ?? 0) - (lease["acquired_at"] as? Double ?? 0)
    }

    static func check() throws {
        guard !bypass else { return }
        guard FileManager.default.fileExists(atPath: path), let lease = current() else { return }
        guard callerToken != lease["token"] as? String else {
            touch(lease)
            return
        }
        throw IcliError.commandFailed(describe(lease).merging([
            "error": "leased", "status": exitStatus,
            "message": "\(lease["owner"] as? String ?? "another runner") holds this device; use its ICLI_LEASE token, run icli --ignore-lease <command>, or wait until it is released",
        ]) { $1 })
    }

    /// Moves the holder's lease forward to its idle seconds from now. Commands
    /// within a second of the last use skip the write.
    static func touch(_ lease: [String: Any]) {
        func recent(_ lease: [String: Any]) -> Bool {
            Date().timeIntervalSince1970 - lastUsed(lease) < 1
        }
        guard !recent(lease) else { return }
        try? locked {
            // Read again under the lock: it may have been released or taken over since.
            guard let lease = current(), lease["token"] as? String == callerToken, !recent(lease) else { return }
            try store(renewed(lease))
        }
    }

    static func renewed(_ lease: [String: Any]) -> [String: Any] {
        let now = Date().timeIntervalSince1970
        let idle = min(idleSeconds(lease), limits().maxIdle)
        var renewed = lease
        renewed["idle_seconds"] = idle
        renewed["last_used_at"] = now
        renewed["expires_at"] = now + idle
        return renewed
    }

    /// The holder's heartbeat: renews the lease like a guarded command, without
    /// posting lease-changed, since nothing a waiting runner watches changed.
    static func heartbeat(_ token: String) throws -> [String: Any] {
        try locked { () throws -> [String: Any] in
            guard let lease = current() else {
                throw IcliError.commandFailed([
                    "error": "not_held", "status": exitStatus, "held": false,
                    "message": "no lease is held; it was released or lapsed",
                ])
            }
            guard lease["token"] as? String == token else {
                throw IcliError.commandFailed(describe(lease).merging([
                    "error": "leased", "status": exitStatus,
                    "message": "\(lease["owner"] as? String ?? "another runner") holds this device; only its token renews it",
                ]) { $1 })
            }
            let next = renewed(lease)
            try store(next, announcing: false)
            return describe(next).merging(["held": true, "mine": true]) { $1 }
        }
    }

    static func store(_ lease: [String: Any], announcing: Bool = true) throws {
        let directory = (path as NSString).deletingLastPathComponent
        try FileManager.default.createDirectory(
            atPath: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700],
        )
        try JSONSerialization.data(withJSONObject: lease).write(to: URL(fileURLWithPath: path), options: .atomic)
        // Root and mobile both run icli, and either must be able to renew or
        // release the lease, so mobile owns the directory and the file, as it
        // does the passcode ledger beside them. The atomic write replaces the
        // file, so its owner is set again on every write.
        if geteuid() == 0 {
            chown(directory, 501, 501)
            chown(path, 501, 501)
        }
        chmod(path, 0o600)
        if announcing { announce() }
    }

    /// Removes the lease if it still has this token. Returns its owner when it did.
    @discardableResult
    static func release(token: String) -> String? {
        (try? locked { () -> String? in
            guard let lease = stored(), lease["token"] as? String == token else { return nil }
            try? FileManager.default.removeItem(atPath: path)
            announce()
            return lease["owner"] as? String ?? ""
        }) ?? nil
    }

    static func describe(_ lease: [String: Any]) -> [String: Any] {
        let limits = limits()
        let now = Date().timeIntervalSince1970
        let acquired = lease["acquired_at"] as? Double ?? 0
        let last = lastUsed(lease)
        let ends = deadline(lease, limits)
        let pid = lease["holder_pid"] as? Int
        return ["owner": lease["owner"] ?? "", "expires_at": ends,
                "seconds_left": max(0, Int(ends - now)),
                "idle_seconds": min(idleSeconds(lease), limits.maxIdle),
                "last_used_at": last,
                "acquired_at": acquired,
                "seconds_idle": max(0, Int(now - last)),
                "max_idle_seconds": limits.maxIdle,
                "bound": pid != nil,
                "holder_pid": pid.map { $0 as Any } ?? NSNull(),
                "holder_alive": holderAlive(lease).map { $0 as Any } ?? NSNull(),
                "holder_process": pid.flatMap { processName(pid_t($0)) }.map { $0 as Any } ?? NSNull()]
    }

    /// The running watchdog holds an exclusive flock on this file for as long as it runs.
    static var watchdogLockPath: String {
        ((path as NSString).deletingLastPathComponent as NSString).appendingPathComponent("watchdog.lock")
    }

    static func openWatchdogLock() -> Int32 {
        try? FileManager.default.createDirectory(
            atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700],
        )
        let fd = open(watchdogLockPath, O_RDONLY | O_CREAT | O_CLOEXEC, 0o644)
        if fd >= 0, geteuid() == 0 { fchown(fd, 501, 501) }
        return fd
    }

    /// Whether a watchdog runs: its lock is held.
    static func watchdogRunning() -> Bool {
        let fd = openWatchdogLock()
        guard fd >= 0 else { return false }
        defer { close(fd) }
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else { return true }
        flock(fd, LOCK_UN)
        return false
    }

    /// How often the watchdog and `lease hold` look at the lease and the holder:
    /// one read of a small file and one process lookup, far below any measurable load.
    static let watchInterval: useconds_t = 500_000
    /// How long the watchdog stays with no lease before it exits: runners often
    /// take the phone again within seconds, and launchd delays a job started
    /// again soon after it ended.
    public static var watchdogLinger = 15.0

    /// `icli lease watchdog`: runs while a lease is held. It removes the lease
    /// the moment its holder process is gone (within watchInterval), or when it
    /// lapses, and posts lease-changed. With no lease left for watchdogLinger
    /// seconds it exits, inside the lease lock, so an acquire after that finds its
    /// lock free and starts a new one. A second watchdog waits for the first to end.
    public static func watch() {
        let lockFD = openWatchdogLock()
        guard lockFD >= 0 else { return }
        while flock(lockFD, LOCK_EX) != 0 {
            guard errno == EINTR else { return }
        }
        var seen: Data?
        var lease: [String: Any]?
        var emptySince: Double?
        while true {
            let data = FileManager.default.contents(atPath: path)
            if data != seen {
                seen = data
                lease = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            }
            if lease == nil || !live(lease!) {
                let now = Date().timeIntervalSince1970
                let empty = (try? locked { () -> Bool in
                    // Read again under the lock: it may have been renewed or taken since.
                    if let stored = stored() {
                        guard !live(stored) else { return false }
                        try? FileManager.default.removeItem(atPath: path)
                        announce()
                    }
                    if now - (emptySince ?? now) >= watchdogLinger { exit(0) } // inside the lease lock: see above
                    return true
                }) ?? true
                emptySince = empty ? emptySince ?? now : nil
                seen = nil
                if empty { usleep(watchInterval) }
                continue
            }
            emptySince = nil
            let left = deadline(lease!, limits()) - Date().timeIntervalSince1970
            usleep(min(watchInterval, useconds_t(max(left, 0.01) * 1_000_000)))
        }
    }
}

public func leaseStatus() -> [String: Any] {
    guard let lease = Lease.current() else { return ["held": false] }
    return Lease.describe(lease).merging(["held": true, "mine": Lease.callerToken == lease["token"] as? String]) { $1 }
}

/// `seconds` is how long the lease survives without a command carrying its
/// token; acquiring again with the token renews it and may change that. nil
/// takes the settings file's idle_seconds; more than its max_idle_seconds is cut
/// to that (ttl_clamped). With `holder`, the lease ends when that process exits.
public func acquireLease(owner: String, seconds: Double?, force: Bool, holder: pid_t? = nil) throws -> [String: Any] {
    guard !owner.isEmpty, owner.count <= 200 else { throw IcliError.failed("owner must be 1–200 characters") }
    if let seconds {
        guard seconds.isFinite, (1 ... 86400).contains(seconds) else { throw IcliError.failed("ttl must be 1–86400 seconds") }
    }
    var holderStarted: Double?
    if let holder {
        guard let started = Lease.processStart(holder) else { throw IcliError.failed("no running process has PID \(holder)") }
        holderStarted = started
    }
    let limits = Lease.limits(own: true)
    let idle = min(seconds ?? limits.idle, limits.maxIdle)
    // Check and write as one step under the lease lock: of runners acquiring
    // at once, one gets the device and the rest get `leased`.
    let result = try Lease.locked { () throws -> [String: Any] in
        let now = Date().timeIntervalSince1970
        var token = UUID().uuidString
        var acquired = now
        var lease: [String: Any] = [:]
        if let held = Lease.current() {
            if Lease.callerToken == held["token"] as? String {
                token = held["token"] as? String ?? token
                acquired = held["acquired_at"] as? Double ?? now
                // A renewal keeps the holder process unless it names another.
                lease["holder_pid"] = held["holder_pid"]
                lease["holder_started"] = held["holder_started"]
            } else if !force {
                throw IcliError.commandFailed(Lease.describe(held).merging([
                    "error": "leased", "status": Lease.exitStatus,
                    "message": "\(held["owner"] as? String ?? "another runner") holds this device; --force takes it over",
                ]) { $1 })
            }
        }
        if let holder, let holderStarted {
            lease["holder_pid"] = Int(holder)
            lease["holder_started"] = holderStarted
        }
        lease.merge(["owner": owner, "token": token, "acquired_at": acquired, "last_used_at": now,
                     "idle_seconds": idle, "expires_at": now + idle]) { $1 }
        try Lease.store(lease)
        return Lease.describe(lease).merging(["held": true, "token": token, "ttl_clamped": (seconds ?? idle) > idle]) { $1 }
    }
    if !Lease.watchdogRunning() { Lease.watchdogLauncher?() }
    return result
}

public func releaseLease(force: Bool) throws -> [String: Any] {
    try Lease.locked { () throws -> [String: Any] in
        guard let lease = Lease.current() else {
            try? FileManager.default.removeItem(atPath: Lease.path)
            return ["released": false, "held": false]
        }
        guard force || Lease.callerToken == lease["token"] as? String else {
            throw IcliError.commandFailed(Lease.describe(lease).merging([
                "error": "leased", "status": Lease.exitStatus,
                "message": "only the holder's ICLI_LEASE token or --force releases it",
            ]) { $1 })
        }
        try FileManager.default.removeItem(atPath: Lease.path)
        Lease.announce()
        return ["released": true, "held": false, "owner": lease["owner"] ?? ""]
    }
}

/// `icli lease touch`: the holder's heartbeat, for a run that watches the
/// phone without guarded commands. It does not post lease-changed.
public func touchLease(token: String?) throws -> [String: Any] {
    guard let token, !token.isEmpty else { throw IcliError.failed("give --token or set ICLI_LEASE") }
    return try Lease.heartbeat(token)
}

/// `icli lease hold`: takes the lease for this process and keeps it while the
/// process runs and its standard input stays open. It prints the lease as one
/// JSON line; every line it reads is a heartbeat; end of input (the caller
/// closed it, or its ssh connection dropped) releases it, and when it is
/// killed the watchdog frees it. It returns 0 after a release, or 75 with a last line when the
/// lease was lost (lapsed, released or taken over by another).
public func holdLease(owner: String, seconds: Double?, force: Bool, print: ([String: Any]) -> Void) throws -> Int32 {
    // A closed output (the connection dropped) must not kill it before it
    // releases: a write fails with EPIPE instead.
    signal(SIGPIPE) { _ in }
    let lease = try acquireLease(owner: owner, seconds: seconds, force: force, holder: getpid())
    guard let token = lease["token"] as? String else { throw IcliError.failed("acquire returned no token") }
    print(lease)
    func lost() -> Int32 {
        print(["held": false, "lost": true, "error": "lease_lost", "status": Lease.exitStatus,
               "message": "the lease was released, lapsed or taken over"])
        return Int32(Lease.exitStatus)
    }
    var buffer = [UInt8](repeating: 0, count: 4096)
    while true {
        guard let current = Lease.current(), current["token"] as? String == token else { return lost() }
        var input = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)
        let ready = poll(&input, 1, Int32(Lease.watchInterval / 1000))
        if ready < 0, errno == EINTR { continue }
        guard ready != 0 else { continue }
        let count = read(STDIN_FILENO, &buffer, buffer.count)
        if count < 0, errno == EINTR || errno == EAGAIN { continue }
        if count <= 0 {
            let owner = Lease.release(token: token)
            print(["held": false, "released": owner != nil, "owner": owner ?? current["owner"] ?? ""])
            return owner != nil ? 0 : lost()
        }
        if buffer[0 ..< count].contains(UInt8(ascii: "\n")), (try? Lease.heartbeat(token)) == nil { return lost() }
    }
}

/// Whether the lease indicator in SpringBoard shows the holder's name.
public func leaseIndicator() -> [String: Any] {
    ["indicator": FileManager.default.fileExists(atPath: Lease.indicatorOffPath) ? "off" : "on"]
}

public func setLeaseIndicator(_ on: Bool) throws -> [String: Any] {
    let before = leaseIndicator()["indicator"] as? String
    if on {
        if FileManager.default.fileExists(atPath: Lease.indicatorOffPath) {
            try FileManager.default.removeItem(atPath: Lease.indicatorOffPath)
        }
    } else {
        let directory = (Lease.indicatorOffPath as NSString).deletingLastPathComponent
        try FileManager.default.createDirectory(
            atPath: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700],
        )
        FileManager.default.createFile(atPath: Lease.indicatorOffPath, contents: Data())
        if geteuid() == 0 {
            chown(directory, 501, 501)
            chown(Lease.indicatorOffPath, 501, 501)
        }
    }
    Lease.announce()
    let after = leaseIndicator()
    return after.merging(["changed": before != after["indicator"] as? String]) { $1 }
}

/// What a failed command leaves behind when ICLI_FAILURE_ARTIFACTS names a
/// directory: the screen, the element list, and the error with its context.
func saveFailureArtifacts(directory: String, argv: [String], error: [String: Any]) throws -> String {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.dateFormat = "yyyyMMdd-HHmmss.SSS"
    let words = argv.prefix(3).filter { !$0.hasPrefix("-") }.joined(separator: "-")
    let name = String(words.map { $0.isLetter || $0.isNumber || $0 == "-" ? $0 : "_" }.prefix(60))
    let folder = (directory as NSString).appendingPathComponent("\(formatter.string(from: Date()))-\(getpid())-\(name)")
    try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
    let lock = icli_lock_status()
    var context: [String: Any] = ["argv": argv, "error": error, "frontmost": frontmostApp(),
                                  "locked": lock.locked, "screen_off": lock.screen_off]
    if !lock.screen_off {
        _ = icli_screenshot_jpeg((folder as NSString).appendingPathComponent("screen.jpg"), 0.8, 0, false)
        do {
            let tree = try uiElements(maxElements: 2000, scope: lock.locked ? .system : .auto)
            let data = try JSONSerialization.data(withJSONObject: jsonSafe(tree), options: [.prettyPrinted, .sortedKeys])
            try data.write(to: URL(fileURLWithPath: (folder as NSString).appendingPathComponent("tree.json")))
        } catch {
            context["tree_error"] = (error as? IcliError)?.message ?? error.localizedDescription
        }
    }
    let data = try JSONSerialization.data(withJSONObject: jsonSafe(context), options: [.prettyPrinted, .sortedKeys])
    try data.write(to: URL(fileURLWithPath: (folder as NSString).appendingPathComponent("error.json")))
    return folder
}
