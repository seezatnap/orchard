import AppKit
import SwiftUI

struct CoordinatorView: View {
  @ObservedObject var controller: Controller
  @State private var rotate = false
  @State private var stopChoice: Bool?
  private var config: Binding<Settings> { $controller.settings }
  private var settings: Settings { controller.settings }
  private var tint: Color { Color(nsColor: .systemGreen) }

  var body: some View {
    VStack(spacing: 0) {
      header
      Divider()
      Picker("Settings", selection: $controller.page) {
        ForEach(Controller.Page.allCases, id: \.self) { item in
          Text(item.rawValue).tag(item)
        }
      }.pickerStyle(.segmented).labelsHidden().frame(width: 348).padding(.top, 17)
      Group {
        switch controller.page {
        case .server: server
        case .storage: storage
        case .activity: activity
        }
      }.frame(maxWidth: .infinity, maxHeight: .infinity)
      Divider()
      footer
    }
    .frame(
      minWidth: 595, idealWidth: 630, maxWidth: .infinity, minHeight: 640, idealHeight: 715,
      maxHeight: .infinity
    )
    .background(Color(nsColor: .windowBackgroundColor))
    .onChange(of: settings) { _ in
      if controller.idle && !controller.locked {
        controller.failure = nil
        controller.note = nil
      }
    }
    .alert("Replace the admin key?", isPresented: $rotate) {
      Button("Cancel", role: .cancel) {}
      Button("Generate new key", role: .destructive) {
        controller.settings.admin = Settings.newKey()
      }
    } message: {
      Text(
        "After you start the server with the new key, the old admin key will no longer work. Worker and submission keys are unaffected."
      )
    }
    .alert(
      "Interrupt running jobs?",
      isPresented: Binding(get: { stopChoice != nil }, set: { if !$0 { stopChoice = nil } }),
      presenting: stopChoice
    ) { restart in
      Button("Cancel", role: .cancel) {}
      Button(restart ? "Restart server" : "Stop server", role: .destructive) {
        controller.stop(restart: restart)
      }
    } message: { _ in
      Text("Jobs can lose their leases if this server stays offline.")
    }
  }
  private var header: some View {
    VStack(alignment: .leading, spacing: 15) {
      HStack(spacing: 12) {
        Image(nsImage: NSApplication.shared.applicationIconImage)
          .resizable().scaledToFit().frame(width: 52, height: 52)
        VStack(alignment: .leading, spacing: 3) {
          Text("Orchard Coordinator").font(.title2.bold())
          Text(ProcessInfo.processInfo.hostName).foregroundStyle(.secondary)
        }
        Spacer()
        HStack(spacing: 7) {
          Circle().fill(
            controller.running ? Color.green : controller.idle ? Color.secondary : Color.orange
          ).frame(width: 8, height: 8)
          Text(controller.phase.rawValue).font(.callout.weight(.medium))
        }.padding(.horizontal, 11).padding(.vertical, 6).background(.quaternary, in: Capsule())
      }
      HStack(spacing: 10) {
        Image(systemName: settings.network ? "lock" : "desktopcomputer").foregroundStyle(.secondary)
        Text(settings.address).font(.system(.body, design: .monospaced)).lineLimit(1)
          .truncationMode(.middle).textSelection(.enabled)
        Button {
          controller.copy(settings.address, label: "Address")
        } label: {
          Image(systemName: "doc.on.doc")
        }.buttonStyle(.borderless).help("Copy dashboard address").disabled(
          settings.serverProblem != nil)
        Spacer()
        Button("Open Dashboard") { controller.open() }.disabled(!controller.running)
      }.padding(11).background(.background, in: RoundedRectangle(cornerRadius: 10))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(.quaternary))
    }.padding(.horizontal, 23).padding(.vertical, 17)
      .background(
        LinearGradient(
          colors: [tint.opacity(0.1), .clear], startPoint: .topLeading, endPoint: .bottomTrailing))
  }
  private var server: some View {
    Form {
      Section {
        Picker("Access", selection: config.network) {
          Text("This Mac only").tag(false)
          Text("Network · HTTPS").tag(true)
        }.frame(maxWidth: .infinity)
        TextField("Dashboard port", text: config.port).monospacedDigit()
        if settings.network {
          TextField("Hostname", text: config.hostname, prompt: Text("compute.example.com"))
          pathRow("Certificate chain", path: config.certificate)
          pathRow("Private key", path: config.privateKey)
          SecureField("Key passphrase", text: config.passphrase, prompt: Text("Optional"))
        }
      } header: {
        Label("Dashboard", systemImage: "network")
      } footer: {
        Text(
          settings.network
            ? "Listens on all IPv4 interfaces. Use a trusted PEM certificate for the hostname that workers and browsers will use."
            : "Only apps and browsers on this Mac can reach the server.")
      }.disabled(!controller.idle)
      Section {
        HStack {
          SecureField("Admin key", text: config.admin).disabled(!controller.idle)
          Button("Generate") { rotate = true }.disabled(!controller.idle)
          Button("Copy key") { controller.copy(settings.admin, label: "Admin key") }.disabled(
            settings.admin.isEmpty)
        }
      } header: {
        Label("Authentication", systemImage: "key")
      } footer: {
        Text(
          "Use this key to sign in to the dashboard. Start Server saves your configuration in Keychain."
        )
      }
      Section {
        Toggle("Start server when this app opens", isOn: config.autoStart)
        Toggle("Prevent idle sleep while serving", isOn: config.keepAwake)
      }.disabled(!controller.idle)
    }.formStyle(.grouped).disabled(controller.locked)
  }
  private func pathRow(_ label: String, path: Binding<String>, database: Bool = false) -> some View
  {
    HStack {
      Text(label)
      Spacer()
      Text(path.wrappedValue.isEmpty ? "Choose a PEM file" : path.wrappedValue)
        .foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
        .help(path.wrappedValue).textSelection(.enabled)
      if database {
        Button("Folder…") { pick(path, folder: true) }.help("Use orchard.db in a selected folder")
      }
      Button(database ? "Existing…" : "Choose…") { pick(path, folder: false) }
    }
  }
  private func pick(_ path: Binding<String>, folder: Bool) {
    let panel = NSOpenPanel()
    panel.canChooseDirectories = folder
    panel.canChooseFiles = !folder
    panel.canCreateDirectories = folder
    panel.allowsMultipleSelection = false
    if panel.runModal() == .OK, let url = panel.url {
      path.wrappedValue = folder ? url.appendingPathComponent("orchard.db").path : url.path
    }
  }
  private var storage: some View {
    Form {
      Section {
        pathRow("Database", path: config.database, database: true).disabled(!controller.idle)
        Picker("Artifacts", selection: config.useR2) {
          Text("Local ZIPs").tag(false)
          Text("Cloudflare R2").tag(true)
        }.disabled(!controller.idle)
      } header: {
        Label("Data location", systemImage: "externaldrive")
      } footer: {
        Text(
          "Jobs, keys and history stay in this database. Select an existing orchard.db only after stopping its other coordinator."
        )
      }
      if settings.useR2 {
        Section {
          TextField("Account ID", text: config.account)
          TextField("Bucket name", text: config.bucket)
          SecureField("Access key ID", text: config.accessKey)
          SecureField("Secret access key", text: config.secretKey)
          DisclosureGroup("Custom S3 endpoint") {
            TextField("Endpoint", text: config.endpoint, prompt: Text("Automatic"))
            TextField("Region", text: config.region)
          }
        } header: {
          HStack {
            Label("Cloudflare R2", systemImage: "cloud")
            Spacer()
            Button("Test Connection") { controller.start(test: true) }
          }
        } footer: {
          Text(
            "Use a private bucket with an Object Read & Write token. Testing writes, checks and deletes a small probe file."
          )
        }.disabled(!controller.idle)
        HStack {
          Button("Copy CORS policy") { controller.copy(settings.cors, label: "Bucket CORS policy") }
          Link(
            "Bucket setup",
            destination: URL(string: "https://developers.cloudflare.com/r2/buckets/cors/")!)
        }
        Section {
          TextField("Maximum file (GB)", text: config.fileGB)
          TextField("Maximum job output (GB)", text: config.jobGB)
          TextField("Total storage budget (GB)", text: config.budgetGB)
          TextField("Retention (days)", text: config.days)
        } header: {
          Text("Storage limits")
        } footer: {
          Text(
            "Changing retention also affects existing unpinned files. Expired files are deleted automatically."
          )
        }.disabled(!controller.idle)
      }
      Section {
        TextField("Storage budget (MiB)", text: config.localBudgetMiB)
        TextField("Retention (days)", text: config.localDays)
      } header: {
        Label("Local results", systemImage: "archivebox")
      } footer: {
        Text(
          "Local ZIPs can be up to 12 MiB each. The budget counts encoded results in SQLite. Zero means no limit. A positive retention period automatically deletes older local results, including existing ones, even when R2 is enabled."
        )
      }.disabled(!controller.idle)
    }.formStyle(.grouped).disabled(controller.locked)
  }
  private var activity: some View {
    VStack(alignment: .leading, spacing: 20) {
      HStack(spacing: 12) {
        counter("Workers online", controller.fleet?.online)
        counter("Running", controller.fleet?.running)
        counter("Queued", controller.fleet?.queued)
      }
      Label("Server events", systemImage: "list.bullet.rectangle").font(.headline)
      ScrollView {
        VStack(alignment: .leading, spacing: 9) {
          if controller.history.isEmpty {
            Text("Events will appear when you start the server.").foregroundStyle(.secondary)
          }
          ForEach(Array(controller.history.enumerated()), id: \.offset) { _, line in Text(line) }
        }.textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading).padding()
      }.font(.system(.callout, design: .monospaced)).background(
        .background, in: RoundedRectangle(cornerRadius: 10))
    }.padding(24)
  }
  private func counter(_ name: String, _ count: Int?) -> some View {
    VStack(alignment: .leading, spacing: 6) {
      Text(name).foregroundStyle(.secondary)
      Text(count.map(String.init) ?? "—").font(.title.bold()).monospacedDigit()
    }.frame(maxWidth: .infinity, alignment: .leading).padding().background(
      .background, in: RoundedRectangle(cornerRadius: 10))
  }
  private func stop(_ restart: Bool) {
    if (controller.fleet?.running ?? 0) > 0 {
      stopChoice = restart
    } else {
      controller.stop(restart: restart)
    }
  }
  private var footer: some View {
    VStack(alignment: .leading, spacing: 10) {
      if let problem = controller.failure {
        Label(problem, systemImage: "exclamationmark.triangle.fill").foregroundStyle(.red)
          .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
      }
      HStack {
        if !controller.idle && !controller.running { ProgressView().controlSize(.small) }
        Text(
          controller.note
            ?? (controller.running
              ? "Serving until you stop the server or quit."
              : settings != controller.saved ? "Unsaved settings" : "Saved in Keychain")
        )
        .foregroundStyle(.secondary).font(.callout).lineLimit(2)
        Spacer()
        if controller.locked {
          Button("Retry Keychain") { controller.load() }
        } else if controller.idle {
          Button("Save") { controller.save() }.disabled(settings == controller.saved)
          Button("Start Server") { controller.start() }.buttonStyle(.borderedProminent)
            .keyboardShortcut(.defaultAction)
        } else if controller.running {
          Button("Restart") { stop(true) }
          Button("Stop Server", role: .destructive) { stop(false) }
        } else if controller.phase != .stopping {
          Button("Cancel") { controller.stop() }
        }
      }.controlSize(.large)
    }.padding(.horizontal, 22).padding(.vertical, 15)
  }
}

struct CoordinatorMenu: View {
  @ObservedObject var controller: Controller
  @Environment(\.openWindow) private var openWindow
  var body: some View {
    Text("Orchard Coordinator · " + controller.phase.rawValue)
    if let fleet = controller.fleet {
      Text(
        "\(fleet.online ?? 0) Workers online · \(fleet.running ?? 0) running · \(fleet.queued ?? 0) queued"
      )
    }
    Divider()
    Button("Show Coordinator") {
      NSApplication.shared.activate(ignoringOtherApps: true)
      openWindow(id: "coordinator")
    }
    Button("Open Dashboard") { controller.open() }.disabled(!controller.running)
    Button("Copy Dashboard Address") {
      controller.copy(controller.settings.address, label: "Address")
    }.disabled(!controller.running)
    Divider()
    Button("Quit Orchard Coordinator") { NSApp.terminate(nil) }
  }
}
