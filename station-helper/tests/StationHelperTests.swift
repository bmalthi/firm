import ApplicationServices
import CoreGraphics
import Darwin
import Foundation

// StationHelper's lease lifecycle against a substitute process table, plus the pieces it
// is built from: the handle store, the LaunchServices reply and the input helpers. None
// of it needs a desktop session or a launched application.

func expectThrows(_ message: String, _ work: () throws -> Void) {
  do {
    try work()
    fatalError("expected error: \(message)")
  } catch {}
}

func expectThrows(_ message: String, _ work: () async throws -> Void) async {
  do {
    try await work()
    fatalError("expected error: \(message)")
  } catch {}
}

/// The station's processes as the substitute runtime reports them. Each process stops on
/// the first signal or AppKit request it honours.
@MainActor final class ProcessTable {
  enum Stops { case onTerminate, onSIGTERM, onSIGKILL, never }
  var processes: [pid_t: (identity: ProcessIdentity, stops: Stops)] = [:]
  /// Pids AppKit lists as applications.
  var applications: Set<pid_t> = []
  var events: [String] = []
  var sleeps = 0
  var cancelledSleeps = 0

  func add(_ identity: ProcessIdentity, stops: Stops, application: Bool = true) {
    processes[identity.pid] = (identity, stops)
    if application { applications.insert(identity.pid) }
  }

  private func stop(_ pid: pid_t, when stops: Stops) {
    if processes[pid]?.stops == stops {
      processes[pid] = nil
      applications.remove(pid)
    }
  }

  var runtime: StationRuntime {
    StationRuntime(
      requireSession: { _ in },
      identify: { [unowned self] in self.processes[$0]?.identity },
      stationProcesses: { [unowned self] in self.processes.values.map(\.identity) },
      terminateApplication: { [unowned self] pid in
        guard self.applications.contains(pid) else { return false }
        self.events.append("terminate \(pid)")
        self.stop(pid, when: .onTerminate)
        return true
      },
      signal: { [unowned self] pid, signal in
        self.events.append("signal \(pid) \(signal)")
        self.stop(pid, when: signal == SIGTERM ? .onSIGTERM : signal == SIGKILL ? .onSIGKILL : .never)
      },
      sleepUninterrupted: { [unowned self] _ in
        self.sleeps += 1
        if Task.isCancelled { self.cancelledSleeps += 1 }
      })
  }
}

func identity(_ pid: pid_t, started: UInt64 = 100) -> ProcessIdentity {
  ProcessIdentity(pid: pid, uid: getuid(), executable: "/Applications/App.app/Contents/MacOS/App",
    startSeconds: started, startMicroseconds: 0)
}

let appDirectory = "/Applications/App.app/Contents/MacOS"

@MainActor func makeHelper(_ table: ProcessTable, in root: URL) throws -> StationHelper {
  let config = Configuration(
    controlUID: getuid() + 100, stationUID: getuid(), environment: .virtualMachine)
  let ledger = try LeaseLedger(socketPath: root.appendingPathComponent("station.sock").path)
  return StationHelper(config: config, ledger: ledger, runtime: table.runtime)
}

@MainActor func testLeaseLifecycle(in root: URL) async throws {
  let first = try LeaseBinding(firmID: "firm", roleID: "role", leaseID: "one")
  let second = try LeaseBinding(firmID: "firm", roleID: "role", leaseID: "two")

  // A binding is adopted by a connection presenting it again, and replaced otherwise.
  do {
    let table = ProcessTable()
    let helper = try makeHelper(table, in: root)
    precondition(helper.status()["lease_bound"] as? Bool == false)
    precondition(helper.status()["configured_station_uid"] as? Int == Int(getuid()))
    let bound = try helper.bindLease(first)
    precondition(bound["lease_bound"] as? Bool == true && bound["adopted"] as? Bool == false)
    let generation = helper.generation
    let adopted = try helper.bindLease(first)
    precondition(adopted["adopted"] as? Bool == true && helper.generation == generation)
    precondition(helper.status()["lease_bound"] as? Bool == true)
    _ = try helper.bindLease(second)
    precondition(helper.generation != generation)
    let released = try await helper.release()
    precondition(released["clean"] as? Bool == true)
    precondition(helper.status()["lease_bound"] as? Bool == false)
  }

  // Release asks AppKit first; an application AppKit no longer lists gets SIGTERM, and
  // one that ignores both gets SIGKILL.
  do {
    let table = ProcessTable()
    let helper = try makeHelper(table, in: root)
    _ = try helper.bindLease(first)
    table.add(identity(11), stops: .onTerminate)
    table.add(identity(12), stops: .onSIGTERM, application: false)
    table.add(identity(13), stops: .onSIGKILL)
    for pid: pid_t in [11, 12, 13] {
      helper.trackForTesting(identity(pid), executableDirectory: appDirectory)
    }
    _ = try await helper.release()
    precondition(table.processes.isEmpty)
    let events = Set(table.events)
    precondition(events.isSuperset(of: [
      "terminate 11", "signal 12 \(SIGTERM)", "terminate 13", "signal 13 \(SIGKILL)",
    ]), "release events: \(table.events)")
    precondition(!events.contains("signal 11 \(SIGKILL)") && !events.contains("signal 12 \(SIGKILL)"))
    _ = try helper.bindLease(second)
  }

  // A pid reused by another process since tracking is not the application: it is left
  // alone and does not hold the release.
  do {
    let table = ProcessTable()
    let helper = try makeHelper(table, in: root)
    table.add(identity(21, started: 999), stops: .never)
    helper.trackForTesting(identity(21), executableDirectory: appDirectory)
    _ = try await helper.release()
    precondition(table.events.isEmpty, "a reused pid was signalled: \(table.events)")
  }

  // A survivor fails the release, waited for in full, and only it keeps blocking a new
  // binding; what stopped is forgotten.
  do {
    let table = ProcessTable()
    let helper = try makeHelper(table, in: root)
    _ = try helper.bindLease(first)
    table.add(identity(31), stops: .onTerminate)
    table.add(identity(32), stops: .never)
    helper.trackForTesting(identity(31), executableDirectory: appDirectory)
    helper.trackForTesting(identity(32), executableDirectory: appDirectory)
    await expectThrows("a survivor fails the release") { _ = try await helper.release() }
    precondition(table.sleeps == 40, "release waited \(table.sleeps) polls")
    do {
      _ = try helper.bindLease(second)
      fatalError("a survivor must block a new binding")
    } catch HelperError.unavailable(let issue) {
      precondition(issue.contains("pid 32") && !issue.contains("pid 31"), issue)
    }
    let status = helper.status()
    let missing = status["missing"] as? [String] ?? []
    precondition(status["clean"] as? Bool == false && status["ready"] as? Bool == false)
    precondition(
      missing.contains { $0.contains("another lease's applications") && $0.contains("pid 32") },
      "status does not name the surviving application: \(missing)")
    // Once it has stopped, a release verifies it gone.
    table.processes[32] = nil
    _ = try await helper.release()
    _ = try helper.bindLease(second)
  }

  // A release runs to its end even when its request is cancelled: it still waits out the
  // polite round in full before SIGKILL.
  do {
    let table = ProcessTable()
    let helper = try makeHelper(table, in: root)
    table.add(identity(41), stops: .onSIGKILL)
    helper.trackForTesting(identity(41), executableDirectory: appDirectory)
    let task = Task { @MainActor in
      withUnsafeCurrentTask { $0?.cancel() }
      return try await helper.release()
    }
    let released = try await task.value
    precondition(released["clean"] as? Bool == true && table.processes.isEmpty)
    precondition(table.sleeps == 20 && table.cancelledSleeps == 20,
      "a cancelled release waited \(table.sleeps) polls, \(table.cancelledSleeps) cancelled")
    precondition(table.events == ["terminate 41", "signal 41 \(SIGKILL)"], "\(table.events)")
  }
}

final class Clock: @unchecked Sendable {
  var now = ContinuousClock.now
}

func testHandleStore() throws {
  let element = AXUIElementCreateApplication(getpid())
  let clock = Clock()
  let store = HandleStore(now: { clock.now })
  let handle = HandleStore.makeHandle()
  store.putBatch([(handle, element)], pid: 1)
  _ = try store.get(handle, pid: 1)
  expectThrows("a handle belongs to its pid") { _ = try store.get(handle, pid: 2) }
  expectThrows("an unknown handle") { _ = try store.get("unknown", pid: 1) }
  clock.now += .seconds(299)
  _ = try store.get(handle, pid: 1)
  clock.now += .seconds(1)
  expectThrows("a handle expires after five minutes") { _ = try store.get(handle, pid: 1) }
  // The next put prunes what expired.
  let fresh = HandleStore.makeHandle()
  store.putBatch([(fresh, element)], pid: 1)
  precondition(store.count == 1)
  _ = try store.get(fresh, pid: 1)

  // A walk's handles go in together; past the cap, the oldest go first.
  let batch = (0..<(HandleStore.capacity + 10)).map { _ in
    (handle: HandleStore.makeHandle(), element: element)
  }
  store.putBatch(batch, pid: 3)
  precondition(store.count == HandleStore.capacity)
  expectThrows("the oldest handle was evicted") { _ = try store.get(fresh, pid: 1) }
  expectThrows("the batch's oldest were evicted") { _ = try store.get(batch[9].handle, pid: 3) }
  _ = try store.get(batch[10].handle, pid: 3)
  _ = try store.get(batch.last!.handle, pid: 3)
  store.clear()
  precondition(store.count == 0)
  expectThrows("clear drops every handle") { _ = try store.get(batch.last!.handle, pid: 3) }
}

final class CompletionBox: @unchecked Sendable {
  var completion: LaunchReply.Completion?
}

func testLaunchReply() async throws {
  // An answer before the deadline is the launch's.
  let reply = LaunchReply()
  let pid = try await reply.open(timeout: .seconds(5)) { completion in
    DispatchQueue.global().async { completion(.success(42)) }
  }
  precondition(pid == 42 && reply.answered)

  // An answer after the deadline is ignored: the launch stays unanswered.
  let late = LaunchReply()
  let lateBox = CompletionBox()
  await expectThrows("the deadline ends the wait") {
    _ = try await late.open(timeout: .milliseconds(50)) { lateBox.completion = $0 }
  }
  precondition(!late.answered)
  lateBox.completion?(.success(7))
  precondition(!late.answered, "a late answer marked the launch answered")

  // Cancellation ends the wait at once, and a later answer is ignored.
  let cancelled = LaunchReply()
  let cancelledBox = CompletionBox()
  let task = Task { try await cancelled.open(timeout: .seconds(30)) { cancelledBox.completion = $0 } }
  try await Task.sleep(for: .milliseconds(50))
  let clock = ContinuousClock()
  let start = clock.now
  task.cancel()
  do {
    _ = try await task.value
    fatalError("a cancelled launch returned")
  } catch is CancellationError {}
  precondition(clock.now - start < .seconds(1) && !cancelled.answered)
  cancelledBox.completion?(.success(9))
  precondition(!cancelled.answered)

  // A launch cancelled before it begins never starts.
  let never = LaunchReply()
  let early = Task {
    withUnsafeCurrentTask { $0?.cancel() }
    return try await never.open(timeout: .seconds(30)) { _ in fatalError("cancelled launch began") }
  }
  do {
    _ = try await early.value
    fatalError("a launch cancelled before it began returned")
  } catch is CancellationError {}
}

func testInputHelpers() {
  // One keyboard event carries at most 20 UTF-16 units; longer clusters are split
  // between scalars, never inside a surrogate pair.
  precondition(keyboardChunks("a") == [[97]])
  let family: Character = "👨‍👩‍👧‍👦"
  precondition(keyboardChunks(family) == [Array(String(family).utf16)])
  let accents = "e" + String(repeating: "\u{0301}", count: 25)
  let flag = "\u{1F3F4}" + String(repeating: "\u{E0067}", count: 12) + "\u{E007F}"
  for text in [accents, flag] {
    precondition(text.count == 1, "\(text.unicodeScalars.count) scalars are not one character")
    let chunks = keyboardChunks(text.first!)
    precondition(chunks.count > 1 && chunks.allSatisfy { $0.count <= keyboardEventUnits })
    precondition(Array(chunks.joined()) == Array(text.utf16))
    precondition(chunks.allSatisfy { !(0xDC00...0xDFFF).contains($0[0]) }, "split a surrogate pair")
  }

  // A window's geometry is reported only when every coordinate converts to Int.
  let geometry = windowGeometry(CGRect(x: 10.7, y: -20, width: 300, height: 200))
  precondition(geometry?["x"] as? Int == 10 && geometry?["y"] as? Int == -20)
  precondition(geometry?["width"] as? Int == 300 && geometry?["height"] as? Int == 200)
  for frame in [
    CGRect.null, CGRect.infinite, CGRect(x: CGFloat.nan, y: 0, width: 1, height: 1),
    CGRect(x: 0, y: 0, width: 1e300, height: 1),
  ] {
    precondition(windowGeometry(frame) == nil, "\(frame) has no usable geometry")
  }
}

@main enum StationHelperTests {
  @MainActor static func main() async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(
      "firm-helper-test-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: root) }
    try await testLeaseLifecycle(in: root)
    try testHandleStore()
    try await testLaunchReply()
    testInputHelpers()
    print("Station helper tests passed")
  }
}
