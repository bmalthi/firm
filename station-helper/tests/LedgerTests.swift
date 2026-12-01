import Darwin
import Foundation

// Ledger.swift normally receives this error type from StationHelper.swift.
enum HelperError: Error {
  case unavailable(String)
  case operation(String)
}

func expectThrows(_ work: () throws -> Void, _ message: String) {
  do {
    try work()
    fatalError("expected error: \(message)")
  } catch {}
}

func marker(_ socket: String) -> URL {
  URL(fileURLWithPath: socket).deletingLastPathComponent().appendingPathComponent(
    ".firm-station-helper-ledger.json")
}

func app(_ pid: pid_t, _ executable: String, started: UInt64) -> ProcessIdentity {
  ProcessIdentity(pid: pid, uid: 502, executable: executable, startSeconds: started,
    startMicroseconds: 7)
}

@main enum LedgerTests {
  static func main() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(
      "firm-ledger-test-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: root) }
    let socket = root.appendingPathComponent("control.sock").path
    // A launch is named by the bundle's executable directory: which of its executables
    // the process ends up running is not known until it runs.
    let one = "/Applications/One.app/Contents/MacOS"
    let two = "/Applications/Two.app/Contents/MacOS"

    // A crash between marker creation and registration leaves a pending launch that
    // blocks a restarted helper until no station process runs one of that bundle's.
    let prelaunch = try LeaseLedger(socketPath: socket)
    try prelaunch.beginLaunch(directory: one)
    let restarted = try LeaseLedger(socketPath: socket)
    precondition(!restarted.isClean && restarted.state.launching == one)
    expectThrows({ try restarted.beginLaunch(directory: two) }, "pending launch must block launch")
    let running = [app(900, one + "/One", started: 50)]
    precondition(restarted.remaining(in: running) == ["unverified launch of \(one)"])
    expectThrows({ try restarted.clearAfterVerifiedCleanup(processes: running) },
      "a running pending launch must not clear")
    precondition(FileManager.default.fileExists(atPath: marker(socket).path))
    try restarted.clearAfterVerifiedCleanup(processes: [app(901, two + "/Two", started: 50)])
    precondition(restarted.isClean && !FileManager.default.fileExists(atPath: marker(socket).path))

    // Once the launched pid is captured, it remains attributable after macOS moves a
    // signed app into Chromium's code-sign clone directory. The pending record survives
    // a helper restart, refuses both clear paths while that kernel process is live, and
    // clears when the pid has been reused by a different process.
    let chromeDir = "/Applications/Google Chrome.app/Contents/MacOS"
    let cloneExecutable =
      "/private/var/folders/test/com.google.Chrome.code_sign_clone/Google Chrome.app.bundle/Contents/MacOS/Google Chrome"
    let pendingChrome = try LeaseLedger(socketPath: socket)
    try pendingChrome.beginLaunch(directory: chromeDir)
    let clone = app(1700, cloneExecutable, started: 80)
    try pendingChrome.identifyLaunch(clone)
    let restartedChrome = try LeaseLedger(socketPath: socket)
    precondition(restartedChrome.state.launching == chromeDir)
    precondition(restartedChrome.state.launchingIdentity == clone)
    precondition(restartedChrome.remaining(in: [clone]) == ["unverified launch of \(chromeDir)"])
    expectThrows({ try restartedChrome.abandonLaunch(processes: [clone]) },
      "a live cloned launch must not be abandoned")
    expectThrows({ try restartedChrome.clearAfterVerifiedCleanup(processes: [clone]) },
      "a live cloned launch must not clear")
    try restartedChrome.clearAfterVerifiedCleanup(processes: [app(clone.pid, two + "/Two", started: 81)])
    precondition(restartedChrome.isClean)

    // A trampoline hands off to a sibling in the same directory: that process is the
    // launch, and it is what the ledger records and later verifies gone.
    let trampolined = try LeaseLedger(socketPath: socket)
    try trampolined.beginLaunch(directory: one)
    let sibling = app(950, one + "/OneHelper", started: 60)
    expectThrows({ try trampolined.record(sibling) },
      "a launch cannot be recorded before its identity is captured")
    try trampolined.identifyLaunch(sibling)
    expectThrows({ try trampolined.record(app(951, two + "/Two", started: 60)) },
      "another bundle's executable is not this launch")
    try trampolined.record(sibling)
    precondition(trampolined.state.launching == nil && trampolined.state.apps == [sibling])
    precondition(trampolined.remaining(in: [sibling]) == ["pid 950 \(one)/OneHelper"])
    try trampolined.clearAfterVerifiedCleanup(processes: [app(950, one + "/One", started: 61)])
    precondition(trampolined.isClean)

    // A failed launch drops only its own entry, once its bundle's executables are gone.
    let ledger = try LeaseLedger(socketPath: socket)
    try ledger.beginLaunch(directory: one)
    let first = app(101, one + "/One", started: 1)
    try ledger.identifyLaunch(first)
    try ledger.record(first)
    try ledger.beginLaunch(directory: two)
    expectThrows({ try ledger.abandonLaunch(processes: [app(102, two + "/Two", started: 2)]) },
      "a surviving failed launch must stay recorded")
    try ledger.abandonLaunch(processes: [first])
    precondition(ledger.state.launching == nil && ledger.state.apps == [first])
    let data = try Data(contentsOf: marker(socket))
    let object = try JSONSerialization.jsonObject(with: data) as! [String: Any]
    precondition((object["apps"] as? [[String: Any]])?.count == 1 && object["launching"] == nil)
    try ledger.beginLaunch(directory: one)
    let pending = app(104, one + "/One", started: 4)
    try ledger.identifyLaunch(pending)
    expectThrows({ try ledger.record(app(103, two + "/Two", started: 3)) },
      "a launch cannot record a different process")
    try ledger.abandonLaunch(processes: [])

    // Tracked apps survive a restart and clear only once gone by pid and start time;
    // a reused pid with another start time is a different process.
    let reloaded = try LeaseLedger(socketPath: socket)
    precondition(reloaded.state.apps == [first] && !reloaded.isClean)
    precondition(reloaded.entries(excluding: [first]).isEmpty && reloaded.entries().count == 1)
    expectThrows({ try reloaded.clearAfterVerifiedCleanup(processes: [first]) },
      "a live tracked app must not clear")
    try reloaded.clearAfterVerifiedCleanup(processes: [app(101, one + "/One", started: 99)])
    precondition(reloaded.isClean && !FileManager.default.fileExists(atPath: marker(socket).path))

    // A connection's tracked app is matched as a kernel process, even after an exec, and
    // a live process whose executable path is gone round-trips with no executable.
    let unlinked = ProcessIdentity(pid: 300, uid: 502, executable: nil, startSeconds: 9,
      startMicroseconds: 7)
    let identities = try LeaseLedger(socketPath: socket)
    try identities.beginLaunch(directory: one)
    try identities.identifyLaunch(unlinked)
    try identities.record(unlinked)
    let stored = try JSONSerialization.jsonObject(with: Data(contentsOf: marker(socket)))
      as! [String: Any]
    precondition(((stored["apps"] as! [[String: Any]])[0]["executable"]) is NSNull)
    let reread = try LeaseLedger(socketPath: socket)
    precondition(reread.isClean == false && reread.state.apps == [unlinked])
    let execed = ProcessIdentity(pid: 300, uid: 502, executable: one + "/Other", startSeconds: 9,
      startMicroseconds: 7)
    precondition(reread.entries(excluding: [execed]).isEmpty)
    precondition(reread.entries() == ["pid 300 (executable path unavailable)"])
    precondition(reread.remaining(in: [execed]).count == 1)
    // Written owner-only, whatever the umask.
    var info = stat()
    precondition(lstat(marker(socket).path, &info) == 0 && (info.st_mode & 0o777) == 0o600)
    try reread.clearAfterVerifiedCleanup(processes: [])
    precondition(reread.isClean)

    // A failed write changes nothing: memory keeps matching what a restart would read.
    precondition(chmod(root.path, 0o500) == 0)
    let readOnly = try LeaseLedger(socketPath: socket)
    expectThrows({ try readOnly.beginLaunch(directory: one) }, "an unwritable ledger refuses")
    precondition(chmod(root.path, 0o700) == 0)
    precondition(readOnly.isClean && readOnly.state.launching == nil)
    precondition(!FileManager.default.fileExists(atPath: marker(socket).path))
    let leftovers = try FileManager.default.contentsOfDirectory(atPath: root.path)
    precondition(leftovers.isEmpty, "a failed write left \(leftovers)")

    // The ledger is never read through a link, and a write replaces the link itself.
    let target = root.appendingPathComponent("target.json")
    let targetBytes = try JSONSerialization.data(withJSONObject: ["apps": []])
    try targetBytes.write(to: target)
    let writer = try LeaseLedger(socketPath: socket)
    precondition(symlink(target.path, marker(socket).path) == 0)
    let linked = try LeaseLedger(socketPath: socket)
    precondition(!linked.isClean && linked.entries().count == 1)
    try writer.beginLaunch(directory: one)
    let targetAfter = try Data(contentsOf: target)
    precondition(targetAfter == targetBytes)
    precondition(lstat(marker(socket).path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG)
    try writer.abandonLaunch(processes: [])
    try FileManager.default.removeItem(at: target)

    // A ledger the helper cannot read never clears.
    try Data("{\"state\":\"launching\"}".utf8).write(to: marker(socket))
    let unreadable = try LeaseLedger(socketPath: socket)
    precondition(!unreadable.isClean && unreadable.entries().count == 1)
    expectThrows({ try unreadable.beginLaunch(directory: one) }, "unreadable blocks launch")
    expectThrows({ try unreadable.clearAfterVerifiedCleanup(processes: []) },
      "unreadable never clears")
    expectThrows({ try unreadable.abandonLaunch(processes: []) }, "unreadable never abandons")

    // An invalid pending-launch value is corruption, not the absence of a launch.
    // Treating it as nil would let cleanup erase evidence the helper cannot interpret.
    for value in [17, "relative/path"] as [Any] {
      let invalid = try JSONSerialization.data(withJSONObject: ["apps": [], "launching": value])
      try invalid.write(to: marker(socket))
      let invalidLaunch = try LeaseLedger(socketPath: socket)
      precondition(!invalidLaunch.isClean && invalidLaunch.entries().count == 1)
      expectThrows({ try invalidLaunch.clearAfterVerifiedCleanup(processes: []) },
        "an invalid launch marker never clears")
    }
    let wrongExecutable = try JSONSerialization.data(withJSONObject: [
      "apps": [["pid": 5, "uid": 502, "executable": 17, "start_seconds": 1,
        "start_microseconds": 0]],
    ])
    try wrongExecutable.write(to: marker(socket))
    let wrongType = try LeaseLedger(socketPath: socket)
    precondition(!wrongType.isClean)
    print("Ledger tests passed")
  }
}
