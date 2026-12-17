import AppKit
import Darwin
import SwiftUI

@MainActor final class AppDelegate: NSObject, NSApplicationDelegate {
  let controller = Controller()
  func applicationDidFinishLaunching(_ notification: Notification) {
    NSApp.activate(ignoringOtherApps: true)
    controller.load()
  }
  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
  func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
    controller.terminate()
  }
}

@main @MainActor struct CoordinatorApp: App {
  @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate
  init() { signal(SIGPIPE, SIG_IGN) }
  var body: some Scene {
    Window("Orchard Coordinator", id: "coordinator") {
      CoordinatorView(controller: delegate.controller)
    }
    .defaultSize(width: 630, height: 715)
    .windowResizability(.contentMinSize)
    MenuBarExtra("Orchard Coordinator", image: "OrchardMenuTemplate") {
      CoordinatorMenu(controller: delegate.controller)
    }
  }
}
