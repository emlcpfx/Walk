import AppIntents
import Foundation
import WatchConnectivity

private func siriOnPhone(_ packet: [String: String]) async throws -> String {
    let link = Link.shared
    for _ in 0..<12 {
        if WCSession.default.activationState == .activated && WCSession.default.isReachable {
            let data = try await link.request(packet)
            return try JSONDecoder().decode(String.self, from: data)
        }
        try await Task.sleep(for: .milliseconds(250))
    }
    throw WalkError(message: "Walk couldn’t reach the paired iPhone.")
}

struct WristAskWalkIntent: AppIntent {
    static var title: LocalizedStringResource = "Ask Walk"
    static var authenticationPolicy: IntentAuthenticationPolicy { .requiresAuthentication }
    @Parameter(title: "Message", requestValueDialog: "What would you like to ask?")
    var message: String

    func perform() async throws -> some IntentResult & ProvidesDialog {
        let answer = try await siriOnPhone(["action": "siriAsk", "text": message])
        return .result(dialog: "\(answer)")
    }
}

struct WristReadWalkIntent: AppIntent {
    static var title: LocalizedStringResource = "Read Walk Answer"
    static var authenticationPolicy: IntentAuthenticationPolicy { .requiresAuthentication }

    func perform() async throws -> some IntentResult & ProvidesDialog {
        let answer = try await siriOnPhone(["action": "siriRead"])
        return .result(dialog: "\(answer)")
    }
}

struct WristWalkShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(intent: WristAskWalkIntent(), phrases: ["Ask \(.applicationName)"],
                    shortTitle: "Ask Walk", systemImageName: "mic.fill")
        AppShortcut(intent: WristReadWalkIntent(), phrases: ["Read my \(.applicationName) answer"],
                    shortTitle: "Read Walk Answer", systemImageName: "speaker.wave.2.fill")
    }
}
