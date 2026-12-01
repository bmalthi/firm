import Darwin
import Foundation

func expectEnumerationError(_ work: () throws -> Void) {
  do {
    try work()
    fatalError("expected process enumeration error")
  } catch is ProcessEnumerationError {
  } catch {
    fatalError("unexpected error: \(error)")
  }
}

struct IdentityTestFailure: Error, CustomStringConvertible {
  let description: String
}

func waitForIdentity(
  _ pid: pid_t, matching: (ProcessIdentity) -> Bool
) -> ProcessIdentity? {
  let clock = ContinuousClock()
  let deadline = clock.now + .seconds(2)
  repeat {
    if let identity = ProcessIdentity.read(pid), matching(identity) { return identity }
    usleep(1_000)
  } while clock.now < deadline
  return nil
}

func verifyRealExecIdentity() throws {
  let child = Process()
  let input = Pipe()
  child.executableURL = URL(fileURLWithPath: "/bin/sh")
  child.arguments = ["-c", "read ignored; exec /bin/sleep 5"]
  child.standardInput = input
  child.standardOutput = FileHandle.nullDevice
  child.standardError = FileHandle.nullDevice
  try child.run()
  defer {
    try? input.fileHandleForWriting.close()
    if child.isRunning { child.terminate() }
    child.waitUntilExit()
  }
  guard let before = waitForIdentity(child.processIdentifier, matching: {
    $0.executable == "/bin/sh"
  }) else {
    throw IdentityTestFailure(description: "could not observe shell before exec")
  }
  try input.fileHandleForWriting.write(contentsOf: Data("\n".utf8))
  try input.fileHandleForWriting.close()
  guard let after = waitForIdentity(child.processIdentifier, matching: {
    $0.executable == "/bin/sleep"
  }) else {
    throw IdentityTestFailure(description: "could not observe sleep after exec")
  }
  guard after.executable != before.executable, after.isSameProcess(as: before),
    after.startSeconds == before.startSeconds,
    after.startMicroseconds == before.startMicroseconds
  else {
    throw IdentityTestFailure(description: "kernel process identity changed across exec")
  }
}

/// A live process whose executable path cannot be resolved is still that kernel process:
/// cleanup must keep finding it, but it runs no bundle's executable. Unlinking the file
/// would show this only briefly, since macOS soon kills a signed process whose file is
/// gone, so the test hides the path by revoking search on its directory instead.
func verifyUnresolvableExecutableIdentity(in directory: URL) throws {
  let hidden = directory.appendingPathComponent("hidden")
  try FileManager.default.createDirectory(at: hidden, withIntermediateDirectories: false)
  let copy = hidden.appendingPathComponent("copy")
  try FileManager.default.copyItem(
    at: URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath(), to: copy)
  let child = Process()
  child.executableURL = copy
  child.arguments = ["pause"]
  try child.run()
  defer {
    _ = chmod(hidden.path, 0o755)
    if child.isRunning { child.terminate() }
    child.waitUntilExit()
  }
  let resolved = try resolvedPath(copy.path)
  guard let before = waitForIdentity(child.processIdentifier, matching: {
    $0.executable == resolved
  }) else {
    throw IdentityTestFailure(description: "could not observe the copied executable")
  }
  guard chmod(hidden.path, 0) == 0 else {
    throw IdentityTestFailure(description: "cannot hide the executable's directory")
  }
  guard let after = waitForIdentity(child.processIdentifier, matching: { $0.executable == nil })
  else {
    throw IdentityTestFailure(description: "an unresolvable executable hid its live process")
  }
  guard after.isSameProcess(as: before) else {
    throw IdentityTestFailure(description: "hiding the path changed the kernel identity")
  }
  guard try ProcessIdentity.all(uid: getuid()).contains(where: { $0.isSameProcess(as: before) })
  else {
    throw IdentityTestFailure(description: "process listing hid the live process")
  }
  guard !isBundleExecutable(after.executable, in: hidden.path),
    !after.isAuthorizedBundleProcess(as: before, executableDirectory: hidden.path)
  else {
    throw IdentityTestFailure(description: "an unresolvable executable kept bundle authority")
  }
  _ = chmod(hidden.path, 0o755)
  child.terminate()
  child.waitUntilExit()
  guard ProcessIdentity.read(child.processIdentifier) == nil else {
    throw IdentityTestFailure(description: "an exited process still has an identity")
  }
}

/// An exited child its parent has not reaped still answers process queries, but it is
/// not running: it has no identity, as an exited process has none.
func verifyZombieHasNoIdentity() throws {
  var pid: pid_t = 0
  let argv: [UnsafeMutablePointer<CChar>?] = [strdup("/usr/bin/true"), nil]
  defer { for argument in argv { free(argument) } }
  guard posix_spawn(&pid, "/usr/bin/true", nil, nil, argv, nil) == 0 else {
    throw IdentityTestFailure(description: "cannot spawn /usr/bin/true")
  }
  defer { var status: Int32 = 0; _ = waitpid(pid, &status, 0) }
  var info = proc_bsdinfo()
  let size = Int32(MemoryLayout<proc_bsdinfo>.size)
  let clock = ContinuousClock()
  let deadline = clock.now + .seconds(2)
  while proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size, info.pbi_status != 5 {
    guard clock.now < deadline else {
      throw IdentityTestFailure(description: "spawned child never became a zombie")
    }
    usleep(1_000)
  }
  guard ProcessIdentity.read(pid) == nil else {
    throw IdentityTestFailure(description: "an unreaped zombie still has an identity")
  }
}

func resolvedPath(_ path: String) throws -> String {
  guard let resolved = realpath(path, nil) else {
    throw IdentityTestFailure(description: "cannot resolve \(path)")
  }
  defer { free(resolved) }
  return String(cString: resolved)
}

@main enum Tests {
  static func main() throws {
    if CommandLine.arguments.dropFirst().first == "pause" {
      while true { pause() }
    }
    guard let own = ProcessIdentity.read(getpid()) else { fatalError("cannot inspect self") }
    assert(own.uid == getuid() && own.pid == getpid())
    assert(own.startSeconds > 0 && own.startMicroseconds < 1_000_000)
    assert(ProcessIdentity.read(getpid()) == own)
    assert(ProcessIdentity.read(-1) == nil)
    let station = try ProcessIdentity.all(uid: getuid())
    assert(station.contains(own) && station.allSatisfy { $0.uid == getuid() })
    let otherAccount = try ProcessIdentity.all(uid: getuid() + 1)
    assert(!otherAccount.contains { $0.pid == own.pid })

    // Cleanup may use only a complete process snapshot. Either syscall phase failing,
    // or a snapshot that stays saturated, must throw rather than look like no processes.
    expectEnumerationError {
      _ = try ProcessIdentity.all(uid: getuid(), listProcesses: { _, _ in 0 })
    }
    var secondCall = 0
    expectEnumerationError {
      _ = try ProcessIdentity.all(uid: getuid(), listProcesses: { buffer, _ in
        secondCall += 1
        return buffer == nil ? 1 : 0
      })
    }
    assert(secondCall == 2)
    var saturatedCalls = 0
    expectEnumerationError {
      _ = try ProcessIdentity.all(uid: getuid(), listProcesses: { buffer, bytes in
        if buffer == nil { return 1 }
        saturatedCalls += 1
        return bytes / Int32(MemoryLayout<pid_t>.size)
      })
    }
    assert(saturatedCalls > 1)

    // A snapshot that grows once and then fits is retried and returned normally.
    var retryCalls = 0
    let retried = try ProcessIdentity.all(uid: getuid(), listProcesses: { buffer, bytes in
      guard let buffer else { return 1 }
      retryCalls += 1
      let capacity = Int(bytes) / MemoryLayout<pid_t>.size
      buffer.bindMemory(to: pid_t.self, capacity: capacity)[0] = getpid()
      return retryCalls == 1 ? Int32(capacity) : 1
    })
    assert(retryCalls == 2 && retried == [own])

    let changed = ProcessIdentity(pid: own.pid, uid: own.uid, executable: own.executable,
      startSeconds: own.startSeconds, startMicroseconds: own.startMicroseconds + 1)
    assert(!changed.isSameProcess(as: own))
    let otherPID = ProcessIdentity(pid: own.pid + 1, uid: own.uid, executable: own.executable,
      startSeconds: own.startSeconds, startMicroseconds: own.startMicroseconds)
    assert(!otherPID.isSameProcess(as: own))
    let otherUID = ProcessIdentity(pid: own.pid, uid: own.uid + 1, executable: own.executable,
      startSeconds: own.startSeconds, startMicroseconds: own.startMicroseconds)
    assert(!otherUID.isSameProcess(as: own))
    let execTransition = ProcessIdentity(pid: own.pid, uid: own.uid, executable: "/another/exe",
      startSeconds: own.startSeconds, startMicroseconds: own.startMicroseconds)
    assert(execTransition.isSameProcess(as: own))
    assert(execTransition != own) // full tracked identity also requires executable match
    try verifyRealExecIdentity()
    // A bundle owns the executables directly inside its own Contents/MacOS, so the
    // sibling a trampoline becomes is still that bundle's; nothing else is.
    let macOS = "/Applications/Xcode.app/Contents/Applications/DeviceHub.app/Contents/MacOS"
    assert(isBundleExecutable(macOS + "/DevicesTrampoline", in: macOS))
    assert(isBundleExecutable(macOS + "/DeviceHub", in: macOS))
    let launched = ProcessIdentity(pid: 42, uid: 502, executable: macOS + "/DevicesTrampoline",
      startSeconds: 100, startMicroseconds: 200)
    let siblingExec = ProcessIdentity(pid: 42, uid: 502, executable: macOS + "/DeviceHub",
      startSeconds: 100, startMicroseconds: 200)
    assert(siblingExec.isAuthorizedBundleProcess(as: launched, executableDirectory: macOS))
    let outsideExec = ProcessIdentity(pid: 42, uid: 502, executable: "/bin/sleep",
      startSeconds: 100, startMicroseconds: 200)
    assert(outsideExec.isSameProcess(as: launched))
    assert(!outsideExec.isAuthorizedBundleProcess(as: launched, executableDirectory: macOS))
    let reusedPID = ProcessIdentity(pid: 42, uid: 502, executable: macOS + "/DeviceHub",
      startSeconds: 101, startMicroseconds: 200)
    assert(!reusedPID.isSameProcess(as: launched))
    assert(!reusedPID.isAuthorizedBundleProcess(as: launched, executableDirectory: macOS))
    for outside in [
      macOS, macOS + "/", macOS + "/Helpers/Inner", macOS + "-other/DeviceHub",
      "/Applications/Xcode.app/Contents/MacOS/Xcode", "/bin/sleep", "",
    ] {
      assert(!isBundleExecutable(outside, in: macOS), outside)
    }
    assert(!isBundleExecutable("relative/DeviceHub", in: "relative"))
    let directory = FileManager.default.temporaryDirectory
      .appendingPathComponent("firm-identity-alias-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: directory) }
    let alias = directory.appendingPathComponent("sleep-alias")
    try FileManager.default.createSymbolicLink(at: alias,
      withDestinationURL: URL(fileURLWithPath: "/bin/sleep"))
    let child = Process()
    child.executableURL = alias
    child.arguments = ["5"]
    try child.run()
    guard let spawned = ProcessIdentity.read(child.processIdentifier) else {
      child.terminate(); child.waitUntilExit(); fatalError("cannot inspect child")
    }
    assert(spawned.uid == getuid() && spawned.executable == "/bin/sleep")
    child.terminate()
    child.waitUntilExit()
    assert(ProcessIdentity.read(child.processIdentifier) == nil)
    try verifyUnresolvableExecutableIdentity(in: directory)
    try verifyZombieHasNoIdentity()
    print("Process identity tests passed")
  }
}
