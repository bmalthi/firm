import Darwin
import Foundation

/// The durable record of applications the socket service launched and has not yet
/// verified gone; it outlives a helper crash or a failed cleanup.
///
/// Clearing it never terminates anything. It verifies absence against a snapshot of
/// the station account's processes: a recorded app by pid and kernel start time, or a
/// pending launch by its captured pid and kernel start time when available. Before that
/// capture, it uses the bundle's executable directory because a main executable may
/// hand off to a sibling beside it.
///
/// Every change is written before it takes effect, so a failed write leaves the helper's
/// view of the ledger matching the file a restarted helper would read. The file is
/// replaced whole, owner-only, and never read or written through a symbolic link.
final class LeaseLedger {
  struct State: Equatable {
    var apps: [ProcessIdentity] = []
    var launching: String?
    var launchingIdentity: ProcessIdentity?

    var isEmpty: Bool { apps.isEmpty && launching == nil && launchingIdentity == nil }
  }

  private let url: URL
  private(set) var state = State()
  private var unreadable = false

  var apps: [ProcessIdentity] { state.apps }
  var launching: String? { state.launching }
  var launchingIdentity: ProcessIdentity? { state.launchingIdentity }

  init(socketPath: String) throws {
    url = URL(fileURLWithPath: socketPath).deletingLastPathComponent().appendingPathComponent(
      ".firm-station-helper-ledger.json")
    switch Self.contents(of: url.path) {
    case .absent: return
    case .unreadable: unreadable = true
    case .data(let data):
      if let loaded = Self.state(from: data) { state = loaded } else { unreadable = true }
    }
  }

  var isClean: Bool { !unreadable && state.isEmpty }

  /// What the ledger names beyond `owned`, the apps a live connection still tracks. An
  /// owned app is matched as a kernel process, whatever it has since exec'd into.
  func entries(excluding owned: [ProcessIdentity] = []) -> [String] {
    if unreadable { return ["unreadable ledger \(url.path); replace the firm"] }
    return state.apps.filter { app in !owned.contains { $0.isSameProcess(as: app) } }
      .map { "pid \($0.pid) \($0.executableDescription)" }
      + (state.launching.map { ["unverified launch of \($0)"] } ?? [])
  }

  /// Opens a pending launch, named by the bundle's resolved executable directory: which
  /// of a bundle's executables the process ends up running is not known until it runs.
  func beginLaunch(directory: String) throws {
    guard !unreadable, state.launching == nil, state.launchingIdentity == nil else {
      throw HelperError.unavailable(
        "station helper ledger names applications not verified gone: "
          + entries().joined(separator: ", "))
    }
    var next = state
    next.launching = directory
    try commit(next)
  }

  /// Persists the returned PID, UID and kernel start time as soon as they are known.
  /// Code authorization is checked before the process can receive GUI control.
  func identifyLaunch(_ identity: ProcessIdentity) throws {
    guard !unreadable, state.launching != nil, state.launchingIdentity == nil,
      identity.pid > 0, identity.uid > 0,
      identity.startSeconds > 0, identity.startMicroseconds < 1_000_000
    else {
      throw HelperError.operation("launch ledger identity state is invalid")
    }
    var next = state
    next.launchingIdentity = identity
    try commit(next)
  }

  /// Records the process after the caller has authorized its executable for this bundle.
  func record(_ identity: ProcessIdentity) throws {
    guard !unreadable, state.launching != nil, let launchingIdentity = state.launchingIdentity,
      identity.isSameProcess(as: launchingIdentity)
    else {
      throw HelperError.operation("launch ledger state is invalid")
    }
    var next = state
    next.apps.append(identity)
    next.launching = nil
    next.launchingIdentity = nil
    try commit(next)
  }

  /// Drops a failed launch once no station process runs one of that bundle's executables.
  func abandonLaunch(processes: [ProcessIdentity]) throws {
    guard !unreadable else { throw HelperError.operation("launch ledger is unreadable") }
    guard let launching = state.launching else { return }
    guard !pendingLaunchIsRunning(in: processes, directory: launching) else {
      throw HelperError.operation("failed launch of \(launching) is still running")
    }
    var next = state
    next.launching = nil
    next.launchingIdentity = nil
    try commit(next)
  }

  /// Entries still running in `processes`, the station account's current processes.
  func remaining(in processes: [ProcessIdentity]) -> [String] {
    if unreadable { return entries() }
    let running = state.apps.filter { app in processes.contains { $0.isSameProcess(as: app) } }
      .map { "pid \($0.pid) \($0.executableDescription)" }
    guard let launching = state.launching,
      pendingLaunchIsRunning(in: processes, directory: launching)
    else {
      return running
    }
    return running + ["unverified launch of \(launching)"]
  }

  private func pendingLaunchIsRunning(in processes: [ProcessIdentity], directory: String) -> Bool {
    if let launchingIdentity = state.launchingIdentity,
      processes.contains(where: { $0.isSameProcess(as: launchingIdentity) })
    {
      return true
    }
    return processes.contains(where: { isBundleExecutable($0.executable, in: directory) })
  }

  func clearAfterVerifiedCleanup(processes: [ProcessIdentity]) throws {
    let running = remaining(in: processes)
    guard running.isEmpty else {
      throw HelperError.operation(
        "applications are still running: \(running.joined(separator: ", "))")
    }
    try commit(State())
  }

  /// Writes `next`, then adopts it. A failed write leaves the current state in force.
  private func commit(_ next: State) throws {
    try write(next)
    state = next
  }

  private func write(_ next: State) throws {
    guard !next.isEmpty else {
      guard unlink(url.path) == 0 || errno == ENOENT else {
        throw HelperError.operation("could not remove the launch ledger")
      }
      return
    }
    var object: [String: Any] = ["apps": next.apps.map { Self.dictionary(from: $0) }]
    if let launching = next.launching { object["launching"] = launching }
    if let launchingIdentity = next.launchingIdentity {
      object["launching_identity"] = Self.dictionary(from: launchingIdentity)
    }
    let data = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    // A fresh owner-only file beside the ledger, renamed over it: a reader sees the old
    // ledger or the new one, never a partial write, and no link is ever followed.
    let temporary = url.path + ".\(UUID().uuidString.lowercased()).tmp"
    let descriptor = open(
      temporary, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, mode_t(0o600))
    guard descriptor >= 0 else {
      throw HelperError.operation(
        "could not create the launch ledger: \(String(cString: strerror(errno)))")
    }
    var renamed = false
    defer { if !renamed { _ = unlink(temporary) } }
    let complete = data.withUnsafeBytes { buffer -> Bool in
      var offset = 0
      while offset < buffer.count {
        let count = Darwin.write(descriptor, buffer.baseAddress! + offset, buffer.count - offset)
        if count < 0, errno == EINTR { continue }
        guard count > 0 else { return false }
        offset += count
      }
      return true
    }
    let synced = complete && fchmod(descriptor, 0o600) == 0 && fsync(descriptor) == 0
    guard close(descriptor) == 0, synced else {
      throw HelperError.operation("could not write the launch ledger")
    }
    guard rename(temporary, url.path) == 0 else {
      throw HelperError.operation(
        "could not replace the launch ledger: \(String(cString: strerror(errno)))")
    }
    renamed = true
  }

  private enum Contents {
    case absent
    case unreadable
    case data(Data)
  }

  /// The ledger file's bytes, read without following a link at its own name.
  private static func contents(of path: String) -> Contents {
    let descriptor = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    guard descriptor >= 0 else { return errno == ENOENT ? .absent : .unreadable }
    defer { close(descriptor) }
    var info = stat()
    guard fstat(descriptor, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
      info.st_size <= 1 << 20
    else { return .unreadable }
    var data = Data()
    var buffer = [UInt8](repeating: 0, count: 16_384)
    while true {
      let count = read(descriptor, &buffer, buffer.count)
      if count < 0, errno == EINTR { continue }
      guard count >= 0 else { return .unreadable }
      if count == 0 { return .data(data) }
      data.append(contentsOf: buffer[0..<count])
      guard data.count <= 1 << 20 else { return .unreadable }
    }
  }

  /// The state a ledger file names, or nil when any part of it cannot be interpreted.
  private static func state(from data: Data) -> State? {
    guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
      let entries = object["apps"] as? [[String: Any]]
    else { return nil }
    var state = State()
    for entry in entries {
      guard let identity = identity(from: entry) else { return nil }
      state.apps.append(identity)
    }
    if let value = object["launching"] {
      // An invalid pending-launch value is corruption, not the absence of a launch.
      guard let value = value as? String, value.hasPrefix("/") else { return nil }
      state.launching = value
    }
    if let value = object["launching_identity"] {
      guard state.launching != nil, let entry = value as? [String: Any],
        let identity = identity(from: entry)
      else { return nil }
      state.launchingIdentity = identity
    }
    return state
  }

  private static func identity(from entry: [String: Any]) -> ProcessIdentity? {
    guard let pid = entry["pid"] as? Int, let uid = entry["uid"] as? Int,
      let seconds = entry["start_seconds"] as? UInt64,
      let microseconds = entry["start_microseconds"] as? UInt64,
      let pid = pid_t(exactly: pid), let uid = uid_t(exactly: uid),
      pid > 0, uid > 0, seconds > 0, microseconds < 1_000_000
    else { return nil }
    // An executable is absent or null for a live process whose path was unavailable.
    let raw = entry["executable"]
    let executable = raw as? String
    guard executable != nil || raw == nil || raw is NSNull else { return nil }
    return ProcessIdentity(pid: pid, uid: uid, executable: executable,
      startSeconds: seconds, startMicroseconds: microseconds)
  }

  private static func dictionary(from identity: ProcessIdentity) -> [String: Any] {
    [
      "pid": Int(identity.pid), "uid": Int(identity.uid),
      "executable": identity.executable.map { $0 as Any } ?? NSNull(),
      "start_seconds": identity.startSeconds, "start_microseconds": identity.startMicroseconds,
    ]
  }
}
