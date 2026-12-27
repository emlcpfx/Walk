import AVFoundation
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

    static var capabilityNotice: String? {
        if #available(iOS 26.0, *) {
            switch SystemLanguageModel.default.availability {
            case .available:
                return nil
            case .unavailable(.deviceNotEligible):
                return "On-device Ask Walk requires an Apple Intelligence-capable iPhone. Desktop bridge conversations still work."
            case .unavailable(.appleIntelligenceNotEnabled):
                return "Turn on Apple Intelligence in iPhone Settings to use project-free Ask Walk."
            case .unavailable(.modelNotReady):
                return "Apple Intelligence is still preparing on this iPhone. Try Ask Walk again shortly."
            case .unavailable:
                return "Apple Intelligence is currently unavailable on this iPhone. Desktop bridge conversations still work."
            }
        }
        return "Project-free Ask Walk requires iOS 26 and Apple Intelligence. Desktop bridge conversations still work."
    }

    private static var storageURL: URL? {
        guard let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first else {
            return nil
        }
        let folder = dir.appendingPathComponent("WalkPrivate", isDirectory: true)
        try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        var mutableFolder = folder
        try? mutableFolder.setResourceValues(values)
        return folder.appendingPathComponent("local_walk_messages.json")
    }

    private init() {
        if let url = Self.storageURL, let data = try? Data(contentsOf: url),
           let decoded = try? JSONDecoder().decode([ConversationHistory.Message].self, from: data) {
            messages = decoded
        } else if let legacy = UserDefaults.standard.data(forKey: Self.key),
                  let decoded = try? JSONDecoder().decode([ConversationHistory.Message].self, from: legacy) {
            messages = decoded
            Self.persist(decoded)
            UserDefaults.standard.removeObject(forKey: Self.key)
        } else {
            messages = []
        }
    }

    private static func persist(_ rows: [ConversationHistory.Message]) {
        guard let url = storageURL, let data = try? JSONEncoder().encode(rows) else { return }
        try? data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        UserDefaults.standard.removeObject(forKey: key)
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
            throw WalkError(message: Self.capabilityNotice ?? "On-device answers need Apple Intelligence on this iPhone.")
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
        let words = text.lowercased().split { !$0.isLetter }.map(String.init)
        guard let first = words.first,
              ["open", "show", "find", "go", "start", "resume", "switch", "take", "view", "list"].contains(first) else {
            return nil
        }
        if words == ["open", "conversations"] || words == ["show", "conversations"] || words == ["list", "conversations"] {
            return .conversations
        }
        if words == ["show", "answers"] || words == ["open", "answers"] {
            return .answers
        }
        if words == ["open", "projects"] || words == ["new", "project"] || words.contains("project") && words.contains("chat") {
            return .project
        }
        if words == ["open", "my", "last", "conversation"] || words == ["resume", "my", "conversation"]
            || words == ["last", "conversation"] || words == ["recent", "conversation"] {
            return .recent
        }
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
        Self.persist(messages)
    }
}

struct LocalWalkView: View {
    @State private var walk = LocalWalk.shared
    private var speaker = AnswerSpeaker.shared
    @State private var voice = PhoneVoiceCapture()
    @State private var draft = ""
    @State private var error = ""
    @State private var isVisible = false
    @AppStorage("localWalkUseBridgeKokoro") private var useBridgeKokoro = false
    @State private var localSynthesizer = AVSpeechSynthesizer()
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            ScrollViewReader { scroll in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 16) {
                        if let notice = LocalWalk.capabilityNotice {
                            Label(notice, systemImage: "exclamationmark.triangle.fill")
                                .font(.footnote)
                                .foregroundStyle(.orange)
                        }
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
                                    HStack(spacing: 14) {
                                        Button(speaker.buttonTitle(for: message.id), systemImage: speaker.buttonIcon(for: message.id)) {
                                            speaker.toggle(message.id, text: message.markdown_text, desktop: PhoneAPI.base)
                                        }
                                        .font(.footnote)
                                        .disabled(voice.isListening)
                                        .accessibilityHint("Sends this answer to your bridge to generate Kokoro audio.")
                                        Button("Replay", systemImage: "arrow.counterclockwise") {
                                            speaker.replay(message.id, text: message.markdown_text, desktop: PhoneAPI.base)
                                        }
                                        .font(.footnote)
                                        .disabled(voice.isListening)
                                    }
                                    if speaker.selectedID == message.id, let error = speaker.error {
                                        Text(error).font(.footnote).foregroundStyle(.orange)
                                            .accessibilityAddTraits(.updatesFrequently)
                                    }
                                }
                            }
                            .padding(12)
                            .background(isUser ? Color.accentColor.opacity(0.1) : Color(uiColor: .secondarySystemBackground),
                                        in: RoundedRectangle(cornerRadius: 14))
                            .frame(maxWidth: .infinity, alignment: isUser ? .trailing : .leading)
                        }
                        Color.clear.frame(height: 1).id("local-walk-end")
                    }.padding()
                }
                .defaultScrollAnchor(.bottom)
                .onChange(of: walk.messages.last?.id) { _, _ in scroll.scrollTo("local-walk-end", anchor: .bottom) }
                .safeAreaInset(edge: .bottom) {
                    VStack(alignment: .leading, spacing: 8) {
                        stateBanner
                        PhoneVoiceInput(title: "Ask Walk", text: $draft, onStart: { speaker.pause(deactivateSession: false) },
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
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Toggle("Kokoro", isOn: $useBridgeKokoro)
                        .toggleStyle(.button)
                        .font(.caption)
                        .help("Send on-device answers to your bridge for Kokoro speech")
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
        .onAppear { isVisible = true }
        .onDisappear {
            isVisible = false
            voice.stop()
            speaker.stop()
            localSynthesizer.stopSpeaking(at: .immediate)
        }
        .onChange(of: speaker.finishedSequence) { _, _ in
            guard isVisible, !WatchPresence.shared.isActiveOnWrist,
                  let finishedID = speaker.lastFinishedID,
                  walk.messages.contains(where: { $0.id == finishedID }) else { return }
            Task { @MainActor in
                do { try await Task.sleep(for: .milliseconds(250)) }
                catch { return }
                guard isVisible, !WatchPresence.shared.isActiveOnWrist,
                      !speaker.isPlaying, !speaker.isPreparing,
                      !voice.isListening, !walk.responding,
                      draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
                await voice.start(updating: $draft, automatic: true, onSend: { Task { await send() } })
            }
        }
    }

    @ViewBuilder
    private var stateBanner: some View {
        if voice.isListening {
            Label(voice.isRecording ? "Listening — say “send reply” to send" : "Starting microphone…",
                  systemImage: "waveform")
                .font(.footnote.weight(.semibold))
                .foregroundStyle(.green)
        } else if walk.responding {
            HStack(spacing: 6) {
                ProgressView().controlSize(.small)
                Text("Walk is answering on this iPhone…").font(.footnote)
            }
        } else if !error.isEmpty {
            Label(error, systemImage: "exclamationmark.triangle.fill")
                .font(.footnote)
                .foregroundStyle(.orange)
        } else if speaker.isPreparing {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("Preparing Kokoro audio…").font(.footnote)
                Spacer()
                Button("Cancel") { speaker.stop() }.font(.footnote)
            }
        } else if speaker.isPlaying || speaker.isPaused,
                  let activeID = speaker.selectedID,
                  let activeMsg = walk.messages.first(where: { $0.id == activeID }) {
            HStack(spacing: 8) {
                Image(systemName: speaker.isPlaying ? "waveform" : "pause.circle")
                    .foregroundStyle(Color.accentColor)
                Text(speaker.isPlaying ? "Playing Kokoro reply" : "Kokoro reply paused")
                    .font(.footnote.weight(.medium))
                Spacer()
                Button(speaker.buttonTitle(for: activeID), systemImage: speaker.buttonIcon(for: activeID)) {
                    speaker.toggle(activeID, text: activeMsg.markdown_text, desktop: PhoneAPI.base)
                }
                .labelStyle(.iconOnly)
                Button("Replay", systemImage: "arrow.counterclockwise") {
                    speaker.replay(activeID, text: activeMsg.markdown_text, desktop: PhoneAPI.base)
                }
                .labelStyle(.iconOnly)
            }
        } else if let error = speaker.error {
            Label(error, systemImage: "speaker.slash")
                .font(.footnote)
                .foregroundStyle(.orange)
        }
    }

    @MainActor private func send() async {
        guard !walk.responding else { return }
        let text = draft
        draft = ""
        error = ""
        let previousCount = walk.messages.count
        do {
            _ = try await walk.ask(text, canNavigate: true)
            if walk.messages.count > previousCount,
               let reply = walk.messages.last(where: { $0.role == "assistant" }),
               !WatchPresence.shared.isActiveOnWrist && !voice.isListening {
                if useBridgeKokoro {
                    speaker.play(reply.id, text: reply.markdown_text, desktop: PhoneAPI.base, automatic: true)
                } else {
                    localSynthesizer.stopSpeaking(at: .immediate)
                    let utterance = AVSpeechUtterance(string: reply.markdown_text)
                    localSynthesizer.speak(utterance)
                }
            }
        } catch {
            draft = text
            self.error = error.localizedDescription
        }
    }
}
