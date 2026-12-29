import SwiftUI
import WatchKit

@main
struct DogWalkApp: App {
    @WKApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    var body: some Scene {
        WindowGroup {
            RootView().environmentObject(delegate.walk)
        }
    }
}

@MainActor
final class AppDelegate: NSObject, WKApplicationDelegate {
    let walk = WalkManager()

    func handleActiveWorkoutRecovery() {
        Task { await walk.recover() }
    }
}
