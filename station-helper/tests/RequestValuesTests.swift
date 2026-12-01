import CoreGraphics
import Foundation

func expectThrows(_ work: () throws -> Void, _ message: String) {
  do {
    try work()
    fatalError("expected error: \(message)")
  } catch {}
}

@main enum RequestValuesTests {
  static func main() throws {
    let answer = try integer(["value": 42], "value")
    precondition(answer == 42)
    expectThrows({ _ = try integer(["value": true], "value") }, "booleans are not integers")
    expectThrows({ _ = try integer(["value": 1.5], "value") }, "fractions are not integers")
    expectThrows(
      { _ = try integer(["value": Double.infinity], "value") }, "infinity is not an integer")
    expectThrows(
      { _ = try integer(["value": Double(Int.max)], "value") },
      "rounded Int.max double cannot convert")
    expectThrows({ _ = try integer(["value": pow(2, 63)], "value") }, "2^63 cannot convert")
    expectThrows({ _ = try integer(["value": 4.0], "value") }, "a JSON fraction is not an integer")
    expectThrows({ _ = try integer(["value": NSNull()], "value") }, "null is not a value")
    expectThrows({ _ = try integer([:], "value") }, "a required integer is present")
    expectThrows({ _ = try integer(["value": "4"], "value") }, "a string is not an integer")
    // JSON text as the relay sends it parses to integer-typed numbers.
    let parsed = try JSONSerialization.jsonObject(with: Data(#"{"a": 7, "b": 7.0}"#.utf8))
      as! [String: Any]
    let parsedInteger = try integer(parsed, "a")
    precondition(parsedInteger == 7)
    expectThrows({ _ = try integer(parsed, "b") }, "7.0 is a fraction-typed number")
    // A 64-bit JSON integer is read exactly or refused, never rounded through a Double.
    let wideJSON =
      #"{"above": 9007199254740993, "max": 9223372036854775807, "min": -9223372036854775808, "#
      + #""over": 9223372036854775808, "huge": 100000000000000000000000}"#
    let wide = try JSONSerialization.jsonObject(with: Data(wideJSON.utf8)) as! [String: Any]
    let above = try integer(wide, "above")
    let maximum = try integer(wide, "max")
    let minimum = try integer(wide, "min")
    precondition(above == 9_007_199_254_740_993, "2^53 + 1 is read exactly, not rounded")
    precondition(maximum == Int.max && minimum == Int.min)
    expectThrows({ _ = try integer(wide, "over") }, "2^63 does not fit")
    expectThrows({ _ = try integer(wide, "huge") }, "10^23 does not fit")

    // Optional bounded integers default only when absent or null, and never clamp.
    let defaultedDepth = try optionalBoundedInteger([:], "depth", default: 3, 0...8)
    let nullDepth = try optionalBoundedInteger(["depth": NSNull()], "depth", default: 3, 0...8)
    let lowest = try optionalBoundedInteger(["depth": 0], "depth", default: 3, 0...8)
    let highest = try optionalBoundedInteger(["depth": 8], "depth", default: 3, 0...8)
    precondition(defaultedDepth == 3 && nullDepth == 3 && lowest == 0 && highest == 8)
    for wrong in [9, -1, 4.5, true, "4", Double.greatestFiniteMagnitude] as [Any] {
      expectThrows(
        { _ = try optionalBoundedInteger(["depth": wrong], "depth", default: 3, 0...8) },
        "\(wrong) is refused, not clamped or defaulted")
    }

    // Strings: required ones are nonempty and bounded; optional ones may be absent or null.
    let required = try string(["handle": "abc"], "handle")
    precondition(required == "abc")
    expectThrows({ _ = try string(["handle": ""], "handle") }, "an empty string")
    expectThrows(
      { _ = try string(["text": String(repeating: "a", count: 4097)], "text") }, "too long")
    expectThrows({ _ = try string(["handle": NSNull()], "handle") }, "null is not a string")
    let noHandle = try optionalString([:], "handle")
    let nullHandle = try optionalString(["handle": NSNull()], "handle")
    let givenHandle = try optionalString(["handle": "abc"], "handle")
    precondition(noHandle == nil && nullHandle == nil && givenHandle == "abc")
    expectThrows({ _ = try optionalString(["handle": 7], "handle") }, "a number is not a string")
    expectThrows({ _ = try optionalString(["button": ""], "button") }, "an empty string")

    // Modifiers are held in the table's order, whatever order they were asked for in.
    let absent = try modifierNames([:])
    // The runtime may send modifiers as JSON null instead of omitting the key; both mean none.
    let nullModifiers = try modifierNames(["modifiers": NSNull()])
    let asked = try modifierNames(["modifiers": ["shift", "command"]])
    let held = try heldModifiers(asked)
    let option = try heldModifiers(["option"])
    precondition(absent.isEmpty)
    precondition(nullModifiers.isEmpty)
    precondition(asked == ["shift", "command"])
    precondition(held.map(\.key) == [55, 56])
    precondition(option.map(\.flag) == [.maskAlternate])
    expectThrows({ _ = try modifierNames(["modifiers": "shift"]) }, "modifiers must be an array")
    expectThrows({ _ = try modifierNames(["modifiers": [1]]) }, "modifiers must be strings")
    expectThrows({ _ = try heldModifiers(["fn"]) }, "fn is not a held modifier")
    expectThrows(
      { _ = try heldModifiers(["shift", "shift", "shift", "shift", "shift"]) },
      "at most four modifiers")

    // Millisecond arguments: absent is the operation's own default, present is bounded.
    let defaulted = try milliseconds([:], "hold_ms", 0...10_000)
    let zero = try milliseconds(["hold_ms": 0], "hold_ms", 0...10_000)
    let shortest = try milliseconds(["duration_ms": 50], "duration_ms", 50...10_000)
    // The runtime always sends the key, as JSON null when the role gave no duration.
    let null = try milliseconds(["duration_ms": NSNull()], "duration_ms", 50...10_000)
    precondition(defaulted == nil && null == nil && zero == 0 && shortest == 50)
    expectThrows(
      { _ = try milliseconds(["duration_ms": 49], "duration_ms", 50...10_000) }, "below the range")
    expectThrows(
      { _ = try milliseconds(["hold_ms": 10_001], "hold_ms", 0...10_000) }, "above the range")
    expectThrows({ _ = try milliseconds(["hold_ms": 1.5], "hold_ms", 0...10_000) }, "not an integer")
    precondition(milliseconds(.milliseconds(1500)) == 1500)
    precondition(milliseconds(.microseconds(1999)) == 1)

    // Optional integers (delta_x, delta_y): absent or null means the caller gave none.
    let noDelta = try optionalInteger([:], "delta_x")
    let nullDelta = try optionalInteger(["delta_x": NSNull()], "delta_x")
    let givenDelta = try optionalInteger(["delta_x": -12], "delta_x")
    precondition(noDelta == nil && nullDelta == nil && givenDelta == -12)
    expectThrows({ _ = try optionalInteger(["delta_x": 1.5], "delta_x") }, "not an integer")
    expectThrows({ _ = try optionalInteger(["delta_x": "1"], "delta_x") }, "a string is refused")

    // Tap sequences.
    let burst = try taps(["taps": [["x": 1, "y": 2], ["x": 3, "y": 4, "after_ms": 120]]])
    precondition(burst.count == 2)
    precondition(burst[0].point == CGPoint(x: 1, y: 2) && burst[0].afterMilliseconds == 0)
    precondition(burst[1].point == CGPoint(x: 3, y: 4) && burst[1].afterMilliseconds == 120)
    expectThrows({ _ = try taps(["taps": []]) }, "at least one tap")
    expectThrows(
      { _ = try taps(["taps": Array(repeating: ["x": 1, "y": 1], count: 65)]) }, "at most 64 taps")
    expectThrows({ _ = try taps(["taps": [["x": 1]]]) }, "a tap needs both coordinates")
    expectThrows(
      { _ = try taps(["taps": [["x": 1, "y": 1, "after_ms": 5_001]]]) }, "after_ms is bounded")
    expectThrows(
      {
        _ = try taps([
          "taps": Array(repeating: ["x": 1, "y": 1, "after_ms": 5_000], count: 5)
        ])
      }, "the burst exceeds the request's duration budget")
    _ = try taps(["taps": Array(repeating: ["x": 1, "y": 1, "after_ms": 5_000], count: 4)])

    print("Request value tests passed")
  }
}
