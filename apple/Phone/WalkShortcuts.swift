import AppIntents
import SwiftUI

struct SiriConversation {
    let base: URL
    let id: String
    let answer: ConversationHistory.Message
    var pendingKey: String { "siriPending." + base.absoluteString + "#" + id }

    static func remember(_ session: String, on base: URL) {
        guard UUID(uuidString: session) != nil else { return }
        UserDefaults.standard.set(base.absoluteString + "#" + session, forKey: "siriTarget")
    }

    static func useLocal() {
        UserDefaults.standard.removeObject(forKey: "siriTarget")
    }

    static func rememberedSession(on base: URL) -> String? {
        let target = UserDefaults.standard.string(forKey: "siriTarget") ?? ""
        let prefix = base.absoluteString + "#"
        guard target.hasPrefix(prefix) else { return nil }
        let id = String(target.dropFirst(prefix.count))
        return UUID(uuidString: id) == nil ? nil : id
    }

    static func load() async throws -> Self? {
        let base = PhoneAPI.base
        guard let id = rememberedSession(on: base) else { return nil }
        let url = base.appendingPathComponent("api/mobile/history").appendingPathComponent(id)
        let data = try await PhoneAPI.request(url)
        let rows = try JSONDecoder().decode(ConversationHistory.History.self, from: data).messages
        guard let answer = rows.filter({ $0.role == "assistant" }).max(by: { $0.seq < $1.seq }) else {
            throw WalkError(message: "There is no answer yet in this conversation.")
        }
        guard id == rememberedSession(on: base), base == PhoneAPI.base else {
            throw WalkError(message: "The selected conversation changed. Please try again.")
        }
        return Self(base: base, id: id, answer: answer)
    }
}

enum SiriWalk {
    static func ask(_ message: String, locally: Bool = false) async throws -> String {
        if locally {
            let answer = try await LocalWalk.shared.ask(message)
            SiriConversation.useLocal()
            return answer
        }
        guard let chat = try await SiriConversation.load() else { return try await LocalWalk.shared.ask(message) }
        let packet = ["session_id": chat.id, "message_id": chat.answer.id,
                      "text": message, "request_id": UUID().uuidString]
        _ = try await PhoneAPI.request(chat.base.appendingPathComponent("api/wrist"), body: packet)
        UserDefaults.standard.set(chat.answer.id, forKey: chat.pendingKey)
        // Poll briefly so quick replies return inline in a single Siri turn.
        let historyURL = chat.base.appendingPathComponent("api/mobile/history").appendingPathComponent(chat.id)
        for _ in 0..<12 {
            try? await Task.sleep(for: .seconds(1))
            guard let data = try? await PhoneAPI.request(historyURL, timeout: 8),
                  let history = try? JSONDecoder().decode(ConversationHistory.History.self, from: data) else {
                continue
            }
            if let failed = history.failed_error, !failed.isEmpty {
                return failed
            }
            if let latest = history.messages.filter({ $0.role == "assistant" }).max(by: { $0.seq < $1.seq }),
               latest.id != chat.answer.id {
                UserDefaults.standard.removeObject(forKey: chat.pendingKey)
                return latest.markdown_text
            }
        }
        return "Walk accepted your message. Ask me to read your Walk answer in a moment."
    }

    static func read() async throws -> String {
        guard let chat = try await SiriConversation.load() else {
            return await LocalWalk.shared.readAnswer()
        }
        if UserDefaults.standard.string(forKey: chat.pendingKey) == chat.answer.id {
            return "No new answer yet. Check Walk for progress or delivery issues."
        }
        return chat.answer.markdown_text
    }
}

struct AskWalkIntent: AppIntent {
    static let title: LocalizedStringResource = "Ask Walk"
    static let openAppWhenRun = true
    static var authenticationPolicy: IntentAuthenticationPolicy { .requiresAuthentication }
    @Parameter(title: "Message", requestValueDialog: "What would you like to ask?")
    var message: String

    func perform() async throws -> some IntentResult {
        if let chat = try await SiriConversation.load() {
            let packet = ["session_id": chat.id, "message_id": chat.answer.id,
                          "text": message, "request_id": UUID().uuidString]
            _ = try await PhoneAPI.request(chat.base.appendingPathComponent("api/wrist"), body: packet)
            UserDefaults.standard.set(chat.answer.id, forKey: chat.pendingKey)
            WalkRoute.answers.open()
        } else {
            _ = try await LocalWalk.shared.ask(message, canNavigate: true)
            WalkRoute.walk.open()
        }
        return .result()
    }
}

struct ReadWalkIntent: AppIntent {
    static let title: LocalizedStringResource = "Read Walk Answer"
    static var authenticationPolicy: IntentAuthenticationPolicy { .requiresAuthentication }
    func perform() async throws -> some IntentResult & ProvidesDialog {
        let answer = try await SiriWalk.read()
        return .result(dialog: "\(answer)")
    }
}

struct AskLocalWalkIntent: AppIntent {
    static let title: LocalizedStringResource = "Ask Walk on iPhone"
    static var authenticationPolicy: IntentAuthenticationPolicy { .requiresAuthentication }
    @Parameter(title: "Message", requestValueDialog: "What would you like to ask Walk?")
    var message: String

    func perform() async throws -> some IntentResult & ProvidesDialog {
        let answer = try await SiriWalk.ask(message, locally: true)
        return .result(dialog: "\(answer)")
    }
}

struct OpenWalkConversationIntent: AppIntent {
    static let title: LocalizedStringResource = "Open Walk Conversation"
    static let openAppWhenRun = true
    static var authenticationPolicy: IntentAuthenticationPolicy { .requiresAuthentication }

    func perform() async throws -> some IntentResult {
        let route: WalkRoute = SiriConversation.rememberedSession(on: PhoneAPI.base) == nil ? .walk : .recent
        route.open()
        return .result()
    }
}

struct ShowWalkConversationsIntent: AppIntent {
    static let title: LocalizedStringResource = "Show Walk Conversations"
    static let openAppWhenRun = true
    static var authenticationPolicy: IntentAuthenticationPolicy { .requiresAuthentication }

    func perform() async throws -> some IntentResult {
        WalkRoute.conversations.open()
        return .result()
    }
}

struct StartWalkVoiceModeIntent: AppIntent {
    static let title: LocalizedStringResource = "Start Walk Voice Mode"
    static let openAppWhenRun = true
    static var authenticationPolicy: IntentAuthenticationPolicy { .requiresAuthentication }

    func perform() async throws -> some IntentResult {
        UserDefaults.standard.set(true, forKey: "pocketWalkMode")
        let route: WalkRoute = SiriConversation.rememberedSession(on: PhoneAPI.base) == nil ? .walk : .recent
        route.open()
        return .result()
    }
}

struct WalkShortcuts: AppShortcutsProvider {
    static var shortcutTileColor: ShortcutTileColor { .navy }

    static var appShortcuts: [AppShortcut] {
        AppShortcut(intent: AskWalkIntent(), phrases: [
            "Ask \(.applicationName)", "Send a message with \(.applicationName)"
        ], shortTitle: "Ask Walk", systemImageName: "mic.fill")
        AppShortcut(intent: ReadWalkIntent(), phrases: [
            "Read my \(.applicationName) answer", "Read my last \(.applicationName) answer"
        ], shortTitle: "Read Walk Answer", systemImageName: "speaker.wave.2.fill")
        AppShortcut(intent: AskLocalWalkIntent(), phrases: [
            "Ask \(.applicationName) on my iPhone"
        ], shortTitle: "Ask Walk on iPhone", systemImageName: "iphone")
        AppShortcut(intent: OpenWalkConversationIntent(), phrases: [
            "Open my \(.applicationName) conversation", "Continue \(.applicationName)"
        ], shortTitle: "Open Walk Conversation", systemImageName: "waveform")
        AppShortcut(intent: ShowWalkConversationsIntent(), phrases: [
            "Show \(.applicationName) conversations"
        ], shortTitle: "Show Walk Conversations", systemImageName: "bubble.left.and.bubble.right")
        AppShortcut(intent: StartWalkVoiceModeIntent(), phrases: [
            "Start \(.applicationName) voice mode", "Talk to \(.applicationName)"
        ], shortTitle: "Start Voice Mode", systemImageName: "headphones")
    }
}
