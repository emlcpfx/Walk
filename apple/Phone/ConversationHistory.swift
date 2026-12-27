import SwiftUI

struct RecentWalkConversation: View {
    @State private var answer: Answer?
    @State private var session: String?
    @State private var message = ""
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Group {
                if let session {
                    ConversationHistory(session: session, replyTo: answer, title: answer?.title ?? "Conversation")
                } else if !message.isEmpty {
                    ContentUnavailableView("Conversation unavailable", systemImage: "bubble.left", description: Text(message))
                } else {
                    ProgressView("Opening conversation…")
                }
            }
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Done") { dismiss() } } }
            .task {
                if let remembered = SiriConversation.rememberedSession(on: PhoneAPI.base) {
                    session = remembered
                    return
                }
                do {
                    let answers = try JSONDecoder().decode([Answer].self, from: await PhoneAPI.send(["action": "inbox"]))
                    answer = answers.first
                    session = answer?.session
                    if answer == nil { message = "Start a Walk conversation or open a project conversation." }
                } catch { message = error.localizedDescription }
            }
        }
    }
}

struct ConversationHistory: View {
    struct Message: Codable, Identifiable {
        let id, role, markdown_text: String
        let seq: Int
    }
    struct History: Decodable {
        let messages: [Message]
        let execution_state: String?
        let failed_request_id: String?
    }
    private struct Pending: Equatable {
        let id, text: String
        let after: Int
    }

    let session: String
    var provider: String? = nil
    var thread: String? = nil
    var replyTo: Answer? = nil
    var title = "Conversation"
    private let desktop = PhoneAPI.base
    @State private var draft = ""
    @State private var rows: [Message] = []
    @State private var pending: Pending?
    @State private var submitting = false
    @State private var loading = false
    @State private var loaded = false
    @State private var more = false
    @State private var status = ""
    @State private var speaker = AnswerSpeaker()
    @State private var voice = PhoneVoiceCapture()
    @AccessibilityFocusState private var focusedStatus: Bool

    var body: some View {
        ScrollViewReader { scroll in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 16) {
                    if more {
                        Button("Earlier messages") { Task { await refresh(older: true) } }.disabled(loading)
                    }
                    if !loaded && loading { ProgressView("Loading conversation…") }
                    if rows.isEmpty && !loaded, let replyTo {
                        messageRow(.init(id: replyTo.id, role: "assistant", markdown_text: replyTo.body, seq: 0))
                    }
                    if rows.isEmpty && loaded && pending == nil {
                        ContentUnavailableView("No messages yet", systemImage: "bubble.left")
                    }
                    ForEach(rows) { messageRow($0) }
                    if let pending, sentMessageSequence(pending) == nil {
                        messageRow(.init(id: pending.id, role: "user", markdown_text: pending.text, seq: pending.after))
                    }
                    if !status.isEmpty {
                        Label(status, systemImage: pending == nil ? "info.circle" : "clock")
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .accessibilityFocused($focusedStatus)
                    }
                    Color.clear.frame(height: 1).id("conversation-end")
                }
                .padding()
            }
            .defaultScrollAnchor(.bottom)
            .onChange(of: rows.last?.id) { _, _ in
                if pending != nil { scroll.scrollTo("conversation-end", anchor: .bottom) }
            }
            .onChange(of: pending?.id) { _, _ in
                scroll.scrollTo("conversation-end", anchor: .bottom)
            }
            .refreshable { await refresh(syncDesktop: true) }
            .safeAreaInset(edge: .bottom) {
                VStack(alignment: .leading, spacing: 8) {
                    PhoneVoiceInput(title: "Dictate reply", text: $draft, onStart: speaker.stop,
                                    onSend: { Task { await send() } }, capture: voice)
                        .disabled(pending != nil || !loaded)
                    if !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        Button("Send reply", systemImage: "arrow.up.circle") { Task { await send() } }
                            .disabled(voice.isListening || pending != nil || !loaded)
                    }
                }
                .padding(.horizontal)
                .padding(.vertical, 10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(.regularMaterial)
            }
        }
        .navigationTitle(title)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button("Refresh conversation", systemImage: "arrow.clockwise") {
                    Task { await refresh(syncDesktop: true) }
                }
                .disabled(loading || submitting)
            }
        }
        .task {
            SiriConversation.remember(session, on: desktop)
            await refresh()
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(8)) }
                catch { return }
                if pending == nil { await refresh() }
            }
        }
        .task(id: pending?.id) {
            guard let id = pending?.id else { return }
            for _ in 0..<60 {
                guard !Task.isCancelled && pending?.id == id else { return }
                if !submitting { await refresh() }
                do { try await Task.sleep(for: .seconds(3)) }
                catch { return }
            }
            if pending?.id == id { status = "Still waiting for a reply. Pull down to check again." }
        }
        .onDisappear { speaker.stop() }
    }

    private func messageRow(_ message: Message) -> some View {
        let isUser = message.role == "user"
        return VStack(alignment: .leading, spacing: 6) {
            Text(isUser ? "You" : message.role == "assistant" ? "Assistant" : message.role)
                .font(.caption.weight(.semibold))
                .foregroundStyle(.secondary)
            Text(message.markdown_text).textSelection(.enabled)
            if !isUser && message.role == "assistant" {
                Button("Listen / Stop", systemImage: "speaker.wave.2") {
                    do { try speaker.toggle(message.markdown_text) }
                    catch { status = error.localizedDescription }
                }
                .font(.footnote)
                .disabled(voice.isListening)
            }
        }
        .padding(12)
        .background(isUser ? Color.accentColor.opacity(0.1) : Color(uiColor: .secondarySystemBackground),
                    in: RoundedRectangle(cornerRadius: 14))
        .frame(maxWidth: .infinity, alignment: isUser ? .trailing : .leading)
    }

    private func sentMessageSequence(_ turn: Pending) -> Int? {
        let words = turn.text.split(whereSeparator: \.isWhitespace)
        return rows.first {
            $0.seq > turn.after && $0.role == "user"
            && $0.markdown_text.split(whereSeparator: \.isWhitespace) == words
        }?.seq
    }

    @MainActor private func send() async {
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard pending == nil, !text.isEmpty else { return }
        let turn = Pending(id: UUID().uuidString, text: text, after: rows.last?.seq ?? 0)
        pending = turn
        submitting = true
        draft = ""
        status = "Sending…"
        focusedStatus = true
        defer { submitting = false }
        do {
            if let messageID = rows.last(where: { $0.role == "assistant" })?.id ?? replyTo?.id {
                _ = try await PhoneAPI.request(desktop.appendingPathComponent("api/wrist"),
                    body: ["session_id": session, "message_id": messageID, "text": text, "request_id": turn.id])
            } else if let provider, let thread {
                _ = try await PhoneAPI.request(desktop.appendingPathComponent("api/desktop/turn"),
                    body: ["provider": provider, "thread": thread, "prompt": text, "request_id": turn.id], timeout: 330)
            } else {
                throw WalkError(message: "This conversation is still loading.")
            }
            status = "Message accepted. Waiting for a reply…"
        } catch {
            pending = nil
            draft = text
            status = error.localizedDescription + " Refresh before retrying."
        }
    }

    @MainActor private func refresh(older: Bool = false, syncDesktop: Bool = false) async {
        guard !loading, !older || more else { return }
        loading = true
        defer { loading = false }
        do {
            if syncDesktop, pending == nil, let provider, let thread {
                _ = try await PhoneAPI.request(desktop.appendingPathComponent("api/desktop/\(provider)/\(thread)"), timeout: 60)
            }
            var url = desktop.appendingPathComponent("api/mobile/history").appendingPathComponent(session)
            if older, let first = rows.first {
                url = url.appending(queryItems: [.init(name: "before_seq", value: String(first.seq))])
            }
            let page = try JSONDecoder().decode(History.self, from: await PhoneAPI.request(url))
            let incoming = Set(page.messages.map(\.id))
            rows = (rows.filter { !incoming.contains($0.id) } + page.messages).sorted { $0.seq < $1.seq }
            if older || !loaded { more = page.messages.count == 40 }
            loaded = true
            if let turn = pending, !submitting {
                if page.failed_request_id == turn.id {
                    pending = nil
                    draft = turn.text
                    status = "The assistant couldn’t complete this turn. Check the conversation before retrying."
                } else if let sent = sentMessageSequence(turn),
                          rows.contains(where: { $0.role == "assistant" && $0.seq > sent }) {
                    pending = nil
                    status = ""
                } else if page.execution_state == "waiting_for_approval" {
                    status = "Waiting for approval on the desktop."
                } else if page.execution_state == "running" {
                    status = "The assistant is working…"
                }
            }
        } catch {
            if !Task.isCancelled { status = error.localizedDescription + " Pull down to reconnect." }
        }
    }
}
