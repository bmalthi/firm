import ApplicationServices
import Foundation

/// Element handles from inspections, each valid for its PID for five minutes. Handles
/// expire in the order they were made, so pruning only ever looks at the oldest ones,
/// and the store holds at most `capacity` of them, dropping the oldest first.
final class HandleStore {
  static let lifetime: Duration = .seconds(300)
  static let capacity = 4096

  struct Entry {
    let pid: pid_t
    let element: AXUIElement
    let created: ContinuousClock.Instant
  }

  private let now: () -> ContinuousClock.Instant
  private var values: [String: Entry] = [:]
  /// Handles oldest first, from `head` on; earlier slots were already pruned.
  private var order: [String] = []
  private var head = 0

  init(now: @escaping () -> ContinuousClock.Instant = { ContinuousClock.now }) {
    self.now = now
  }

  var count: Int { values.count }

  /// A new handle's name. Callers walking a tree off the main actor name their handles
  /// first and store them together with `putBatch`.
  static func makeHandle() -> String { UUID().uuidString.lowercased() }

  func put(_ element: AXUIElement, pid: pid_t) -> String {
    let handle = Self.makeHandle()
    putBatch([(handle, element)], pid: pid)
    return handle
  }

  func putBatch(_ entries: [(handle: String, element: AXUIElement)], pid: pid_t) {
    let created = now()
    prune(at: created)
    for (handle, element) in entries {
      if values.updateValue(Entry(pid: pid, element: element, created: created), forKey: handle)
        == nil
      {
        order.append(handle)
      }
    }
    while values.count > Self.capacity, head < order.count {
      values[order[head]] = nil
      head += 1
    }
    compact()
  }

  func get(_ handle: String, pid: pid_t) throws -> AXUIElement {
    guard let entry = values[handle], entry.pid == pid,
      now() - entry.created < Self.lifetime
    else {
      throw HelperError.invalid("unknown, expired, or PID-mismatched element handle")
    }
    return entry.element
  }

  func clear() {
    values.removeAll()
    order.removeAll()
    head = 0
  }

  private func prune(at instant: ContinuousClock.Instant) {
    while head < order.count {
      let handle = order[head]
      if let entry = values[handle], instant - entry.created < Self.lifetime { break }
      values[handle] = nil
      head += 1
    }
  }

  /// Drops pruned slots once they outnumber the live ones, keeping each put amortized O(1).
  private func compact() {
    guard head > 0, head >= order.count - head else { return }
    order.removeFirst(head)
    head = 0
  }
}
