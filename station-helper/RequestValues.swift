import CoreGraphics
import Foundation

let maximumInputBytes = 4096

/// The longest a single request may intend to spend posting input. The station relay
/// gives a request 30 seconds, which also has to cover activation and the reply.
let maximumIntentMilliseconds = 20_000

/// The modifiers a request may hold, with the virtual key and event flag each one posts,
/// in the order the helper presses them.
let modifierKeys: [(name: String, key: CGKeyCode, flag: CGEventFlags)] = [
  ("command", 55, .maskCommand), ("shift", 56, .maskShift),
  ("option", 58, .maskAlternate), ("control", 59, .maskControl),
]

struct Tap {
  let point: CGPoint
  let afterMilliseconds: Int
}

// Request arguments follow one rule. A required argument is present with its exact type;
// JSON null is not a value. An optional argument that is absent or null takes its
// default; present, it must have the exact type and range a required one would, and is
// refused rather than replaced by the default when it does not.

/// A required JSON integer: a whole number, never a boolean or a fraction-typed number.
/// It is read exactly as a 64-bit integer, or refused when it does not fit one.
func integer(_ request: [String: Any], _ key: String) throws -> Int {
  guard let value = request[key] as? NSNumber, CFGetTypeID(value) != CFBooleanGetTypeID(),
    !CFNumberIsFloatType(value),
    // The 64-bit reading is the number itself only when it compares equal to it.
    case let exact = value.int64Value, value.compare(NSNumber(value: exact)) == .orderedSame
  else {
    throw HelperError.invalid("\(key) must be an integer")
  }
  return Int(exact)
}

/// A whole-number argument that may be absent or JSON null, meaning the caller gave none.
func optionalInteger(_ r: [String: Any], _ key: String) throws -> Int? {
  guard let raw = r[key], !(raw is NSNull) else { return nil }
  return try integer(r, key)
}

/// A whole number in `range`, or `fallback` when absent or null. Out of range is refused,
/// never clamped: the caller asked for something else.
func optionalBoundedInteger(
  _ r: [String: Any], _ key: String, default fallback: Int, _ range: ClosedRange<Int>
) throws -> Int {
  guard let value = try optionalInteger(r, key) else { return fallback }
  guard range.contains(value) else {
    throw HelperError.invalid("\(key) must be between \(range.lowerBound) and \(range.upperBound)")
  }
  return value
}

/// A required nonempty string of at most `maximumInputBytes` UTF-8 bytes.
func string(_ r: [String: Any], _ key: String) throws -> String {
  guard let v = r[key] as? String, !v.isEmpty, v.utf8.count <= maximumInputBytes else {
    throw HelperError.invalid("\(key) must be a nonempty string up to \(maximumInputBytes) bytes")
  }
  return v
}

/// A string as `string` requires, or nil when absent or null.
func optionalString(_ r: [String: Any], _ key: String) throws -> String? {
  guard let raw = r[key], !(raw is NSNull) else { return nil }
  return try string(r, key)
}

/// A required finite coordinate; unlike an integer argument it may be fractional.
func number(_ r: [String: Any], _ key: String) throws -> CGFloat {
  guard let value = r[key] as? NSNumber, CFGetTypeID(value) != CFBooleanGetTypeID(),
    value.doubleValue.isFinite,
    abs(value.doubleValue) <= 1_000_000
  else { throw HelperError.invalid("\(key) must be a finite coordinate") }
  return CGFloat(value.doubleValue)
}

func point(_ r: [String: Any], _ x: String, _ y: String) throws -> CGPoint {
  CGPoint(x: try number(r, x), y: try number(r, y))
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

/// A millisecond argument. Absent or null means the operation's own default (the runtime
/// always sends the key); present must be a whole number the operation can honour.
func milliseconds(_ r: [String: Any], _ key: String, _ range: ClosedRange<Int>) throws -> Int? {
  guard let raw = r[key], !(raw is NSNull) else { return nil }
  let value = try integer(r, key)
  guard range.contains(value) else {
    throw HelperError.invalid(
      "\(key) must be \(range.lowerBound)–\(range.upperBound) milliseconds")
  }
  return value
}

/// Whole milliseconds of a measured interval, for reporting cadence back to the caller.
func milliseconds(_ elapsed: Duration) -> Int {
  let parts = elapsed.components
  return Int(parts.seconds * 1000 + parts.attoseconds / 1_000_000_000_000_000)
}

func modifierNames(_ r: [String: Any]) throws -> [String] {
  guard let raw = r["modifiers"], !(raw is NSNull) else { return [] }
  guard let names = raw as? [String] else {
    throw HelperError.invalid("modifiers must be an array of strings")
  }
  _ = try heldModifiers(names)
  return names
}

/// The keys to hold for `names`, in press order. The one place a modifier name is resolved,
/// so an unknown one is refused wherever it arrives.
func heldModifiers(_ names: [String]) throws -> [(key: CGKeyCode, flag: CGEventFlags)] {
  guard names.count <= 4 else {
    throw HelperError.invalid("at most four modifiers may be held")
  }
  for name in names where !modifierKeys.contains(where: { $0.name == name }) {
    throw HelperError.invalid("unknown key modifier")
  }
  return modifierKeys.filter { names.contains($0.name) }.map { ($0.key, $0.flag) }
}

func taps(_ r: [String: Any]) throws -> [Tap] {
  guard let items = r["taps"] as? [[String: Any]], (1...64).contains(items.count) else {
    throw HelperError.invalid("taps must be an array of 1–64 objects")
  }
  let taps = try items.map {
    Tap(
      point: try point($0, "x", "y"),
      afterMilliseconds: try milliseconds($0, "after_ms", 0...5_000) ?? 0)
  }
  try requireIntentBudget(taps.reduce(0) { $0 + $1.afterMilliseconds })
  return taps
}

/// Refuses a request that would hold the connection past what the relay waits for.
func requireIntentBudget(_ total: Int) throws {
  guard total <= maximumIntentMilliseconds else {
    throw HelperError.invalid(
      "a request may intend at most \(maximumIntentMilliseconds) milliseconds of input")
  }
}
