import Foundation
import Darwin
import notify

// The lease and its acquire and release functions below are extracted verbatim
// from production, with only the lease file redirected to this fixture. The race
// cases spawn this binary again for each runner and start them all at once by
// closing one pipe, the way runners waiting for lease-changed race on a device.
let environment = ProcessInfo.processInfo.environment
let directory = environment["ICLI_LEASE_TEST_DIR"].map { URL(fileURLWithPath: $0) }
    ?? FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
let testLeasePath = directory.appendingPathComponent("lease.json").path
func icli_notify_post(_ name: String, _ hasState: Bool, _ state: UInt64, _ delivered: inout Bool) -> Bool { true }
enum IcliError: Error { case locked; case failed(String); case commandFailed([String: Any]) }
// PRODUCTION LEASE

func require(_ condition: @autoclosure () throws -> Bool, _ message: String) rethrows {
    guard try condition() else { fatalError(message) }
}
/// The exit status the CLI gives a call: 0, or the status a failure carries.
func exitStatus(_ body: () throws -> Any) -> Int32 {
    do { _ = try body(); return 0 }
    catch IcliError.commandFailed(let payload) { return Int32(payload["status"] as? Int ?? 1) }
    catch { return 1 }
}
func leaseBytes() -> Data? { FileManager.default.contents(atPath: Lease.path) }
func tokenFile(_ name: String) -> String { directory.appendingPathComponent("\(name).token").path }

let arguments = CommandLine.arguments
if arguments.count == 4, arguments[1] == "child" {
    // Wait for the start signal: EOF once the parent closes the pipe.
    var byte: UInt8 = 0
    while true {
        let count = read(0, &byte, 1)
        if count == 0 || (count < 0 && errno != EINTR) { break }
    }
    let name = arguments[3]
    switch arguments[2] {
    case "acquire":
        exit(exitStatus {
            let lease = try acquireLease(owner: name, seconds: 600, force: false)
            try (lease["token"] as? String ?? "").write(toFile: tokenFile(name), atomically: true, encoding: .utf8)
            return lease
        })
    case "touch":
        exit(exitStatus { try Lease.check() })
    case "release":
        exit(exitStatus { try releaseLease(force: false) })
    default:
        exit(64)
    }
}

/// Starts one process per role, all blocked on one pipe, then closes it so they
/// run together; returns each one's exit status.
func race(_ runners: [(role: String, name: String)], token: String? = nil) -> [Int32] {
    var gate: [Int32] = [0, 0]
    precondition(pipe(&gate) == 0, "pipe failed")
    _ = fcntl(gate[1], F_SETFD, FD_CLOEXEC)
    let executable = arguments[0]
    var pids: [pid_t] = []
    for runner in runners {
        var actions: posix_spawn_file_actions_t?
        posix_spawn_file_actions_init(&actions)
        posix_spawn_file_actions_adddup2(&actions, gate[0], 0)
        let args: [String] = [executable, "child", runner.role, runner.name]
        let variables: [String] = ["ICLI_LEASE_TEST_DIR=\(directory.path)"] + (token.map { ["ICLI_LEASE=\($0)"] } ?? [])
        let argv: [UnsafeMutablePointer<CChar>?] = args.map { strdup($0) } + [nil]
        let env: [UnsafeMutablePointer<CChar>?] = variables.map { strdup($0) } + [nil]
        var pid: pid_t = 0
        let spawned = posix_spawn(&pid, executable, &actions, nil, argv, env)
        posix_spawn_file_actions_destroy(&actions)
        argv.forEach { free($0) }
        env.forEach { free($0) }
        precondition(spawned == 0, "posix_spawn failed: \(spawned)")
        pids.append(pid)
    }
    close(gate[0])
    close(gate[1])
    return pids.map { pid in
        var status: Int32 = 0
        while waitpid(pid, &status, 0) < 0 { precondition(errno == EINTR, "waitpid failed") }
        return status & 0x7f == 0 ? (status >> 8) & 0xff : 128 + (status & 0x7f)
    }
}

try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: directory) }
unsetenv("ICLI_LEASE")
let runners = Int(environment["ICLI_LEASE_RACE_RUNNERS"] ?? "") ?? 20
let rounds = Int(environment["ICLI_LEASE_RACE_ROUNDS"] ?? "") ?? 50
var failures: [String] = []

// N runners acquire a free device at the same instant: exactly one gets it, the
// rest get leased (75), and the stored lease is the winner's.
var winnerCounts: [Int: Int] = [:]
for round in 0 ..< rounds {
    try? FileManager.default.removeItem(atPath: Lease.path)
    let names = (0 ..< runners).map { "runner-\(round)-\($0)" }
    names.forEach { try? FileManager.default.removeItem(atPath: tokenFile($0)) }
    let statuses = race(names.map { (role: "acquire", name: $0) })
    let winners = statuses.indices.filter { statuses[$0] == 0 }
    winnerCounts[winners.count, default: 0] += 1
    guard statuses.allSatisfy({ $0 == 0 || $0 == 75 }) else {
        failures.append("acquire round \(round): unexpected exit statuses \(statuses)"); continue
    }
    guard winners.count == 1, let winner = winners.first else {
        failures.append("acquire round \(round): \(winners.count) of \(runners) acquires succeeded"); continue
    }
    let stored = Lease.current()
    let token = try? String(contentsOfFile: tokenFile(names[winner]), encoding: .utf8)
    if stored?["owner"] as? String != names[winner] || stored?["token"] as? String != token {
        failures.append("acquire round \(round): stored lease is \(stored?["owner"] ?? "none"), winner was \(names[winner])")
    }
}
print("acquire race: \(rounds) rounds x \(runners) runners, rounds by number of winners: \(winnerCounts.sorted { $0.key < $1.key })")

// The holder's renewals race its own release: once released, no renewal may
// write the lease back.
var resurrected = 0
for _ in 0 ..< rounds {
    let now = Date().timeIntervalSince1970
    try Lease.store(["token": "holder", "owner": "holder-task", "acquired_at": now - 10,
                     "last_used_at": now - 5, "expires_at": now + 600, "idle_seconds": 600.0])
    let roles = (0 ..< runners).map { (role: $0 == runners / 2 ? "release" : "touch", name: "toucher-\($0)") }
    let statuses = race(roles, token: "holder")
    if !statuses.allSatisfy({ $0 == 0 }) { failures.append("renew/release race: exit statuses \(statuses)") }
    if FileManager.default.fileExists(atPath: Lease.path) { resurrected += 1 }
}
if resurrected > 0 { failures.append("renew/release race: a renewal wrote a released lease back in \(resurrected) of \(rounds) rounds") }
print("renew/release race: \(rounds) rounds x \(runners) runners, released lease written back in \(resurrected)")

// One runner at a time: the paths around the race keep their behaviour.
try? FileManager.default.removeItem(atPath: Lease.path)
let first = try acquireLease(owner: "alpha", seconds: 600, force: false)
let alpha = first["token"] as? String ?? ""
require(Set(first.keys).isSuperset(of: ["owner", "expires_at", "seconds_left", "idle_seconds", "last_used_at", "acquired_at",
                                         "held", "token"]), "acquire output lost a field: \(first.keys.sorted())")
require(first["held"] as? Bool == true && first["owner"] as? String == "alpha" && !alpha.isEmpty, "acquire failed")
let alphaBytes = leaseBytes()
require(exitStatus { try acquireLease(owner: "beta", seconds: 600, force: false) } == 75, "live lease taken without --force")
require(leaseBytes() == alphaBytes, "refused acquire changed the lease")
setenv("ICLI_LEASE", alpha, 1)
let renewed = try acquireLease(owner: "alpha", seconds: 900, force: false)
require(renewed["token"] as? String == alpha, "renewal changed the token")
require(renewed["acquired_at"] as? Double == first["acquired_at"] as? Double, "renewal changed acquired_at")
require(Lease.current()?["idle_seconds"] as? Double == 900, "renewal ignored the new ttl")
setenv("ICLI_LEASE", "wrong", 1)
let renewedBytes = leaseBytes()
require(exitStatus { try releaseLease(force: false) } == 75, "release without the token succeeded")
require(leaseBytes() == renewedBytes, "refused release changed the lease")
let forced = try acquireLease(owner: "beta", seconds: 600, force: true)
require(forced["token"] as? String != alpha && Lease.current()?["token"] as? String == forced["token"] as? String
            && Lease.current()?["owner"] as? String == "beta", "--force did not take over")
unsetenv("ICLI_LEASE")
let now = Date().timeIntervalSince1970
try Lease.store(["token": "old", "owner": "crashed", "acquired_at": now - 700, "last_used_at": now - 700,
                 "expires_at": now - 100, "idle_seconds": 600.0])
let lapsed = try acquireLease(owner: "gamma", seconds: 600, force: false)
require(Lease.current()?["owner"] as? String == "gamma" && lapsed["token"] as? String != "old", "lapsed lease not taken")
setenv("ICLI_LEASE", lapsed["token"] as? String ?? "", 1)
let released = try releaseLease(force: false)
require(released["released"] as? Bool == true && released["owner"] as? String == "gamma", "holder release failed")
require(!FileManager.default.fileExists(atPath: Lease.path), "release left the lease file")
try require(try releaseLease(force: false)["released"] as? Bool == false, "second release reported a release")
unsetenv("ICLI_LEASE")
_ = try acquireLease(owner: "delta", seconds: 600, force: false)
try require(try releaseLease(force: true)["released"] as? Bool == true, "release --force failed")
require(leaseStatus()["held"] as? Bool == false, "lease still held after release --force")

if !failures.isEmpty {
    failures.prefix(20).forEach { print("FAIL \($0)") }
    print("FAIL lease acquire: \(failures.count) failures")
    exit(1)
}
print("PASS lease acquire: one winner of \(runners) simultaneous acquires in all \(rounds) rounds, no renewal after release, refused acquire and release change nothing, renewal with token, --force, lapse, release")
