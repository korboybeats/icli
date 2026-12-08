import Darwin
import Foundation
import IcliSystem

/// The launchd job that runs `icli lease watchdog`. icli starts no process
/// itself, so a new lease asks launchd to start the watchdog, as `svc kickstart`
/// would. The job is written and loaded on first use and is not loaded again
/// after a reboot until a lease needs it.
public let leaseWatchdogLabel = "com.korboy.icli.lease-watchdog"

public func startLeaseWatchdog() {
    guard geteuid() == 0, let program = Bundle.main.executablePath else { return }
    let plist = JailbreakRoot.current.jbrootPath("/var/lib/icli/lease-watchdog.plist")
    let job: [String: Any] = [
        "Label": leaseWatchdogLabel, "ProgramArguments": [program, "lease", "watchdog"],
        "RunAtLoad": false, "KeepAlive": false, "UserName": "root",
        // Without it launchd runs the job "adaptive": throttled, its half-second
        // checks were measured at 4.6–7 s late on iOS 17.1.1.
        "ProcessType": "Interactive",
        // launchd's default (10 s) delayed a watchdog started again soon after
        // the last one exited by about 10 s.
        "ThrottleInterval": 1,
        "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null",
    ]
    guard let data = try? PropertyListSerialization.data(fromPropertyList: job, format: .xml, options: 0) else { return }
    if FileManager.default.contents(atPath: plist) != data {
        try? FileManager.default.createDirectory(
            atPath: (plist as NSString).deletingLastPathComponent, withIntermediateDirectories: true,
        )
        guard (try? data.write(to: URL(fileURLWithPath: plist), options: .atomic)) != nil else { return }
        chmod(plist, 0o644)
        // A job loaded from an older plist (icli at another path) is replaced.
        _ = try? loadServices([plist], load: false, override: false)
    }
    if (try? serviceStatus(leaseWatchdogLabel))?["loaded"] as? Bool != true {
        _ = try? loadServices([plist], load: true, override: false)
    }
    // A watchdog that is just leaving (it found no lease) may still be running:
    // replace it, so the new lease has one.
    _ = try? kickstartService(leaseWatchdogLabel, kill: true)
}
