import AppKit
import SwiftUI

@MainActor final class Controller: ObservableObject {
  enum Phase: String {
    case idle = "Stopped"
    case starting = "Starting…"
    case running = "Running"
    case stopping = "Stopping…"
    case testing = "Testing R2…"
  }
  enum Page: String, CaseIterable {
    case server = "Server"
    case storage = "Storage"
    case activity = "Activity"
  }
  struct Message: Decodable {
    let kind: String
    let message: String?
    let online: Int?
    let running: Int?
    let queued: Int?
  }
  @Published var settings = Settings()
  @Published var page = Page.server
  @Published var phase = Phase.idle
  @Published var failure: String?
  @Published var note: String?
  @Published var fleet: Message?
  @Published var history = [String]()
  @Published var saved: Settings?
  @Published var locked = false
  private var loaded = false
  private var child: Process?
  private var input: FileHandle?
  private var activity: NSObjectProtocol?
  private var relaunch = false
  private var quitting = false
  private var verified = false
  private var installing = false
  private var updated = false
  private var updateFailure: String?
  private var engine: URL? { Bundle.main.url(forAuxiliaryExecutable: "orchard-server") }
  var idle: Bool { phase == .idle }
  var running: Bool { phase == .running }

  func record(_ message: String) {
    history.insert(Date().formatted(date: .omitted, time: .standard) + "  " + message, at: 0)
    history = Array(history.prefix(100))
  }
  func error(_ message: String) {
    note = nil
    failure = message
    record(message)
  }
  func load() {
    guard !loaded else { return }
    do {
      saved = try Preferences.read()
      if let saved { settings = saved }
      locked = false
      loaded = true
      failure = nil
      if settings.autoStart || (saved != nil && CommandLine.arguments.contains("--after-update")) {
        start()
      }
    } catch {
      locked = true
      self.error(
        "Could not load the coordinator settings from Keychain. " + error.localizedDescription)
    }
  }
  @discardableResult func save() -> Bool {
    guard idle && !locked else { return false }
    if let issue = settings.serverProblem {
      page = .server
      error(issue)
      return false
    }
    if let issue = settings.storageProblem {
      page = .storage
      error(issue)
      return false
    }
    do {
      if settings != saved {
        try Preferences.write(settings)
        saved = settings
        record("Configuration saved in Keychain.")
      }
      note = "Saved in Keychain."
      failure = nil
      return true
    } catch {
      self.error("Keychain could not save these settings. " + error.localizedDescription)
      return false
    }
  }
  func copy(_ value: String, label: String) {
    let board = NSPasteboard.general
    board.clearContents()
    if board.setString(value, forType: .string) {
      note = label + " copied."
    }
  }
  func open() {
    if running, let url = URL(string: settings.address) { NSWorkspace.shared.open(url) }
  }
  func start(test: Bool = false) {
    guard idle && !locked else { return }
    if test {
      guard settings.useR2 else { return }
      if let issue = settings.storageProblem {
        error(issue)
        return
      }
    } else if !save() {
      return
    }
    guard let engine else {
      error("The bundled server is missing. Reinstall Orchard Coordinator.")
      return
    }
    let process = Process()
    let config = Pipe()
    let output = Pipe()
    process.executableURL = engine
    process.currentDirectoryURL = Bundle.main.resourceURL
    process.environment = [
      "HOME": NSHomeDirectory(), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
      "TMPDIR": NSTemporaryDirectory(), "LANG": "en_US.UTF-8",
    ]
    process.standardInput = config
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    do {
      let data = try settings.payload(test: test, updateFailure: updateFailure)
      updateFailure = nil
      try process.run()
      child = process
      input = config.fileHandleForWriting
      failure = nil
      note = nil
      verified = false
      phase = test ? .testing : .starting
      record(test ? "Checking object storage permissions…" : "Starting " + settings.address + "…")
      // Consume complete lines before handling termination so a final error cannot be lost.
      let reader = output.fileHandleForReading
      DispatchQueue.global(qos: .userInitiated).async { [weak self] in
        var bytes = Data()
        while true {
          let chunk = reader.availableData
          if chunk.isEmpty { break }
          bytes.append(chunk)
          while let newline = bytes.firstIndex(of: 10) {
            let line = bytes[..<newline]
            if let msg = try? JSONDecoder().decode(Message.self, from: line) {
              DispatchQueue.main.async { [weak self] in self?.receive(msg) }
            }
            bytes.removeSubrange(...newline)
          }
        }
        process.waitUntilExit()
        DispatchQueue.main.async { [weak self] in self?.ended(process.terminationStatus) }
      }
      try input?.write(contentsOf: data)
    } catch {
      self.error("Could not start the bundled server. " + error.localizedDescription)
      if process.isRunning { stop() }
    }
  }
  private func receive(_ msg: Message) {
    // Consume the final handoff even if Stop raced the last server tick.
    if msg.kind == "installing" {
      installing = true
      phase = .stopping
      let message = "Backing up and installing the coordinator…"
      note = message
      record(message)
      return
    }
    if installing && msg.kind == "updated" {
      updated = true
      return
    }
    if installing && msg.kind == "updateFailed" {
      updateFailure = msg.message
      record(msg.message ?? "Update failed.")
      relaunch = true
      return
    }
    guard phase != .stopping else { return }
    switch msg.kind {
    case "ready":
      phase = .running
      record("Dashboard ready at " + settings.address)
      if settings.keepAwake {
        activity = ProcessInfo.processInfo.beginActivity(
          options: .idleSystemSleepDisabled, reason: "Hosting Orchard dashboard")
      }
    case "verified":
      verified = true
      note = "R2 upload, read and deletion verified."
      record("Storage check passed.")
    case "fleet":
      fleet = msg
    case "error":
      error(msg.message ?? "The server reported a problem.")
    default: break
    }
  }
  private func ended(_ status: Int32) {
    if let activity { ProcessInfo.processInfo.endActivity(activity) }
    activity = nil
    if phase != .stopping && failure == nil && !verified {
      error(
        "Server exited unexpectedly (code \(status)). Check the database location and reinstall if needed."
      )
    }
    if phase == .stopping { record("Server stopped.") }
    child = nil
    input = nil
    phase = .idle
    fleet = nil
    installing = false
    if quitting {
      NSApplication.shared.reply(toApplicationShouldTerminate: true)
    } else if updated {
      NSApplication.shared.terminate(nil)
    } else if relaunch {
      relaunch = false
      start()
    }
  }
  func stop(restart: Bool = false) {
    guard let child, !installing else { return }
    relaunch = restart
    phase = .stopping
    note = nil
    try? input?.close()
    input = nil
    DispatchQueue.main.asyncAfter(deadline: .now() + 12) { [weak self] in
      if self?.child === child && self?.installing == false && child.isRunning { child.terminate() }
    }
  }
  func terminate() -> NSApplication.TerminateReply {
    guard !installing else { return .terminateCancel }
    guard child != nil else { return .terminateNow }
    if (fleet?.running ?? 0) > 0 {
      let alert = NSAlert()
      alert.messageText = "Stop the coordinator and quit?"
      alert.informativeText = "Running jobs can lose their leases if the coordinator stays offline."
      alert.addButton(withTitle: "Keep Running")
      alert.addButton(withTitle: "Stop and Quit")
      if alert.runModal() != .alertSecondButtonReturn { return .terminateCancel }
    }
    guard child != nil else { return .terminateNow }
    quitting = true
    stop()
    return .terminateLater
  }
}
