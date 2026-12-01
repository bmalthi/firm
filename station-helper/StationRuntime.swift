import AppKit
import Darwin
import Foundation

/// The session, process and timing operations behind StationHelper's lease lifecycle.
/// The helper uses `.live`; tests substitute a process table to exercise binding,
/// launch cleanup and release without a desktop session.
@MainActor
struct StationRuntime {
  /// Throws unless the configured station's logged-in GUI session can take input.
  var requireSession: (Configuration) throws -> Void
  /// The current identity of `pid`, or nil once it has exited.
  var identify: (pid_t) -> ProcessIdentity?
  /// Every process of the station account. Throws rather than return an incomplete list.
  var stationProcesses: () throws -> [ProcessIdentity]
  /// Asks AppKit to terminate `pid`'s application; false when AppKit has none for it.
  var terminateApplication: (pid_t) -> Bool
  /// Sends `signal` to `pid`.
  var signal: (pid_t, Int32) -> Void
  /// Sleeps for the whole duration even when the calling task is cancelled: cleanup
  /// still has to wait for what it signalled.
  var sleepUninterrupted: (Duration) async -> Void

  static var live: StationRuntime {
    StationRuntime(
      requireSession: { try requireStationSession($0) },
      identify: { ProcessIdentity.read($0) },
      stationProcesses: { try ProcessIdentity.all(uid: getuid()) },
      terminateApplication: { pid in
        guard let app = NSRunningApplication(processIdentifier: pid) else { return false }
        _ = app.terminate()
        return true
      },
      signal: { pid, signal in _ = kill(pid, signal) },
      sleepUninterrupted: { duration in
        await Task.detached {
          try? await Task.sleep(for: duration, clock: ContinuousClock())
        }.value
      })
  }
}
