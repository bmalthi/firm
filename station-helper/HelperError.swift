/// The helper's refusals. `code` is the reply's `error.code`; `description` its message.
enum HelperError: Error, CustomStringConvertible {
  case invalid(String)
  case unavailable(String)
  case operation(String)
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
