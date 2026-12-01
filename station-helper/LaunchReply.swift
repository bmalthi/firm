import AppKit
import Foundation

/// One LaunchServices launch bounded by a deadline and by the request's cancellation.
///
/// The first of LaunchServices' answer, the deadline and cancellation finishes the
/// launch. `answered` records only an answer that finished it: an answer arriving after
/// the deadline or a cancellation is ignored, so the caller still treats that launch as
/// unanswered and keeps its ledger entry for release to verify.
final class LaunchReply: @unchecked Sendable {
  typealias Completion = @Sendable (Result<pid_t, Error>) -> Void

  private enum State {
    case idle
    case waiting(CheckedContinuation<pid_t, Error>)
    case finished
  }

  private let lock = NSLock()
  private var state = State.idle
  private var launchServicesAnswered = false
  private var timer: Task<Void, Never>?

  var answered: Bool {
    lock.lock()
    defer { lock.unlock() }
    return launchServicesAnswered
  }

  func open(_ url: URL, configuration: NSWorkspace.OpenConfiguration, timeout: Duration)
    async throws -> pid_t
  {
    try await open(timeout: timeout) { completion in
      NSWorkspace.shared.openApplication(at: url, configuration: configuration) { app, error in
        // Snapshot before any hop: the application's live PID property can change as a
        // trampoline execs its sibling or the application exits.
        completion(
          app.map { .success($0.processIdentifier) }
            ?? .failure(HelperError.operation(
              "LaunchServices could not launch the application: "
                + (error.map { String(describing: $0) } ?? "no application returned"))))
      }
    }
  }

  /// Runs `start`, which must call its completion once with LaunchServices' answer.
  func open(timeout: Duration, start: (@escaping Completion) -> Void) async throws -> pid_t {
    try await withTaskCancellationHandler {
      try await withCheckedThrowingContinuation { continuation in
        lock.lock()
        guard case .idle = state else {
          // Cancelled before the launch began: never start it.
          lock.unlock()
          continuation.resume(throwing: CancellationError())
          return
        }
        state = .waiting(continuation)
        timer = Task { [self] in
          do { try await Task.sleep(for: timeout, clock: ContinuousClock()) } catch { return }
          finish(answered: false, .failure(HelperError.operation(
            "LaunchServices did not launch the application before its deadline")))
        }
        lock.unlock()
        start { [self] result in finish(answered: true, result) }
      }
    } onCancel: {
      finish(answered: false, .failure(CancellationError()))
    }
  }

  private func finish(answered: Bool, _ result: Result<pid_t, Error>) {
    lock.lock()
    let continuation: CheckedContinuation<pid_t, Error>?
    switch state {
    case .idle:
      continuation = nil
    case .waiting(let waiting):
      continuation = waiting
      if answered { launchServicesAnswered = true }
    case .finished:
      lock.unlock()
      return
    }
    state = .finished
    let pending = timer
    timer = nil
    lock.unlock()
    pending?.cancel()
    continuation?.resume(with: result)
  }
}
