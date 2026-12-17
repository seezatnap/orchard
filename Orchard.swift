import AppKit
import Darwin
import Metal
import Security
import SwiftUI

enum Vault {
  static let base: [String: Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: "dev.orchard.runner",
    kSecAttrAccount as String: "worker",
  ]
  static func read(for url: String) -> String {
    var query = base
    query[kSecReturnData as String] = true
    var item: CFTypeRef?
    guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
      let data = item as? Data
    else { return "" }
    if let stored = try? JSONDecoder().decode([String: String].self, from: data) {
      return stored["url"] == url ? stored["key"] ?? "" : ""
    }
    // Bind the previous version's single key to its saved address on first launch.
    let legacy = String(decoding: data, as: UTF8.self)
    return save(legacy, for: url) ? legacy : ""
  }
  static func save(_ key: String, for url: String) -> Bool {
    guard let data = try? JSONEncoder().encode(["url": url, "key": key]) else { return false }
    let patch = [kSecValueData as String: data]
    let status = SecItemUpdate(base as CFDictionary, patch as CFDictionary)
    if status == errSecItemNotFound {
      var query = base
      query[kSecValueData as String] = data
      return SecItemAdd(query as CFDictionary, nil) == errSecSuccess
    }
    return status == errSecSuccess
  }
}

@MainActor final class Runner: ObservableObject {
  @Published var status = "Disconnected"
  @Published var active = false
  @Published var paused = false
  @Published var draining = false
  private var activity: NSObjectProtocol?
  var process: Process?
  var input: Pipe?
  func send(_ text: String) {
    try? input?.fileHandleForWriting.write(contentsOf: Data((text + "\n").utf8))
  }
  func togglePause() {
    guard active, !draining else { return }
    paused.toggle()
    send(paused ? "pause" : "resume")
  }
  func drain() {
    guard active, !draining else { return }
    draining = true
    send("drain")
  }
  func start(_ config: [String: Any], keepAwake: Bool) {
    let task = Process()
    let writer = Pipe()
    let reader = Pipe()
    task.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
    guard let script = Bundle.main.path(forResource: "worker", ofType: "py") else {
      status = "Missing worker.py"
      return
    }
    task.arguments = ["-E", "-s", "-B", script]
    task.standardInput = writer
    task.standardOutput = reader
    task.standardError = reader
    reader.fileHandleForReading.readabilityHandler = { [weak self] handle in
      let data = handle.availableData
      if data.isEmpty {
        handle.readabilityHandler = nil
        return
      }
      let line = String(decoding: data, as: UTF8.self).trimmingCharacters(
        in: .whitespacesAndNewlines)
      DispatchQueue.main.async { self?.status = line }
    }
    task.terminationHandler = { [weak self] _ in
      DispatchQueue.main.async {
        if let activity = self?.activity {
          ProcessInfo.processInfo.endActivity(activity)
          self?.activity = nil
        }
        self?.draining = false
        self?.active = false
        self?.paused = false
        self?.input = nil
        self?.process = nil
        if self?.status.hasPrefix("Connection error") == false {
          self?.status = "Disconnected"
        }
      }
    }
    do {
      let data = try JSONSerialization.data(withJSONObject: config)
      try task.run()
      if keepAwake {
        activity = ProcessInfo.processInfo.beginActivity(
          options: [.idleSystemSleepDisabled], reason: "Connected to Orchard"
        )
      }
      process = task
      input = writer
      active = true
      status = "Connecting…"
      send(String(decoding: data, as: UTF8.self))
    } catch { status = error.localizedDescription }
  }
}

struct CoordinatorAddress: DynamicProperty {
  @AppStorage("url") var url = "http://127.0.0.1:8787"
  var address: URL? {
    guard let address = URL(string: url),
      let host = address.host?.lowercased(), !host.isEmpty,
      address.user == nil, address.password == nil,
      address.query == nil, address.fragment == nil,
      address.scheme == "https"
        || (address.scheme == "http" && ["localhost", "127.0.0.1", "::1", "[::1]"].contains(host))
    else { return nil }
    return address
  }
}

@MainActor struct SettingsView: View {
  @ObservedObject var runner: Runner
  var coordinator = CoordinatorAddress()
  @AppStorage("cpu") private var cpu = 1
  @AppStorage("ram") private var ram = 2
  @AppStorage("gpu") private var gpu = false
  @AppStorage("restricted") private var restricted = false
  @AppStorage("toolsPath") private var path =
    "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  @State private var key = ""
  @State private var trusted = false
  @State private var confirmStop = false
  @AppStorage("keepAwake") private var keepAwake = false
  private let device = MTLCreateSystemDefaultDevice()
  private let cores = ProcessInfo.processInfo.activeProcessorCount
  private let memory = Int(ProcessInfo.processInfo.physicalMemory >> 30)
  var body: some View {
    VStack(alignment: .leading, spacing: 18) {
      HStack {
        Image(nsImage: NSApplication.shared.applicationIconImage)
          .resizable().scaledToFit().frame(width: 52, height: 52)
        VStack(alignment: .leading) {
          Text("Orchard").font(.title.bold())
          Text(ProcessInfo.processInfo.hostName).foregroundColor(.secondary)
        }
        Spacer()
        Circle().fill(
          runner.status.hasPrefix("Connected")
            ? Color.green : runner.active ? Color.orange : Color.gray
        ).frame(width: 9, height: 9)
        Text(runner.status).lineLimit(3).frame(maxWidth: 245, alignment: .trailing)
      }
      Divider()
      VStack(alignment: .leading, spacing: 12) {
        Text("Coordinator").font(.headline)
        TextField("HTTPS address", text: coordinator.$url)
          .onChange(of: coordinator.url) { _ in
            trusted = false
            key = ""
          }
        if coordinator.address == nil {
          Text("Use HTTPS or HTTP on localhost.").foregroundColor(.orange)
        }
        SecureField("Worker key • stored in Keychain", text: $key)
        Toggle("Restricted offline jobs only (experimental)", isOn: $restricted)
          .onChange(of: restricted) { _ in trusted = false }
        if restricted {
          Text("CPU only • Apple tools • Private temporary home • No network for job commands")
            .font(.caption)
        } else {
          Text("Command search path").font(.caption)
          TextField("PATH", text: $path)
        }
        Divider()
        Text("Scheduling limits").font(.headline)
        Stepper("CPU    \(cpu) of \(cores) cores", value: $cpu, in: 1...cores)
        Stepper("Unified memory    \(ram) of \(memory) GiB", value: $ram, in: 1...memory)
        if !restricted {
          Toggle("Accept GPU jobs • \(device?.name ?? "No Metal device")", isOn: $gpu)
            .disabled(device == nil)
        }
        Toggle("Prevent idle system sleep while connected", isOn: $keepAwake)
        Text(
          "Reservations control admission. Commands can exceed these limits."
        ).foregroundColor(.secondary)
        Divider()
        Toggle(
          "Allow arbitrary shell commands from this coordinator",
          isOn: runner.active ? .constant(true) : $trusted)
        Text(
          restricted
            ? "Jobs still use this account with macOS sandbox restrictions. Use a dedicated account and trust all key holders."
            : "Every submitter can read and modify files as this user. Use a dedicated Mac account and trust all key holders."
        ).foregroundColor(.secondary)
      }.disabled(runner.active)
      HStack {
        if let address = coordinator.address {
          Link("Open dashboard", destination: address)
        }
        Spacer()
        if runner.active {
          if !runner.draining {
            Button(runner.paused ? "Resume" : "Pause", action: runner.togglePause)
            Button("Drain & disconnect", action: runner.drain)
              .help("Finish current jobs and uploads before disconnecting.")
          }
          Button("Stop all", role: .destructive) { confirmStop = true }
            .confirmationDialog("Stop all jobs and disconnect?", isPresented: $confirmStop) {
              Button("Stop all & disconnect", role: .destructive) { runner.send("stop") }
            } message: {
              Text("Active work will be interrupted. Unsent results will be lost.")
            }
        } else {
          Button("Connect") {
            key = key.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !key.isEmpty, Vault.save(key, for: coordinator.url) else {
              runner.status = "Cannot save key"
              return
            }
            runner.start(
              [
                "url": coordinator.url, "key": key, "cpu": cpu, "ram": ram,
                "gpu": !restricted && gpu && device != nil, "restricted": restricted,
                "path": path, "host": ProcessInfo.processInfo.hostName,
              ], keepAwake: keepAwake)
          }.buttonStyle(.borderedProminent).disabled(
            !trusted || key.isEmpty || coordinator.address == nil)
        }
      }
    }
    .onAppear { key = Vault.read(for: coordinator.url) }
    .padding(26).frame(width: 550).fixedSize(horizontal: false, vertical: true)
  }
}

@MainActor struct WorkerMenu: View {
  @ObservedObject var runner: Runner
  @Environment(\.openWindow) private var openWindow
  var coordinator = CoordinatorAddress()

  var body: some View {
    Text("Orchard Worker")
    Text(String(runner.status.split(separator: "\n").last?.prefix(100) ?? ""))
    Divider()
    Button("Show Worker") {
      NSApp.activate(ignoringOtherApps: true)
      openWindow(id: "worker")
    }
    Button("Open Dashboard") {
      if let address = coordinator.address { NSWorkspace.shared.open(address) }
    }.disabled(coordinator.address == nil)
    if runner.active && !runner.draining {
      Divider()
      Button(runner.paused ? "Resume" : "Pause", action: runner.togglePause)
      Button("Drain & Disconnect", action: runner.drain)
    }
    Divider()
    Button("Quit Orchard Worker") { NSApp.terminate(nil) }.disabled(runner.active)
  }
}

@MainActor final class WorkerDelegate: NSObject, NSApplicationDelegate {
  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
}

@main @MainActor struct OrchardApp: App {
  @NSApplicationDelegateAdaptor(WorkerDelegate.self) private var delegate
  @StateObject private var runner = Runner()

  init() {
    signal(SIGPIPE, SIG_IGN)
    NSApplication.shared.setActivationPolicy(.regular)
    NSApplication.shared.activate(ignoringOtherApps: true)
  }
  var body: some Scene {
    Window("Orchard Worker", id: "worker") { SettingsView(runner: runner) }
      .windowResizability(.contentSize)
    MenuBarExtra("Orchard Worker", image: "OrchardMenuTemplate") {
      WorkerMenu(runner: runner)
    }
  }
}
