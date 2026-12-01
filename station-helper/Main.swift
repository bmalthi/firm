import AppKit
import Darwin
import Foundation

/// The operations a connection serves. StationHelper is the one implementation; tests
/// serve the socket protocol from a stand-in without a desktop session.
@MainActor protocol StationHelperServing: AnyObject {
  func beginConnection()
  func status() -> [String: Any]
  func bindLease(_ requested: LeaseBinding) throws -> [String: Any]
  func launch(path: String, mode: AppLaunchMode) async throws -> [String: Any]
  func release() async throws -> [String: Any]
  func listApps() throws -> [String: Any]
  func listWindows(pid: pid_t?) async throws -> [String: Any]
  func inspect(pid: pid_t, depth: Int, maximum: Int, handle: String?) async throws
    -> [String: Any]
  func action(pid: pid_t, handle: String, action: String) throws -> [String: Any]
  func focus(pid: pid_t, handle: String) throws -> [String: Any]
  func type(pid: pid_t, text: String, handle: String?) async throws -> [String: Any]
  func pressKey(pid: pid_t, keyCode: Int, modifiers: [String]) async throws -> [String: Any]
  func capture(pid: pid_t, windowID: CGWindowID) async throws -> [String: Any]
  func click(
    pid: pid_t, windowID: CGWindowID, point: CGPoint, button: String, modifiers: [String],
    hold: Int
  ) async throws -> [String: Any]
  func drag(
    pid: pid_t, windowID: CGWindowID, from: CGPoint, to: CGPoint, modifiers: [String], hold: Int,
    duration: Int?
  ) async throws -> [String: Any]
  func scroll(
    pid: pid_t, windowID: CGWindowID, point: CGPoint, deltaX: Int, deltaY: Int, modifiers: [String]
  ) async throws -> [String: Any]
  func tapSequence(pid: pid_t, windowID: CGWindowID, taps: [Tap]) async throws -> [String: Any]
}

@MainActor final class JSONServer {
  let helper: StationHelperServing
  let output: FileHandle
  private var pending: [[String: Any]] = []
  private var running = false
  private var closing: (() -> Void)?
  private var current: Task<Void, Never>?
  private var disconnectStarted = false
  private var deadlineTask: Task<Void, Never>?
  var onWriteFailure: (() -> Void)?
  init(helper: StationHelperServing, output: FileHandle) {
    self.helper = helper
    self.output = output
  }
  /// Whether the connection is ending; its reader stops feeding it requests.
  var isDisconnecting: Bool { disconnectStarted }
  func enqueue(_ request: [String: Any]) {
    guard !disconnectStarted, closing == nil else { return }
    guard pending.count < 64 else {
      write([
        "id": request["id"] as Any, "ok": false,
        "error": ["code": "busy", "message": "request queue is full"],
      ])
      return
    }
    pending.append(request)
    if !running { next() }
  }
  /// Ends this connection without releasing the lease binding: its applications stay
  /// open and the next connection presenting the same
  /// binding adopts them. Only a release, on request or through the lease's release,
  /// closes them.
  func disconnected(_ done: @escaping () -> Void) {
    guard !disconnectStarted else { return }
    disconnectStarted = true
    deadlineTask?.cancel()
    deadlineTask = nil
    pending.removeAll()
    current?.cancel()
    closing = done
    finishIfIdle()
  }
  private func finishIfIdle() {
    guard !running, pending.isEmpty, let done = closing else { return }
    closing = nil
    done()
  }
  private func next() {
    guard !pending.isEmpty else {
      running = false
      finishIfIdle()
      return
    }
    running = true
    let request = pending.removeFirst()
    // Strong on purpose: the request must finish and call next(), or a disconnect waiting
    // in finishIfIdle never completes. Clearing `current` ends the cycle.
    let task = Task { @MainActor in
      self.write(await self.process(request))
      self.current = nil
      self.next()
    }
    current = task
  }
  private func process(_ request: [String: Any]) async -> [String: Any] {
    let id = request["id"]
    func ok(_ result: [String: Any]) -> [String: Any] {
      ["id": id as Any, "ok": true, "result": result]
    }
    func fail(_ error: Error) -> [String: Any] {
      let e = error as? HelperError
      return [
        "id": id as Any, "ok": false,
        "error": ["code": e?.code ?? "operation_failed", "message": String(describing: error)],
      ]
    }
    do {
      try Task.checkCancellation()
      guard let op = request["op"] as? String else { throw HelperError.invalid("op is required") }
      // Input is a bounded interactive activity. A windowless helper otherwise leaves
      // its timers and WindowServer IPC subject to background scheduling delays.
      let activity = ["type_text", "press_key", "click", "drag", "scroll", "tap_sequence"].contains(op)
        ? ProcessInfo.processInfo.beginActivity(
          options: [.userInitiated, .latencyCritical], reason: "Deliver leased desktop input")
        : nil
      defer { if let activity { ProcessInfo.processInfo.endActivity(activity) } }
      switch op {
      case "status": return ok(helper.status())
      case "bind_lease":
        let duration = try optionalBoundedInteger(
          request, "duration_seconds", default: 1800, 1...3600)
        let result = try helper.bindLease(
          LeaseBinding(
            firmID: try string(request, "firm_id"), roleID: try string(request, "role_id"),
            leaseID: try string(request, "lease_id")))
        // A rebind restarts the connection's deadline rather than adding a second one.
        deadlineTask?.cancel()
        deadlineTask = Task { @MainActor [weak self] in
          do { try await Task.sleep(for: .seconds(duration)) } catch { return }
          self?.onWriteFailure?()
        }
        return ok(result)
      case "launch_app":
        return ok(try await helper.launch(
          path: try string(request, "path"), mode: try AppLaunchMode.parse(request["launch_mode"])))
      case "release":
        let result = try await helper.release()
        deadlineTask?.cancel()
        deadlineTask = nil
        return ok(result)
      case "list_apps": return ok(try helper.listApps())
      case "list_windows":
        return ok(try await helper.listWindows(pid: try optionalPID(request)))
      case "inspect_ax":
        return ok(
          try await helper.inspect(
            pid: try pid(request),
            depth: try optionalBoundedInteger(request, "depth", default: 3, 0...8),
            maximum: try optionalBoundedInteger(request, "max_elements", default: 100, 1...500),
            handle: try optionalString(request, "handle")))
      case "action":
        return ok(
          try helper.action(
            pid: try pid(request), handle: try string(request, "handle"),
            action: try string(request, "action")))
      case "focus":
        return ok(try helper.focus(pid: try pid(request), handle: try string(request, "handle")))
      case "type_text":
        return ok(
          try await helper.type(
            pid: try pid(request), text: try string(request, "text"),
            handle: try optionalString(request, "handle")))
      case "press_key":
        return ok(try await helper.pressKey(
          pid: try pid(request), keyCode: integer(request, "key_code"),
          modifiers: try modifierNames(request)))
      case "capture_window":
        return ok(try await helper.capture(pid: try pid(request), windowID: try windowID(request)))
      case "click":
        return ok(
          try await helper.click(
            pid: try pid(request), windowID: try windowID(request),
            point: try point(request, "x", "y"),
            button: try optionalString(request, "button") ?? "left",
            modifiers: try modifierNames(request),
            hold: try milliseconds(request, "hold_ms", 0...10_000) ?? 0))
      case "drag":
        return ok(
          try await helper.drag(
            pid: try pid(request), windowID: try windowID(request),
            from: try point(request, "from_x", "from_y"), to: try point(request, "to_x", "to_y"),
            modifiers: try modifierNames(request),
            hold: try milliseconds(request, "hold_ms", 0...10_000) ?? 0,
            duration: try milliseconds(request, "duration_ms", 50...10_000)))
      case "scroll":
        return ok(
          try await helper.scroll(
            pid: try pid(request), windowID: try windowID(request),
            point: try point(request, "x", "y"),
            deltaX: try optionalInteger(request, "delta_x") ?? 0,
            deltaY: try optionalInteger(request, "delta_y") ?? 0,
            modifiers: try modifierNames(request)))
      case "tap_sequence":
        return ok(
          try await helper.tapSequence(
            pid: try pid(request), windowID: try windowID(request), taps: try taps(request)))
      default: throw HelperError.invalid("unknown operation")
      }
    } catch { return fail(error) }
  }
  private func write(_ object: [String: Any]) {
    guard !disconnectStarted else { return }
    let fallback: [String: Any] = [
      "id": object["id"] as Any, "ok": false,
      "error": [
        "code": "serialization_failed", "message": "response could not be encoded as JSON",
      ],
    ]
    guard var response = encodedJSON(object) ?? encodedJSON(fallback) else { return }
    response.append(10)
    do {
      try output.write(contentsOf: response)
    } catch {
      onWriteFailure?()
    }
  }
}

/// `object` as JSON, or nil when it holds something JSON cannot carry. JSONSerialization
/// raises an Objective-C exception for such an object (NaN, infinity, a non-JSON type),
/// which `try?` does not catch and which aborts the helper, so it is checked first.
func encodedJSON(_ object: [String: Any]) -> Data? {
  guard JSONSerialization.isValidJSONObject(object) else { return nil }
  return try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
}

func pid(_ r: [String: Any]) throws -> pid_t {
  let v = try integer(r, "pid")
  guard v > 0, v <= Int(Int32.max) else { throw HelperError.invalid("pid must be positive") }
  return pid_t(v)
}
/// A pid, or nil when absent or null.
func optionalPID(_ r: [String: Any]) throws -> pid_t? {
  guard let raw = r["pid"], !(raw is NSNull) else { return nil }
  return try pid(r)
}
func windowID(_ r: [String: Any]) throws -> CGWindowID {
  let value = try integer(r, "window_id")
  guard value >= 0, value <= Int(UInt32.max) else {
    throw HelperError.invalid("window_id must be an unsigned 32-bit integer")
  }
  return CGWindowID(value)
}
@MainActor func feed(_ data: Data, buffer: inout Data, server: JSONServer) -> Bool {
  // An ending connection takes no more requests; its reader stops.
  guard !server.isDisconnecting else { return false }
  var framer = RequestFramer(buffer: buffer)
  guard let frames = framer.append(data) else { return false }
  buffer = framer.pending
  for frame in frames {
    switch frame {
    case .request(let request): server.enqueue(request)
    case .malformed: server.enqueue(["op": "__invalid__"])
    }
  }
  return true
}

/// Serves one authenticated connection at a time from the helper's listening socket.
///
/// The accept thread owns each connection: it holds the JSONServer and the descriptor,
/// and closes the descriptor only after the server has finished and the reader thread
/// has returned, so no thread ever reads or writes a closed or reused descriptor. Only
/// the accept thread waits. The reader hops to the main queue synchronously for every
/// read, so a wait on the main actor would deadlock against it.
final class SocketServer: @unchecked Sendable {
  let control: uid_t
  let helper: StationHelperServing
  private let endpoint: UnixSocketListener
  private var listener: Int32 { endpoint.descriptor }
  /// Written by `stop()` to wake the accept thread from poll.
  private let wake: (read: Int32, write: Int32)
  private let lock = NSLock()
  private var stopping = false
  private let stopped = DispatchSemaphore(value: 0)

  init(endpoint: UnixSocketListener, control: uid_t, helper: StationHelperServing) throws {
    var descriptors: [Int32] = [-1, -1]
    guard pipe(&descriptors) == 0 else { throw HelperError.operation("cannot create wake pipe") }
    for descriptor in descriptors { _ = fcntl(descriptor, F_SETFD, FD_CLOEXEC) }
    self.wake = (descriptors[0], descriptors[1])
    self.endpoint = endpoint
    self.control = control
    self.helper = helper
  }

  deinit {
    close(wake.read)
    close(wake.write)
  }

  func run() {
    DispatchQueue.global(qos: .userInitiated).async { [self] in
      defer { stopped.signal() }
      while let client = nextClient() { serve(client) }
    }
  }

  /// Stops accepting once the current connection ends. Returns whether the accept thread
  /// finished within `timeout`; call it off the main thread, which a connection needs.
  func stop(timeout: DispatchTimeInterval = .seconds(10)) -> Bool {
    lock.lock()
    stopping = true
    lock.unlock()
    var byte: UInt8 = 0
    _ = Darwin.write(wake.write, &byte, 1)
    return stopped.wait(timeout: .now() + timeout) == .success
  }

  private var isStopping: Bool {
    lock.lock()
    defer { lock.unlock() }
    return stopping
  }

  /// The next connection from the control account, or nil once stopping.
  private func nextClient() -> Int32? {
    while !isStopping {
      var descriptors = [
        pollfd(fd: listener, events: Int16(POLLIN), revents: 0),
        pollfd(fd: wake.read, events: Int16(POLLIN), revents: 0),
      ]
      let ready = poll(&descriptors, 2, -1)
      if ready < 0, errno == EINTR { continue }
      guard !isStopping else { return nil }
      guard ready > 0, descriptors[0].revents & Int16(POLLIN) != 0 else {
        // Back off rather than spin on a persistent poll error.
        usleep(100_000)
        continue
      }
      let client = accept(listener, nil, nil)
      guard client >= 0 else {
        // The peer gave up, or descriptors ran out: retry, backing off from the latter.
        if errno != EINTR, errno != ECONNABORTED, errno != EAGAIN { usleep(100_000) }
        continue
      }
      // Launched applications must not inherit a connection to the control account.
      guard fcntl(client, F_SETFD, FD_CLOEXEC) == 0,
        isControlAccountPeer(client, control: control), setSocketSendTimeout(client)
      else {
        close(client)
        continue
      }
      return client
    }
    return nil
  }

  private func serve(_ client: Int32) {
    let serverDone = DispatchSemaphore(value: 0)
    let readerDone = DispatchSemaphore(value: 0)
    let finish: @Sendable () -> Void = { serverDone.signal() }
    let server: JSONServer = DispatchQueue.main.sync {
      MainActor.assumeIsolated {
        helper.beginConnection()
        let server = JSONServer(
          helper: helper, output: FileHandle(fileDescriptor: client, closeOnDealloc: false))
        server.onWriteFailure = { [weak server] in server?.disconnected(finish) }
        return server
      }
    }
    readSocket(client, server: server, done: finish, finished: { readerDone.signal() })
    serverDone.wait()
    // Wakes a reader still blocked in recv; the descriptor stays open until it returns.
    shutdown(client, SHUT_RDWR)
    readerDone.wait()
    close(client)
    withExtendedLifetime(server) {}
  }
}

func setSocketSendTimeout(_ socket: Int32) -> Bool {
  var timeout = timeval(tv_sec: 3, tv_usec: 0)
  return withUnsafePointer(to: &timeout) {
    setsockopt(socket, SOL_SOCKET, SO_SNDTIMEO, $0, socklen_t(MemoryLayout<timeval>.size)) == 0
  }
}

/// Feeds `server` what arrives on `fd` until the peer closes, the framing fails or the
/// server is disconnecting, then disconnects it with `done` and calls `finished` as its
/// last use of `fd`.
func readSocket(
  _ fd: Int32, server: JSONServer, done: @escaping @Sendable () -> Void,
  finished: @escaping @Sendable () -> Void
) {
  DispatchQueue.global(qos: .userInitiated).async {
    defer { finished() }
    var buffer = Data()
    var bytes = [UInt8](repeating: 0, count: 4096)
    while true {
      let count = recv(fd, &bytes, bytes.count, 0)
      if count < 0, errno == EINTR { continue }
      if count <= 0 { break }
      let input = Data(bytes[0..<Int(count)])
      var valid = true
      DispatchQueue.main.sync {
        MainActor.assumeIsolated { valid = feed(input, buffer: &buffer, server: server) }
      }
      if !valid { break }
    }
    DispatchQueue.main.async { server.disconnected(done) }
  }
}

#if !TESTING
@main enum Main {
  @MainActor static func main() {
    do {
      _ = signal(SIGPIPE, SIG_IGN)
      let args = Array(CommandLine.arguments.dropFirst())
      if args.first == "--verify-peer" {
        let accounts = try StationAccounts.load()
        guard args.count == 3, let descriptor = Int32(args[1]), descriptor >= 0,
          let station = uid_t(args[2]), accounts.contains(station),
          getuid() == accounts.control, let executable = Bundle.main.executableURL else { exit(2) }
        try verifyHelperPeer(descriptor, station: station, executable: executable)
        return
      }
      guard args.count == 2, args[0] == "--socket" else {
        FileHandle.standardError.write(Data(
          "usage: FirmStationHelper --socket <path> | --verify-peer <descriptor> <station-uid>\n"
            .utf8))
        exit(2)
      }
      let config = try Configuration.load()
      let app = NSApplication.shared
      app.setActivationPolicy(.accessory)
      let endpoint = try UnixSocketListener(path: args[1], station: config.stationUID)
      let helper = StationHelper(config: config, ledger: try LeaseLedger(socketPath: args[1]))
      let socket = try SocketServer(endpoint: endpoint, control: config.controlUID, helper: helper)
      socket.run()
      withExtendedLifetime(socket) { app.run() }
    } catch {
      let object: [String: Any] = [
        "ok": false, "error": ["code": "not_configured", "message": String(describing: error)],
      ]
      let data = try! JSONSerialization.data(withJSONObject: object)
      FileHandle.standardOutput.write(data)
      FileHandle.standardOutput.write(Data("\n".utf8))
      exit(2)
    }
  }
}
#endif
