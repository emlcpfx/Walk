import SwiftUI
import UIKit

struct RecentWalkConversation: View {
    @State private var answer: Answer?
    @State private var session: String?
    @State private var message = ""
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Group {
                if let session {
                    ConversationHistory(session: session, replyTo: answer, title: answer?.title ?? "Conversation", autoplayOnOpen: true)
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
        let failed_error: String?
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
    var autoplayOnOpen = false
    private let desktop = PhoneAPI.base
    @State private var draft = ""
    @State private var retryRequestID = UUID().uuidString
    @State private var lastDraftForRequest = ""
    @State private var rows: [Message] = []
    @State private var seenAssistantIDs: Set<String> = []
    @State private var queuedAutoplay: [Message] = []
    @State private var isVisible = false
    @State private var executionState: String?
    @State private var pending: Pending?
    @State private var submitting = false
    @State private var loading = false
    @State private var loaded = false
    @State private var more = false
    @State private var status = ""
    @State private var isBlocked = false
    private var speaker = AnswerSpeaker.shared
    @State private var voice = PhoneVoiceCapture()
    @Environment(\.scenePhase) private var scenePhase
    @AppStorage("pocketWalkMode") private var pocketWalkMode = false
    @AppStorage("walkPlaybackMode") private var playbackMode = "full"
    private var canRunVoiceLoop: Bool { scenePhase == .active || pocketWalkMode }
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
                    Color.clear.frame(height: 1).id("conversation-end")
                }
                .padding()
            }
            .defaultScrollAnchor(.bottom)
            .onChange(of: rows.last?.id) { _, _ in
                scroll.scrollTo("conversation-end", anchor: .bottom)
            }
            .onChange(of: pending?.id) { _, _ in
                scroll.scrollTo("conversation-end", anchor: .bottom)
            }
            .refreshable { await refresh(syncDesktop: true) }
            .safeAreaInset(edge: .bottom) {
                VStack(alignment: .leading, spacing: 8) {
                    stateBanner
                    PhoneVoiceInput(title: "Dictate reply", text: $draft, onStart: { speaker.pause(deactivateSession: false) },
                                    onSend: { Task { await send() } }, onCommand: handleVoiceCommand, capture: voice)
                        .disabled(pending != nil || !loaded)
                    if !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        Button(isBlocked ? "Retry reply" : "Send reply", systemImage: "arrow.up.circle") {
                            Task { await send() }
                        }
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
        .onChange(of: draft) { _, newValue in
            let trimmed = newValue.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty && trimmed != lastDraftForRequest {
                retryRequestID = UUID().uuidString
                lastDraftForRequest = trimmed
            }
        }
        .task(id: canRunVoiceLoop) {
            guard canRunVoiceLoop else { return }
            SiriConversation.remember(session, on: desktop)
            await refresh(syncDesktop: !loaded && provider != nil && thread != nil)
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(4)) }
                catch { return }
                if pending == nil {
                    await refresh(syncDesktop: provider != nil && thread != nil)
                }
            }
        }
        .task(id: pending?.id) {
            guard let id = pending?.id else { return }
            for _ in 0..<80 {
                guard !Task.isCancelled && pending?.id == id else { return }
                if !submitting { await refresh() }
                do { try await Task.sleep(for: .milliseconds(1200)) }
                catch { return }
            }
            if pending?.id == id {
                status = "Still waiting for the assistant. Walk will keep checking automatically."
            }
        }
        .onAppear {
            isVisible = true
            if !loaded, let current = speaker.selectedID, current != replyTo?.id {
                speaker.stop()
            }
            speaker.onRemoteToggleMic = {
                if voice.isListening {
                    voice.stop()
                } else {
                    speaker.pause(deactivateSession: false)
                    Task {
                        await voice.start(
                            updating: $draft,
                            automatic: false,
                            onSend: { Task { await send() } },
                            onCommand: handleVoiceCommand
                        )
                    }
                }
            }
            speaker.onRemoteNext = { handleVoiceCommand(.next) }
        }
        .onDisappear {
            isVisible = false
            voice.stop()
            speaker.stop()
            speaker.onRemoteToggleMic = nil
            speaker.onRemoteNext = nil
            UIApplication.shared.isIdleTimerDisabled = false
        }
        .onChange(of: voice.isListening) { _, listening in
            if !listening { playNextQueuedIfIdle() }
        }
        .onChange(of: speaker.isPlaying || speaker.isPreparing || voice.isListening || pending != nil || submitting) { _, busy in
            UIApplication.shared.isIdleTimerDisabled = isVisible && busy && !pocketWalkMode
        }
        .onChange(of: executionState) { oldValue, newValue in
            if newValue == "waiting_for_approval" && oldValue != newValue {
                WalkEarcon.shared.play(.attention)
            }
        }
        .onChange(of: speaker.isPlaying) { _, playing in
            guard playing, isVisible, canRunVoiceLoop,
                  !voice.isListening, pending == nil, !submitting,
                  draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  let activeID = speaker.selectedID,
                  let activeMsg = rows.first(where: { $0.id == activeID }) else { return }
            Task { @MainActor in
                await voice.start(
                    updating: $draft,
                    automatic: true,
                    playingText: activeMsg.markdown_text,
                    onBargeIn: { speaker.pause(deactivateSession: false) },
                    onBargeInFalseAlarm: { Task { await speaker.resumeAsync() } },
                    onSend: { Task { await send() } },
                    onCommand: handleVoiceCommand
                )
            }
        }
        .onChange(of: speaker.finishedSequence) { _, _ in
            guard isVisible, canRunVoiceLoop, !WatchPresence.shared.isActiveOnWrist,
                  let finishedID = speaker.lastFinishedID,
                  rows.contains(where: { $0.id == finishedID }) else { return }
            if voice.isListening {
                voice.playbackFinished(updating: $draft)
                WalkEarcon.shared.play(.micReady)
                return
            }
            Task { @MainActor in
                do { try await Task.sleep(for: .milliseconds(150)) }
                catch { return }
                guard isVisible, canRunVoiceLoop, !WatchPresence.shared.isActiveOnWrist,
                      !speaker.isPlaying, !speaker.isPreparing,
                      !voice.isListening, pending == nil, !submitting,
                      draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
                await voice.start(
                    updating: $draft,
                    automatic: true,
                    onSend: { Task { await send() } },
                    onCommand: handleVoiceCommand
                )
            }
        }
    }

    @ViewBuilder
    private var stateBanner: some View {
        if speaker.isPlaying && voice.isListening,
           let activeID = speaker.selectedID,
           let activeMsg = rows.first(where: { $0.id == activeID }) {
            HStack(spacing: 8) {
                Image(systemName: "waveform")
                    .foregroundStyle(.green)
                Text("Playing · Speak to cut in, or say “stop”")
                    .font(.footnote.weight(.semibold))
                Spacer()
                Button(speaker.buttonTitle(for: activeID), systemImage: speaker.buttonIcon(for: activeID)) {
                    voice.stop()
                    speaker.toggle(activeID, text: activeMsg.markdown_text, desktop: desktop)
                }
                .labelStyle(.iconOnly)
            }
        } else if voice.isListening {
            Label(voice.isRecording ? "Listening — say “send reply” or “stop”" : "Starting microphone…",
                  systemImage: "waveform")
                .font(.footnote.weight(.semibold))
                .foregroundStyle(.green)
        } else if submitting {
            HStack(spacing: 6) {
                ProgressView().controlSize(.small)
                Text("Sending reply…").font(.footnote.weight(.semibold))
            }
        } else if status == "Paused." && pending == nil {
            Label("Paused", systemImage: "pause.circle")
                .font(.footnote)
                .foregroundStyle(.secondary)
        } else if isBlocked || !status.isEmpty && pending == nil {
            Label(status, systemImage: "exclamationmark.triangle.fill")
                .font(.footnote)
                .foregroundStyle(.orange)
                .accessibilityFocused($focusedStatus)
        } else if executionState == "waiting_for_approval" {
            Label("Blocked — waiting for approval on your Mac.", systemImage: "lock.fill")
                .font(.footnote.weight(.semibold))
                .foregroundStyle(.orange)
        } else if pending != nil || executionState == "running" {
            HStack(spacing: 6) {
                ProgressView().controlSize(.small)
                Text(status.isEmpty ? "Waiting for reply…" : status)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .accessibilityFocused($focusedStatus)
            }
        } else if speaker.isPreparing {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("Preparing Kokoro audio…").font(.footnote)
                Spacer()
                Button("Cancel") { speaker.stop() }.font(.footnote)
            }
        } else if speaker.isPlaying || speaker.isPaused,
                  let activeID = speaker.selectedID,
                  let activeMsg = rows.first(where: { $0.id == activeID }) {
            HStack(spacing: 8) {
                Image(systemName: speaker.isPlaying ? "waveform" : "pause.circle")
                    .foregroundStyle(Color.accentColor)
                Text(speaker.isPlaying ? "Playing Kokoro reply" : "Kokoro reply paused")
                    .font(.footnote.weight(.medium))
                Spacer()
                Button("-10s", systemImage: "gobackward.10") {
                    speaker.skipBackward(10)
                }
                .labelStyle(.iconOnly)
                Button(speaker.rateLabel) {
                    speaker.cycleRate()
                }
                .font(.caption.monospacedDigit())
                .buttonStyle(.bordered)
                Button(speaker.buttonTitle(for: activeID), systemImage: speaker.buttonIcon(for: activeID)) {
                    speaker.toggle(activeID, text: activeMsg.markdown_text, desktop: desktop, title: title)
                }
                .labelStyle(.iconOnly)
                Button("Replay", systemImage: "arrow.counterclockwise") {
                    speaker.replay(activeID, text: activeMsg.markdown_text, desktop: desktop, title: title)
                }
                .labelStyle(.iconOnly)
            }
        } else if let error = speaker.error {
            Label(error, systemImage: "speaker.slash")
                .font(.footnote)
                .foregroundStyle(.orange)
        }
    }

    private func messageRow(_ message: Message) -> some View {
        let isUser = message.role == "user"
        return VStack(alignment: .leading, spacing: 6) {
            Text(isUser ? "You" : message.role == "assistant" ? "Assistant" : message.role)
                .font(.caption.weight(.semibold))
                .foregroundStyle(.secondary)
            Text(message.markdown_text).textSelection(.enabled)
            if !isUser && message.role == "assistant" {
                HStack(spacing: 14) {
                    Button(speaker.buttonTitle(for: message.id), systemImage: speaker.buttonIcon(for: message.id)) {
                        speaker.toggle(message.id, text: message.markdown_text, desktop: desktop)
                    }
                    .font(.footnote)
                    .disabled(voice.isListening || !loaded)
                    Button("Replay", systemImage: "arrow.counterclockwise") {
                        speaker.replay(message.id, text: message.markdown_text, desktop: desktop)
                    }
                    .font(.footnote)
                    .disabled(voice.isListening || !loaded)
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
        if text != lastDraftForRequest {
            retryRequestID = UUID().uuidString
            lastDraftForRequest = text
        }
        let turn = Pending(id: retryRequestID, text: text, after: rows.last?.seq ?? 0)
        pending = turn
        submitting = true
        isBlocked = false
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
            lastDraftForRequest = ""
            retryRequestID = UUID().uuidString
            status = "Waiting for reply…"
        } catch {
            pending = nil
            draft = text
            isBlocked = true
            let message = error.localizedDescription
            status = message
            let preDispatchRejection = [
                "open in the Codex desktop app", "busy", "Wait for", "Invalid", "changed", "Select a provider"
            ].contains(where: { message.localizedCaseInsensitiveContains($0) })
            if preDispatchRejection {
                retryRequestID = UUID().uuidString
            }
        }
    }

    @MainActor private func refresh(older: Bool = false, syncDesktop: Bool = false) async {
        guard !loading, !older || more else { return }
        loading = true
        defer { loading = false }
        do {
            if syncDesktop, pending == nil, let provider, let thread {
                _ = try? await PhoneAPI.request(desktop.appendingPathComponent("api/desktop/\(provider)/\(thread)"), timeout: 30)
            }
            var url = desktop.appendingPathComponent("api/mobile/history").appendingPathComponent(session)
            if older, let first = rows.first {
                url = url.appending(queryItems: [.init(name: "before_seq", value: String(first.seq))])
            }
            let page = try JSONDecoder().decode(History.self, from: await PhoneAPI.request(url))
            let wasLoaded = loaded
            let incoming = Set(page.messages.map(\.id))
            rows = (rows.filter { !incoming.contains($0.id) } + page.messages).sorted { $0.seq < $1.seq }
            executionState = page.execution_state
            if older || !loaded { more = page.messages.count == 40 }
            loaded = true

            if let turn = pending, !submitting {
                if page.failed_request_id == turn.id {
                    pending = nil
                    draft = turn.text
                    isBlocked = true
                    status = page.failed_error ?? "The assistant couldn’t complete this turn."
                } else if let sent = sentMessageSequence(turn),
                          rows.contains(where: { $0.role == "assistant" && $0.seq > sent }) {
                    pending = nil
                    isBlocked = false
                    status = ""
                } else if page.execution_state == "waiting_for_approval" {
                    status = "Waiting for approval on the desktop."
                } else if page.execution_state == "running" {
                    status = "The assistant is working…"
                }
            }

            let assistantMessages = rows.filter { $0.role == "assistant" }
            if !wasLoaded {
                seenAssistantIDs = Set(assistantMessages.map(\.id))
                if autoplayOnOpen && !WatchPresence.shared.isActiveOnWrist && !voice.isListening {
                    let target = replyTo.flatMap { r in assistantMessages.first(where: { $0.id == r.id }) }
                        ?? assistantMessages.last
                    if let target {
                        speaker.play(target.id, text: target.markdown_text, desktop: desktop, automatic: true)
                    }
                }
            } else if !older {
                let newAssistant = assistantMessages.filter { !seenAssistantIDs.contains($0.id) }
                seenAssistantIDs.formUnion(assistantMessages.map(\.id))
                if !newAssistant.isEmpty && isVisible && canRunVoiceLoop && !WatchPresence.shared.isActiveOnWrist {
                    for msg in newAssistant where !queuedAutoplay.contains(where: { $0.id == msg.id }) {
                        queuedAutoplay.append(msg)
                    }
                    playNextQueuedIfIdle()
                }
            } else {
                seenAssistantIDs.formUnion(assistantMessages.map(\.id))
            }
        } catch {
            if !Task.isCancelled {
                isBlocked = true
                status = error.localizedDescription
            }
        }
    }

    private func playNextQueuedIfIdle() {
        guard isVisible, canRunVoiceLoop, !WatchPresence.shared.isActiveOnWrist,
              !speaker.isPreparing, !speaker.isPlaying, !voice.isListening, pending == nil,
              !queuedAutoplay.isEmpty else { return }
        let next = queuedAutoplay.removeFirst()
        speaker.play(next.id, text: next.markdown_text, desktop: desktop, automatic: true, title: title)
    }

    @MainActor private func handleVoiceCommand(_ command: WatchVoiceCommand) {
        let activeMsg = speaker.selectedID.flatMap { id in rows.first(where: { $0.id == id }) }
            ?? rows.last(where: { $0.role == "assistant" })
        switch command {
        case .send(let message):
            draft = message
            Task { await send() }
        case .next:
            draft = ""
            if let next = queuedAutoplay.first {
                queuedAutoplay.removeFirst()
                speaker.play(next.id, text: next.markdown_text, desktop: desktop, automatic: true, title: title)
            } else {
                status = "No more queued replies in this conversation."
            }
        case .stop:
            voice.stop()
            speaker.pause()
            draft = ""
            isBlocked = false
            status = "Paused."
        case .resume:
            draft = ""
            status = ""
            Task { await speaker.resumeAsync() }
        case .repeatBack:
            draft = ""
            speaker.skipBackward(10)
        case .faster:
            draft = ""
            speaker.adjustRate(by: 0.25)
            status = "Speed \(speaker.rateLabel)"
        case .slower:
            draft = ""
            speaker.adjustRate(by: -0.25)
            status = "Speed \(speaker.rateLabel)"
        case .readCode:
            draft = ""
            if let msg = activeMsg {
                speaker.play(msg.id, text: msg.markdown_text, desktop: desktop, automatic: false, title: title, modeOverride: "full", readCode: true)
            }
        case .fullAnswer:
            draft = ""
            playbackMode = "full"
            if let msg = activeMsg {
                speaker.play(msg.id, text: msg.markdown_text, desktop: desktop, automatic: false, title: title, modeOverride: "full")
            }
        case .briefAnswer:
            draft = ""
            playbackMode = "brief"
            if let msg = activeMsg {
                speaker.play(msg.id, text: msg.markdown_text, desktop: desktop, automatic: false, title: title, modeOverride: "brief")
            }
        case .clearDraft:
            draft = ""
            status = "Cleared."
        case .abort:
            draft = ""
            Task {
                try? await PhoneAPI.interruptSession(session, on: desktop)
                status = "Interrupt sent."
            }
        }
    }
}
