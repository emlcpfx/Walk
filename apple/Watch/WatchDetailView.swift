import SwiftUI
import WatchKit

struct Detail: View {
    let answer: Answer
    let queue: WatchReplyQueue
    @State private var fullAnswer: String?
    @State private var draft = ""
    @State private var lastDraftForRequest = ""
    @State private var status = ""
    @State private var acceptedBanner = ""
    @State private var failureBanner = ""
    @State private var sending = false
    @State private var requestID = UUID().uuidString
    @State private var showingTranscript = false
    @State private var dictation = LiveWatchDictation()
    @State private var typing = false
    @State private var systemDictation = false
    @Environment(\.scenePhase) private var scenePhase
    private var speaker: AnswerSpeaker { queue.speaker }

    private var activeFailure: String? {
        if !failureBanner.isEmpty { return failureBanner }
        return queue.failedError(in: answer.session)
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 10) {
                Text(answer.title).foregroundStyle(.cyan)

                if dictation.isListening {
                    Label(dictation.isRecording ? "Listening…" : "Starting mic…", systemImage: "waveform")
                        .font(.caption.bold())
                        .foregroundStyle(.green)
                } else if sending {
                    HStack(spacing: 6) {
                        ProgressView()
                        Text("Sending reply…").font(.caption.bold())
                    }
                } else if let failure = activeFailure {
                    Label(failure, systemImage: "exclamationmark.triangle.fill")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .accessibilityAddTraits(.updatesFrequently)
                } else if !acceptedBanner.isEmpty || queue.isWaiting(in: answer.session) {
                    Label(queue.isWaiting(in: answer.session) ? "Accepted · Waiting for reply…" : acceptedBanner,
                          systemImage: "checkmark.circle.fill")
                        .font(.caption.bold())
                        .foregroundStyle(.green)
                }

                if dictation.isListening {
                    Button("Stop listening", systemImage: "stop.circle", action: dictation.stop)
                    if dictation.isRecording {
                        Text(dictation.transcript.isEmpty ? "Say a reply, then “send reply”. Or say “next” or “stop”." : dictation.transcript)
                            .font(.caption)
                    }
                } else {
                    if let error = dictation.error {
                        Text(error).font(.caption).foregroundStyle(.orange)
                            .accessibilityAddTraits(.updatesFrequently)
                    }
                    Button("Dictate reply", systemImage: "mic") { startLiveReply(automatic: false) }
                        .disabled(sending)
                    Button("System dictation", action: dictateReply)
                        .font(.caption)
                        .disabled(sending)
                    Button(typing ? "Hide text entry" : "Type or edit reply", systemImage: "keyboard") {
                        typing.toggle()
                    }.font(.caption)
                    if typing {
                        TextField("Reply", text: $draft)
                            .disabled(sending)
                    }
                    if !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        if !typing { Text(draft).font(.caption) }
                        Button(activeFailure != nil ? "Retry send" : "Send reply") { Task { await send() } }
                            .disabled(sending || queue.isWaiting(in: answer.session))
                    }
                }
                if !status.isEmpty { Text(status).font(.caption).foregroundStyle(.secondary) }
                if queue.ready.count > 1 {
                    Text("\(queue.ready.count - 1) more in Queue").font(.caption).foregroundStyle(.secondary)
                }
                if queue.ready.first?.id == answer.id {
                    Button("Next in Queue") { queue.advance(after: answer) }.font(.caption)
                }
                if let error = speaker.error {
                    Text(error).font(.caption).foregroundStyle(.orange)
                        .accessibilityAddTraits(.updatesFrequently)
                }
                if speaker.isPreparing {
                    ProgressView("Preparing Kokoro audio…").font(.caption)
                } else if speaker.selectedID == answer.id && !speaker.activeRoute.isEmpty && (speaker.isPlaying || speaker.isPaused) {
                    Text("Output: \(speaker.activeRoute)")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
                HStack {
                    Button(speaker.buttonTitle(for: answer.id), systemImage: speaker.buttonIcon(for: answer.id)) {
                        speaker.toggle(answer.id)
                    }
                    .disabled(dictation.isListening)
                    Button("Replay", systemImage: "arrow.counterclockwise") {
                        speaker.replay(answer.id)
                    }
                    .labelStyle(.iconOnly)
                    .disabled(dictation.isListening)
                }
                Button(showingTranscript ? "Hide transcript" : "Read transcript", systemImage: "text.alignleft") {
                    showingTranscript.toggle()
                }.font(.caption)
                if showingTranscript {
                    Text(fullAnswer ?? answer.body).frame(maxWidth: .infinity, alignment: .leading)
                }
            }.padding(.horizontal, 6)
        }
        .onAppear {
            if draft.isEmpty, let savedDraft = queue.savedDraft(in: answer.session) {
                draft = savedDraft
                lastDraftForRequest = savedDraft
            }
        }
        .onDisappear {
            dictation.interrupt()
            queue.setEditing(false)
        }
        .onChange(of: draft) { _, newValue in
            let trimmed = newValue.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty && trimmed != lastDraftForRequest {
                requestID = UUID().uuidString
                lastDraftForRequest = trimmed
            }
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .background { dictation.interrupt() }
        }
        .onChange(of: dictation.isListening) { _, listening in
            if !listening && !dictation.transcript.isEmpty { draft = dictation.transcript }
        }
        .onChange(of: dictation.isListening || typing || systemDictation || !draft.isEmpty) { _, active in
            queue.setEditing(active)
        }
        .onChange(of: speaker.finishedSequence) { _, _ in
            guard speaker.lastFinishedID == answer.id else { return }
            Task { @MainActor in
                do { try await Task.sleep(for: .milliseconds(250)) }
                catch { return }
                guard scenePhase != .background,
                      queue.path.last?.id == answer.id,
                      !sending, !typing, !systemDictation, !dictation.isListening,
                      draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                      !queue.isWaiting(in: answer.session) else { return }
                WKInterfaceDevice.current().play(.start)
                startLiveReply(automatic: true)
            }
        }
        .task(id: answer.id) { queue.playOpenedAnswer(answer) }
        .task(id: answer.id) {
            fullAnswer = nil
            do {
                var offset = 0
                var full = ""
                repeat {
                    let data = try await Link.shared.request([
                        "action": "read", "id": answer.id, "session": answer.session, "offset": String(offset)
                    ])
                    let page = try JSONDecoder().decode(Page.self, from: data)
                    guard page.next == 0 || page.next > offset else {
                        throw WalkError(message: "Invalid page position.")
                    }
                    full += page.body
                    offset = page.next
                } while offset > 0 && !Task.isCancelled
                guard !Task.isCancelled else { return }
                fullAnswer = full
            } catch { status = "Preview only. " + error.localizedDescription }
        }
    }

    @MainActor private func startLiveReply(automatic: Bool = false) {
        speaker.pause()
        status = ""
        failureBanner = ""
        acceptedBanner = ""
        dictation.start(automatic: automatic, onCommand: handle)
    }

    @MainActor private func dictateReply() {
        guard let controller = WKApplication.shared().visibleInterfaceController else {
            status = "Dictation is unavailable. Try again."
            return
        }
        speaker.pause()
        systemDictation = true
        controller.presentTextInputController(withSuggestions: nil, allowedInputMode: .plain) { results in
            systemDictation = false
            guard let text = results?.first as? String else { return }
            acceptDictation(text)
        }
    }

    @MainActor private func acceptDictation(_ text: String) {
        let transcript = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !transcript.isEmpty else { return }
        if let command = WatchVoiceCommand(transcript: transcript) {
            handle(command)
            return
        }
        if ReplyCommand.strip(from: transcript) != nil {
            status = "Dictate a message before saying “send reply”."
            return
        }
        draft = transcript
    }

    @MainActor private func handle(_ command: WatchVoiceCommand) {
        switch command {
        case .send(let message):
            draft = message
            if queue.isWaiting(in: answer.session) {
                status = "Your previous reply is still being processed. This draft is saved here."
                return
            }
            Task { await send() }
        case .next:
            draft = ""
            typing = false
            failureBanner = ""
            acceptedBanner = ""
            queue.clearDraft(in: answer.session)
            queue.advance(after: answer)
            queue.setEditing(false)
            status = queue.ready.isEmpty ? "No more replies in Queue." : ""
        case .stop:
            queue.pausePlayback()
            status = "Playback paused."
        default:
            break
        }
    }

    @MainActor func send() async {
        let trimmed = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !sending, !queue.isWaiting(in: answer.session), !trimmed.isEmpty else { return }
        if trimmed != lastDraftForRequest {
            requestID = UUID().uuidString
            lastDraftForRequest = trimmed
        }
        sending = true
        failureBanner = ""
        acceptedBanner = ""
        status = ""
        let currentRequestID = requestID
        let pending = WatchReplyUpdate(requestID: currentRequestID, sessionID: answer.session, desktop: queue.desktop)
        queue.setSending(true)
        do {
            _ = try await Link.shared.request([
                "action": "reply", "message_id": answer.id, "session_id": answer.session,
                "text": trimmed, "request_id": currentRequestID, "watch_delivery": "1",
                "desktop": queue.desktop
            ])
            acceptedBanner = "Reply accepted"
            sending = false
            draft = ""
            lastDraftForRequest = ""
            typing = false
            requestID = UUID().uuidString
            queue.setEditing(false)
            queue.setSending(false)
            queue.accepted(pending, draft: trimmed, after: answer)
        } catch {
            sending = false
            queue.setSending(false)
            let message = error.localizedDescription
            failureBanner = message
            WKInterfaceDevice.current().play(.failure)
            let preDispatchRejection = [
                "open in the Codex desktop app", "busy", "Wait for", "Invalid", "changed", "Select a provider"
            ].contains(where: { message.localizedCaseInsensitiveContains($0) })
            if preDispatchRejection {
                requestID = UUID().uuidString
            }
        }
    }
}
