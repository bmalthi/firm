import AppKit
import Darwin
import Foundation

// Main.swift's socket protocol, served from a stand-in helper: a real listening socket,
// the real accept and reader threads and the real JSONServer, without a desktop session.

// StationHelper.swift normally supplies this error type.
enum HelperError: Error, CustomStringConvertible {
  case invalid(String), unavailable(String), operation(String)
  var description: String {
    switch self {
    case .invalid(let text), .unavailable(let text), .operation(let text): return text
    }
  }
  var code: String {
    switch self {
    case .invalid: return "invalid_request"
    case .unavailable: return "not_ready"
    case .operation: return "operation_failed"
    }
  }
}

struct TestFailure: Error, CustomStringConvertible {
  let description: String
}

func check(_ condition: Bool, _ message: @autoclosure () -> String) throws {
  if !condition { throw TestFailure(description: message()) }
}

/// Records what each operation was asked for, as text the test thread can compare.
@MainActor final class StandInHelper: StationHelperServing {
  var calls: [String] = []
  var connections = 0
  var launchCancelled = false

  func beginConnection() { connections += 1 }
  func status() -> [String: Any] { ["ready": true, "lease_bound": false] }
  func bindLease(_ requested: LeaseBinding) throws -> [String: Any] {
    calls.append("bind \(requested.leaseID)")
    return ["lease_bound": true, "adopted": false]
  }
  func launch(path: String, mode: AppLaunchMode) async throws -> [String: Any] {
    // Holds the connection until its request is cancelled.
    do { try await Task.sleep(for: .seconds(30)) } catch {
      launchCancelled = true
      throw error
    }
    return [:]
  }
  func release() async throws -> [String: Any] { ["clean": true] }
  // Not representable as JSON: the server must answer instead of aborting.
  func listApps() throws -> [String: Any] { ["apps": [Double.nan]] }
  func listWindows(pid: pid_t?) async throws -> [String: Any] {
    calls.append("windows \(pid.map(String.init) ?? "all")")
    return ["windows": []]
  }
  func inspect(pid: pid_t, depth: Int, maximum: Int, handle: String?) async throws
    -> [String: Any]
  {
    calls.append("inspect \(pid) \(depth) \(maximum) \(handle ?? "root")")
    return ["count": 0]
  }
  func action(pid: pid_t, handle: String, action: String) throws -> [String: Any] { [:] }
  func focus(pid: pid_t, handle: String) throws -> [String: Any] { [:] }
  func type(pid: pid_t, text: String, handle: String?) async throws -> [String: Any] {
    calls.append("type \(text) \(handle ?? "focused")")
    return [:]
  }
  func pressKey(pid: pid_t, keyCode: Int, modifiers: [String]) async throws -> [String: Any] {
    [:]
  }
  func capture(pid: pid_t, windowID: CGWindowID) async throws -> [String: Any] { [:] }
  func click(
    pid: pid_t, windowID: CGWindowID, point: CGPoint, button: String, modifiers: [String],
    hold: Int
  ) async throws -> [String: Any] {
    calls.append("click \(button) \(hold)")
    return [:]
  }
  func drag(
    pid: pid_t, windowID: CGWindowID, from: CGPoint, to: CGPoint, modifiers: [String], hold: Int,
    duration: Int?
  ) async throws -> [String: Any] { [:] }
  func scroll(
    pid: pid_t, windowID: CGWindowID, point: CGPoint, deltaX: Int, deltaY: Int, modifiers: [String]
  ) async throws -> [String: Any] { [:] }
  func tapSequence(pid: pid_t, windowID: CGWindowID, taps: [Tap]) async throws -> [String: Any] {
    [:]
  }
}

func onMain<T: Sendable>(_ body: @MainActor () -> T) -> T {
  DispatchQueue.main.sync { MainActor.assumeIsolated(body) }
}

/// One client connection, read with a five-second timeout.
final class Client {
  let fd: Int32
  private var buffer = Data()

  init(_ path: String) throws {
    fd = socket(AF_UNIX, SOCK_STREAM, 0)
    try check(fd >= 0, "socket failed")
    var address = sockaddr_un()
    address.sun_family = sa_family_t(AF_UNIX)
    withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: Array(path.utf8) + [0]) }
    let connected = withUnsafePointer(to: &address) {
      $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
        connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
      }
    }
    var timeout = timeval(tv_sec: 5, tv_usec: 0)
    _ = setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))
    try check(connected == 0, "connect failed: \(String(cString: strerror(errno)))")
  }

  deinit { close(fd) }

  func send(_ text: String) throws {
    let bytes = Array(text.utf8)
    try check(Darwin.send(fd, bytes, bytes.count, 0) == bytes.count, "send failed")
  }

  func send(_ request: [String: Any]) throws {
    let data = try JSONSerialization.data(withJSONObject: request)
    try send(String(decoding: data, as: UTF8.self) + "\n")
  }

  /// The next reply, or nil once the server has closed the connection.
  func reply() throws -> [String: Any]? {
    var bytes = [UInt8](repeating: 0, count: 4096)
    while true {
      if let end = buffer.firstIndex(of: 10) {
        let line = buffer.prefix(upTo: end)
        buffer.removeSubrange(...end)
        return try JSONSerialization.jsonObject(with: line) as? [String: Any]
      }
      let count = recv(fd, &bytes, bytes.count, 0)
      if count == 0 { return nil }
      try check(count > 0, "no reply within five seconds")
      buffer.append(contentsOf: bytes[0..<count])
    }
  }

  func call(_ request: [String: Any]) throws -> [String: Any] {
    try send(request)
    guard let answer = try reply() else { throw TestFailure(description: "connection closed") }
    return answer
  }
}

func errorCode(_ reply: [String: Any]) -> String? {
  (reply["error"] as? [String: Any])?["code"] as? String
}

let binding: [String: Any] = ["firm_id": "firm", "role_id": "role", "lease_id": "lease"]

func runTests() throws {
  let root = "/private/tmp/firm-main-\(UUID().uuidString.prefix(8))"
  try FileManager.default.createDirectory(atPath: root, withIntermediateDirectories: false)
  try check(chmod(root, 0o755) == 0, "chmod failed")
  defer { try? FileManager.default.removeItem(atPath: root) }
  let path = root + "/station.sock"
  let helper = onMain { StandInHelper() }
  let endpoint = try UnixSocketListener(path: path, station: getuid())
  let server = try SocketServer(endpoint: endpoint, control: getuid(), helper: helper)
  server.run()

  // Requests are answered in order, several to a write.
  do {
    let client = try Client(path)
    try client.send(#"{"id":1,"op":"status"}"# + "\n" + #"{"id":2,"op":"nope"}"# + "\n")
    let status = try client.reply()
    try check(status?["id"] as? Int == 1 && status?["ok"] as? Bool == true, "status: \(status as Any)")
    let unknown = try client.reply()
    try check(unknown?["id"] as? Int == 2 && errorCode(unknown ?? [:]) == "invalid_request",
      "unknown operation: \(unknown as Any)")
    // A frame that is not a JSON object is answered, with no id to echo.
    try client.send("not json\n")
    let malformed = try client.reply()
    try check(malformed?["id"] is NSNull && errorCode(malformed ?? [:]) == "invalid_request",
      "malformed frame: \(malformed as Any)")
    // A result JSON cannot carry is reported, not an Objective-C exception that aborts.
    let unencodable = try client.call(["id": 3, "op": "list_apps"])
    try check(unencodable["id"] as? Int == 3 && errorCode(unencodable) == "serialization_failed",
      "NaN result: \(unencodable)")

    // Optional arguments default when absent or null; present, they are checked.
    _ = try client.call(["id": 4, "op": "inspect_ax", "pid": 7, "depth": NSNull()])
    _ = try client.call(["id": 5, "op": "inspect_ax", "pid": 7, "depth": 8, "max_elements": 500,
      "handle": "h"])
    for bad in [["depth": 9], ["max_elements": 0], ["depth": 2.5], ["handle": ""], ["handle": 1]]
      as [[String: Any]]
    {
      let refused = try client.call(
        ["id": 6, "op": "inspect_ax", "pid": 7].merging(bad) { $1 })
      try check(errorCode(refused) == "invalid_request", "inspect_ax \(bad) was accepted")
    }
    _ = try client.call(["id": 7, "op": "list_windows", "pid": NSNull()])
    _ = try client.call(["id": 8, "op": "list_windows", "pid": 9])
    _ = try client.call(["id": 9, "op": "type_text", "pid": 7, "text": "hi", "handle": NSNull()])
    let typedBadHandle = try client.call(
      ["id": 10, "op": "type_text", "pid": 7, "text": "hi", "handle": 4])
    try check(errorCode(typedBadHandle) == "invalid_request", "type_text took a numeric handle")
    _ = try client.call(
      ["id": 11, "op": "click", "pid": 7, "window_id": 1, "x": 1.5, "y": 2, "hold_ms": NSNull()])
    let clickBadButton = try client.call(
      ["id": 12, "op": "click", "pid": 7, "window_id": 1, "x": 1, "y": 2, "button": 2])
    try check(errorCode(clickBadButton) == "invalid_request", "click took a numeric button")
    let bound = try client.call(
      ["id": 13, "op": "bind_lease", "duration_seconds": NSNull()].merging(binding) { $1 })
    try check(bound["ok"] as? Bool == true, "bind_lease with null duration: \(bound)")
    let calls = onMain { helper.calls }
    try check(calls == [
      "inspect 7 3 100 root", "inspect 7 8 500 h", "windows all", "windows 9", "type hi focused",
      "click left 0", "bind lease",
    ], "operations received \(calls)")
  }

  // A rebind replaces the connection's deadline; the first one no longer ends it.
  do {
    let client = try Client(path)
    let first = try client.call(
      ["id": 1, "op": "bind_lease", "duration_seconds": 1].merging(binding) { $1 })
    try check(first["ok"] as? Bool == true, "first bind: \(first)")
    _ = try client.call(
      ["id": 2, "op": "bind_lease", "duration_seconds": 3600].merging(binding) { $1 })
    usleep(1_600_000)
    let after = try client.call(["id": 3, "op": "status"])
    try check(after["ok"] as? Bool == true, "the replaced deadline ended the connection")
  }

  // A lease's deadline ends its connection.
  do {
    let client = try Client(path)
    _ = try client.call(
      ["id": 1, "op": "bind_lease", "duration_seconds": 1].merging(binding) { $1 })
    let clock = ContinuousClock()
    let start = clock.now
    try check(try client.reply() == nil, "the deadline did not close the connection")
    try check(clock.now - start < .seconds(3), "the deadline closed the connection late")
  }

  // A client that sends and leaves at once never strands the accept thread, however
  // early its connection's server is done. The burst stays inside the listen backlog.
  for index in 0..<12 {
    let client = try Client(path)
    try client.send(#"{"id":1,"op":"status"}"# + "\n")
    if index % 2 == 0 { shutdown(client.fd, SHUT_WR) }
  }
  let afterBurst = try Client(path).call(["id": 1, "op": "status"])
  try check(afterBurst["ok"] as? Bool == true, "server stopped serving after quick clients")

  // Disconnecting cancels the running request, and the next connection is served.
  do {
    let client = try Client(path)
    try client.send(["id": 1, "op": "launch_app", "path": "/Applications/Slow.app"])
    usleep(200_000)
  }
  let clock = ContinuousClock()
  let start = clock.now
  let next = try Client(path).call(["id": 2, "op": "status"])
  try check(next["ok"] as? Bool == true, "status after a cancelled request: \(next)")
  try check(clock.now - start < .seconds(2), "the next connection waited on a cancelled request")
  try check(onMain { helper.launchCancelled }, "the disconnected request was not cancelled")

  let connections = onMain { helper.connections }
  try check(connections >= 6, "only \(connections) connections began")
  try check(server.stop(), "the accept thread did not stop")
  withExtendedLifetime(endpoint) {}
}

@main enum MainTests {
  static func main() {
    _ = signal(SIGPIPE, SIG_IGN)
    DispatchQueue.global().async {
      do {
        try runTests()
        print("Main socket protocol tests passed")
        exit(0)
      } catch {
        FileHandle.standardError.write(Data("Main tests failed: \(error)\n".utf8))
        exit(1)
      }
    }
    dispatchMain()
  }
}
