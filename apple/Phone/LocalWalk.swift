import FoundationModels
import SwiftUI

enum WalkRoute: String, Identifiable {
    case walk, conversations, project, answers, recent
    var id: String { rawValue }
    static let preference = "walkRequestedRoute"

    func open() { UserDefaults.standard.set(rawValue, forKey: Self.preference) }
}

@available(iOS 26.0, *)
@Generable private enum WalkNavigation {
    case conversations
    case newProjectConversation
    case answers
    case recentConversation
    case unsupported

    var route: WalkRoute? {
        switch self {
        case .conversations: .conversations
        case .newProjectConversation: .project
        case .answers: .answers
        case .recentConversation: .recent
        case .unsupported: nil
        }
    }
}

@MainActor @Observable final class LocalWalk {
    static let shared = LocalWalk()
    private static let key = "localWalkMessages"
    private(set) var messages: [ConversationHistory.Message]
    private(set) var responding = false
    var latestAnswer: String? { messages.last(where: { $0.role == "assistant" })?.markdown_text }

    private init() {
        messages = UserDefaults.standard.data(forKey: Self.key)
            .flatMap { try? JSONDecoder().decode([ConversationHistory.Message].self, from: $0) } ?? []
    }

    func ask(_ input: String, canNavigate: Bool = false) async throws -> String {
        let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { throw WalkError(message: "Say what you’d like to ask Walk.") }
        guard !responding else { throw WalkError(message: "Walk is still answering your last message.") }
        responding = true
        defer { responding = false }

        if canNavigate, let route = try? await navigation(for: text) {
            route.open()
            return "Opening Walk."
        }
        guard #available(iOS 26.0, *), SystemLanguageModel.default.isAvailable else {
            throw WalkError(message: "On-device answers need Apple Intelligence on this iPhone.")
        }
        let context = messages.suffix(6).map { "\($0.role): \(String($0.markdown_text.prefix(600)))" }.joined(separator: "\n")
        append(text, role: "user")
        let model = LanguageModelSession(instructions: """
            You are Walk, a small on-device assistant. Answer in conversational language, usually in one to three sentences that sound natural aloud.
            You can answer general questions and explain how to open conversations, view answers, or choose a project in Walk.
            You do not have access to project files, desktop conversations, or external systems. Do not claim to have taken actions.
            """)
        let answer = try await model.respond(to: Prompt("""
            Recent conversation:
            \(context)

            New user message:
            \(text.prefix(2000))
            """)).content
        append(answer, role: "assistant")
        return answer
    }

    func readAnswer() -> String {
        if responding { return "Walk is still answering your last message." }
        if messages.last?.role == "user" { return "There is no new Walk answer yet." }
        return latestAnswer ?? "There is no Walk answer yet. Ask Walk a question first."
    }

    private func navigation(for text: String) async throws -> WalkRoute? {
        let words = text.lowercased().split { !$0.isLetter }
        guard let first = words.first, ["open", "show", "find", "go"].contains(first) else { return nil }
        if words == ["open", "conversations"] { return .conversations }
        if words == ["show", "answers"] { return .answers }
        if words == ["open", "projects"] { return .project }
        if words == ["open", "my", "last", "conversation"] { return .recent }
        guard #available(iOS 26.0, *), SystemLanguageModel.default.isAvailable else { return nil }
        let model = LanguageModelSession(instructions: """
            Select a Walk screen only when the user explicitly requests it. The available screens are the conversation list, the new project conversation form,
            the answers list, and the most recently used conversation. Return unsupported for requests to look up information, execute a task,
            or select a specific conversation by name.
            """)
        return try await model.respond(to: Prompt(String(text.prefix(400))), generating: WalkNavigation.self).content.route
    }

    private func append(_ text: String, role: String) {
        messages.append(.init(id: UUID().uuidString, role: role, markdown_text: text, seq: (messages.last?.seq ?? 0) + 1))
        messages = Array(messages.suffix(40))
        if let data = try? JSONEncoder().encode(messages) { UserDefaults.standard.set(data, forKey: Self.key) }
    }
}

struct LocalWalkView: View {
    @State private var walk = LocalWalk.shared
    @State private var speaker = AnswerSpeaker()
    @State private var voice = PhoneVoiceCapture()
    @State private var draft = ""
    @State private var error = ""
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            ScrollViewReader { scroll in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 16) {
                        if walk.messages.isEmpty {
                            ContentUnavailableView("Start a Walk conversation", systemImage: "waveform",
                                                   description: Text("Ask a question, or say “open conversations.”"))
                        }
                        ForEach(walk.messages) { message in
                            let isUser = message.role == "user"
                            VStack(alignment: .leading, spacing: 6) {
                                Text(isUser ? "You" : "Walk").font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                                Text(message.markdown_text).textSelection(.enabled)
                                if !isUser {
                                    Button("Listen / Stop", systemImage: "speaker.wave.2") {
                                        do { try speaker.toggle(message.markdown_text) }
                                        catch { self.error = error.localizedDescription }
                                    }.font(.footnote).disabled(voice.isListening)
                                }
                            }
                            .padding(12)
                            .background(isUser ? Color.accentColor.opacity(0.1) : Color(uiColor: .secondarySystemBackground),
                                        in: RoundedRectangle(cornerRadius: 14))
                            .frame(maxWidth: .infinity, alignment: isUser ? .trailing : .leading)
                        }
                        if walk.responding { ProgressView("Walk is answering on this iPhone…") }
                        if !error.isEmpty { Text(error).font(.footnote).foregroundStyle(.secondary) }
                        Color.clear.frame(height: 1).id("local-walk-end")
                    }.padding()
                }
                .defaultScrollAnchor(.bottom)
                .onChange(of: walk.messages.last?.id) { _, _ in scroll.scrollTo("local-walk-end", anchor: .bottom) }
                .safeAreaInset(edge: .bottom) {
                    VStack(alignment: .leading, spacing: 8) {
                        PhoneVoiceInput(title: "Ask Walk", text: $draft, onStart: speaker.stop,
                                        onSend: { Task { await send() } }, capture: voice)
                            .disabled(walk.responding)
                        if !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                            Button("Send", systemImage: "arrow.up.circle") { Task { await send() } }
                                .disabled(walk.responding || voice.isListening)
                        }
                    }
                    .padding()
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(.regularMaterial)
                }
            }
            .navigationTitle("Walk on iPhone")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("Done") { dismiss() } }
        }
        .task { SiriConversation.useLocal() }
        .onDisappear { speaker.stop() }
    }

    @MainActor private func send() async {
        guard !walk.responding else { return }
        let text = draft
        draft = ""
        error = ""
        do { _ = try await walk.ask(text, canNavigate: true) }
        catch {
            draft = text
            self.error = error.localizedDescription
        }
    }
}
