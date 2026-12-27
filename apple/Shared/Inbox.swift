import SwiftUI
import WatchConnectivity
import AVFoundation
#if os(iOS)
import MediaPlayer
import UIKit
#else
import WatchKit
#endif

struct Answer: Codable, Hashable, Identifiable {
    let id, session, body, title, date: String
    var project: String? = nil
    var provider: String? = nil
    var listenedAt: Double? = nil
}
struct Page: Decodable { let body: String; let next: Int }
struct WatchSpeechChunk: Codable { let bytes: Data?; let next: Int }
struct WatchReplyUpdate: Codable {
    let requestID: String
    let sessionID: String
    let desktop: String
    var answer: Answer? = nil
    var failed = false
    var error: String? = nil
}
struct WatchInboxSnapshot: Codable { let desktop: String; let answers: [Answer] }
struct WalkError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

#if os(iOS)
@MainActor @Observable final class WatchPresence {
    static let shared = WatchPresence()
    private var activeUntil: ContinuousClock.Instant?
    var onWristBecameActive: (() -> Void)?

    var isActiveOnWrist: Bool {
        guard UIApplication.shared.applicationState != .active else { return false }
        return activeUntil.map { ContinuousClock.now < $0 } ?? false
    }

    func noteActivity(active: Bool = true) {
        if active {
            activeUntil = ContinuousClock.now + .seconds(5)
            onWristBecameActive?()
        } else {
            activeUntil = nil
        }
    }
}
#endif

final class Link: NSObject, WCSessionDelegate {
    static let shared = Link()
    private override init() {
        super.init()
        if WCSession.isSupported() {
            WCSession.default.delegate = self
            WCSession.default.activate()
        }
    }
    func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) {}
    #if os(iOS)
    func sessionDidBecomeInactive(_ session: WCSession) {}
    func sessionDidDeactivate(_ session: WCSession) { session.activate() }
    func session(_ session: WCSession, didReceiveMessageData messageData: Data,
                 replyHandler: @escaping (Data) -> Void) {
        Task {
            await MainActor.run { WatchPresence.shared.noteActivity(active: true) }
            let update = await PhoneDictation.shared.handle(messageData)
            replyHandler((try? JSONEncoder().encode(update)) ?? Data())
        }
    }
    func session(_ session: WCSession, didReceiveMessage message: [String: Any],
                 replyHandler: @escaping ([String: Any]) -> Void) {
        guard let packet = message as? [String:String] else {
            replyHandler(["error":"Invalid request"]); return
        }
        let action = packet["action"]
        if action == "watchDiagnostic" {
            let detail = String((packet["detail"] ?? "").prefix(240))
            UserDefaults.standard.set(detail, forKey: "lastWatchSpeechDiagnostic")
            replyHandler(["data": Data("{}".utf8)])
            return
        }
        if action == "watchPresence" {
            let active = packet["active"] != "0"
            Task { @MainActor in WatchPresence.shared.noteActivity(active: active) }
            replyHandler(["data": Data("{}".utf8)])
            return
        }
        if action == "watchInbox" || action == "watchReplyStatus" || action == "speech"
            || (action == "reply" && packet["watch_delivery"] == "1") {
            Task { @MainActor in WatchPresence.shared.noteActivity(active: true) }
        }
        Task {
            do {
                let data = try await request(packet)
                replyHandler(["data": data])
            } catch {
                let nsError = error as NSError
                UserDefaults.standard.set(
                    "iOS \(action ?? "?"): \(nsError.domain) \(nsError.code) \(error.localizedDescription)",
                    forKey: "lastWatchSpeechDiagnostic"
                )
                replyHandler(["error":error.localizedDescription])
            }
        }
    }
    #endif

    #if os(watchOS)
    func session(_ session: WCSession, didReceiveUserInfo userInfo: [String: Any]) {
        handleIncomingPush(userInfo)
    }

    func session(_ session: WCSession, didReceiveMessage message: [String: Any]) {
        handleIncomingPush(message)
    }

    func session(_ session: WCSession, didReceiveMessage message: [String: Any],
                 replyHandler: @escaping ([String: Any]) -> Void) {
        handleIncomingPush(message)
        replyHandler(["ok": true])
    }

    private func handleIncomingPush(_ payload: [String: Any]) {
        if let data = payload["walkReply"] as? Data,
           let update = try? JSONDecoder().decode(WatchReplyUpdate.self, from: data) {
            Task { @MainActor in await WatchReplyQueue.shared.receive(update) }
        } else if let data = payload["walkInbox"] as? Data,
                  let snapshot = try? JSONDecoder().decode(WatchInboxSnapshot.self, from: data) {
            Task { @MainActor in await WatchReplyQueue.shared.receiveInbox(snapshot) }
        }
    }

    func reportPresence(active: Bool) {
        guard WCSession.default.activationState == .activated, WCSession.default.isReachable else { return }
        WCSession.default.sendMessage(["action": "watchPresence", "active": active ? "1" : "0"],
                                      replyHandler: nil, errorHandler: nil)
    }

    func reportDiagnostic(_ detail: String) {
        guard WCSession.default.activationState == .activated, WCSession.default.isReachable else { return }
        WCSession.default.sendMessage(["action": "watchDiagnostic", "detail": String(detail.prefix(240))],
                                      replyHandler: nil, errorHandler: nil)
    }

    func dictation(_ packet: DictationPacket) async throws -> DictationUpdate {
        guard WCSession.default.activationState == .activated, WCSession.default.isReachable else {
            throw WalkError(message: "Open Walk on the paired iPhone and try dictating again.")
        }
        let data = try JSONEncoder().encode(packet)
        let reply: Data = try await withCheckedThrowingContinuation { continuation in
            WCSession.default.sendMessageData(data, replyHandler: { continuation.resume(returning: $0) },
                                              errorHandler: { continuation.resume(throwing: $0) })
        }
        return try JSONDecoder().decode(DictationUpdate.self, from: reply)
    }
    #endif

    func request(_ packet: [String:String]) async throws -> Data {
        #if os(watchOS)
        guard WCSession.default.activationState == .activated, WCSession.default.isReachable else {
            throw WalkError(message:"Open Walk on the paired iPhone, then refresh.")
        }
        return try await withCheckedThrowingContinuation { continuation in
            WCSession.default.sendMessage(packet, replyHandler: { response in
                if let data = response["data"] as? Data { continuation.resume(returning:data) }
                else { continuation.resume(throwing:WalkError(message: response["error"] as? String ?? "iPhone unavailable")) }
            }, errorHandler: { continuation.resume(throwing:$0) })
        }
        #else
        return try await PhoneAPI.send(packet)
        #endif
    }
}

#if os(iOS)
struct Inbox: View {
    var isCoveredBySheet = false
    private static let hiddenKey = "walkHiddenInboxAnswerIDs"
    @State private var answers: [Answer] = []
    @State private var hiddenAnswerIDs: Set<String> = Set(
        UserDefaults.standard.stringArray(forKey: hiddenKey) ?? []
    )
    @State private var seenIDs: Set<String> = []
    @State private var hasLoadedOnce = false
    @State private var isVisible = false
    @State private var status = ""
    @State private var loading = false
    @State private var autoplayQueue: [Answer] = []
    @State private var currentCard: Answer?
    @State private var quickDraft = ""
    @State private var quickSending = false
    @State private var quickStatus = ""
    @State private var quickRequestID = UUID().uuidString
    @State private var voice = PhoneVoiceCapture()
    private var speaker = AnswerSpeaker.shared
    @Environment(\.scenePhase) private var scenePhase
    @AppStorage("pocketWalkMode") private var pocketWalkMode = true
    @AppStorage("walkPlaybackMode") private var playbackMode = "full"
    @State private var lastAutoplayedSessionID: String?
    private var canRunVoiceLoop: Bool { scenePhase == .active || pocketWalkMode }

    private var visibleConversations: [Answer] {
        var seenSessions = Set<String>()
        var result: [Answer] = []
        for answer in answers {
            guard !seenSessions.contains(answer.session) else { continue }
            seenSessions.insert(answer.session)
            if !hiddenAnswerIDs.contains(answer.id) {
                result.append(answer)
            }
        }
        return result
    }

    var body: some View {
        List {
            Section {
                let active = currentCard ?? answers.first(where: { $0.id == speaker.selectedID }) ?? visibleConversations.first
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Image(systemName: speaker.error != nil ? "exclamationmark.triangle.fill"
                              : (voice.isListening ? "mic.fill"
                              : (quickSending ? "paperplane.fill"
                              : (speaker.isPlaying ? "waveform"
                              : (speaker.isPaused ? "pause.circle" : "dot.radiowaves.left.and.right")))))
                            .foregroundStyle(speaker.error != nil ? .orange
                                             : (voice.isListening ? .green
                                             : (pocketWalkMode ? .green : .secondary)))
                        Text(voice.isListening
                             ? (voice.isRecording ? "Listening — reply + “send reply”, or “next”" : "Starting mic…")
                             : (quickSending ? "Sending reply…"
                             : (speaker.error != nil ? "Audio blocked"
                             : (speaker.isPreparing ? "Preparing Kokoro audio…"
                             : (speaker.isPlaying ? "Playing agent recap"
                             : (speaker.isPaused ? "Paused — say “resume” or tap Play"
                             : (pocketWalkMode ? "Live Feed — waiting for agent recaps" : "Live Feed paused")))))))
                            .font(.footnote.weight(.semibold))
                        Spacer()
                        Toggle("Live", isOn: $pocketWalkMode)
                            .labelsHidden()
                            .tint(.green)
                    }
                    if let active {
                        HStack(spacing: 6) {
                            if let provider = active.provider, !provider.isEmpty {
                                Text(provider.capitalized)
                                    .font(.caption2.weight(.semibold))
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 2)
                                    .background(Color.accentColor.opacity(0.15), in: Capsule())
                            }
                            Text(active.project ?? active.title)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                            if !autoplayQueue.isEmpty {
                                Spacer()
                                Text("+\(autoplayQueue.count) queued")
                                    .font(.caption2.weight(.medium))
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }
                    if !quickDraft.isEmpty {
                        Text(quickDraft).font(.caption)
                    }
                    if let error = speaker.error {
                        Text(error).font(.caption).foregroundStyle(.orange)
                    } else if !quickStatus.isEmpty {
                        Text(quickStatus).font(.caption).foregroundStyle(.secondary)
                    }
                    if let active {
                        HStack(spacing: 12) {
                            Button(voice.isListening ? "Stop mic" : "Reply",
                                   systemImage: voice.isListening ? "stop.circle" : "mic.fill") {
                                currentCard = active
                                if voice.isListening {
                                    voice.stop()
                                } else {
                                    speaker.pause(deactivateSession: false)
                                    quickStatus = ""
                                    Task {
                                        await voice.start(
                                            updating: $quickDraft,
                                            automatic: false,
                                            onSend: { Task { await sendQuickReply(for: active) } },
                                            onCommand: { handleQuickCommand($0, for: active) }
                                        )
                                    }
                                }
                            }
                            .font(.footnote.weight(.medium))
                            .disabled(quickSending)
                            Button(speaker.buttonTitle(for: active.id), systemImage: speaker.buttonIcon(for: active.id)) {
                                voice.stop()
                                toggleAudio(for: active)
                            }
                            .font(.footnote)
                            .disabled(voice.isListening)
                            if speaker.isPlaying || speaker.isPaused {
                                Button("-10s", systemImage: "gobackward.10") {
                                    speaker.skipBackward(10)
                                }
                                .labelStyle(.iconOnly)
                                .font(.footnote)
                                Button(speaker.rateLabel) {
                                    speaker.cycleRate()
                                }
                                .font(.caption.monospacedDigit())
                                .buttonStyle(.bordered)
                            }
                            if !autoplayQueue.isEmpty {
                                Button("Next", systemImage: "forward.fill") {
                                    skipToNextQueued()
                                }
                                .font(.footnote)
                            }
                            Spacer()
                            NavigationLink("Thread", value: active)
                                .font(.footnote)
                        }
                    }
                }
                .padding(.vertical, 4)
            }
            if !status.isEmpty { Text(status).foregroundStyle(.secondary) }
            Section("Recent replies") {
                if visibleConversations.isEmpty && !loading && status.isEmpty {
                    if !answers.isEmpty && !hiddenAnswerIDs.isEmpty {
                        VStack(alignment: .leading, spacing: 6) {
                            Text("All recent replies are hidden.").foregroundStyle(.secondary)
                            Button("Restore hidden") {
                                hiddenAnswerIDs.removeAll()
                                saveHiddenIDs()
                            }
                        }
                    } else {
                        Text("No answers yet. Tap Ask Walk or New Chat to start.")
                    }
                }
                ForEach(visibleConversations) { answer in
                    NavigationLink(value: answer) {
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(spacing: 6) {
                                Text(answer.title).font(.caption).foregroundStyle(.cyan).lineLimit(1)
                                if speaker.selectedID == answer.id && (speaker.isPlaying || speaker.isPreparing) {
                                    Image(systemName: "waveform")
                                        .font(.caption2)
                                        .foregroundStyle(Color.accentColor)
                                }
                            }
                            Text(answer.body).lineLimit(3)
                            Text(String(answer.date.prefix(16))).font(.caption2).foregroundStyle(.secondary)
                        }
                    }
                    .swipeActions(edge: .leading, allowsFullSwipe: true) {
                        let isActive = speaker.selectedID == answer.id && speaker.isPlaying
                        Button {
                            toggleAudio(for: answer)
                        } label: {
                            Label(isActive ? "Pause" : "Listen",
                                  systemImage: isActive ? "pause.fill" : "play.fill")
                        }
                        .tint(.accentColor)
                    }
                    .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                        Button(role: .destructive) {
                            if speaker.selectedID == answer.id { speaker.stop() }
                            hiddenAnswerIDs.insert(answer.id)
                            saveHiddenIDs()
                        } label: {
                            Label("Hide", systemImage: "archivebox")
                        }
                    }
                }
            }
        }
        .refreshable { await refresh() }
        .navigationTitle("Walk")
        .navigationDestination(for: Answer.self) { answer in
            ConversationHistory(session: answer.session, replyTo: answer, title: answer.title,
                                autoplayOnOpen: speaker.selectedID != answer.id)
        }
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                HStack(spacing: 12) {
                    if !hiddenAnswerIDs.isEmpty {
                        Button("Restore hidden", systemImage: "arrow.uturn.backward") {
                            hiddenAnswerIDs.removeAll()
                            saveHiddenIDs()
                        }
                        .labelStyle(.iconOnly)
                    }
                    Button { Task { await refresh() } } label: { Image(systemName: "arrow.clockwise") }
                        .disabled(loading)
                }
            }
        }
        .task(id: canRunVoiceLoop) {
            guard canRunVoiceLoop else { return }
            while !Task.isCancelled {
                await refresh()
                do { try await Task.sleep(for: .seconds(2)) }
                catch { return }
            }
        }
        .onAppear {
            isVisible = true
            speaker.onRemoteNext = { skipToNextQueued() }
            speaker.onRemoteToggleMic = {
                guard let target = currentCard ?? visibleConversations.first else { return }
                currentCard = target
                if voice.isListening {
                    voice.stop()
                } else {
                    speaker.pause(deactivateSession: false)
                    Task {
                        await voice.start(
                            updating: $quickDraft,
                            automatic: false,
                            onSend: { Task { await sendQuickReply(for: target) } },
                            onCommand: { handleQuickCommand($0, for: target) }
                        )
                    }
                }
            }
        }
        .onDisappear {
            isVisible = false
            voice.stop()
            speaker.onRemoteNext = nil
            speaker.onRemoteToggleMic = nil
            UIApplication.shared.isIdleTimerDisabled = false
        }
        .onChange(of: voice.isListening) { _, listening in
            if !listening { advanceInboxQueueIfIdle() }
        }
        .onChange(of: speaker.isPlaying || speaker.isPreparing || voice.isListening || quickSending) { _, busy in
            UIApplication.shared.isIdleTimerDisabled = isVisible && busy && !pocketWalkMode
        }
        .onChange(of: speaker.isPlaying) { _, playing in
            guard playing, isVisible, !isCoveredBySheet, canRunVoiceLoop,
                  !voice.isListening, !quickSending,
                  quickDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  let target = currentCard, speaker.selectedID == target.id else { return }
            Task { @MainActor in
                await voice.start(
                    updating: $quickDraft,
                    automatic: true,
                    playingText: target.body,
                    onBargeIn: { speaker.pause(deactivateSession: false) },
                    onBargeInFalseAlarm: { Task { await speaker.resumeAsync() } },
                    onSend: { Task { await sendQuickReply(for: target) } },
                    onCommand: { handleQuickCommand($0, for: target) }
                )
            }
        }
        .onChange(of: speaker.finishedSequence) { _, _ in
            guard isVisible, !isCoveredBySheet, canRunVoiceLoop,
                  !WatchPresence.shared.isActiveOnWrist,
                  let target = currentCard,
                  speaker.lastFinishedID == target.id else { return }
            if voice.isListening {
                voice.playbackFinished(updating: $quickDraft)
                WalkEarcon.shared.play(.micReady)
                return
            }
            Task { @MainActor in
                do { try await Task.sleep(for: .milliseconds(150)) }
                catch { return }
                guard isVisible, !isCoveredBySheet, canRunVoiceLoop,
                      !WatchPresence.shared.isActiveOnWrist,
                      currentCard?.id == target.id,
                      !speaker.isPlaying, !speaker.isPreparing,
                      !voice.isListening, !quickSending,
                      quickDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
                await voice.start(
                    updating: $quickDraft,
                    automatic: true,
                    onSend: { Task { await sendQuickReply(for: target) } },
                    onCommand: { handleQuickCommand($0, for: target) }
                )
            }
        }
    }

    private func sessionAnnouncement(for answer: Answer) -> String? {
        defer { lastAutoplayedSessionID = answer.session }
        guard let previous = lastAutoplayedSessionID, previous != answer.session else { return nil }
        let providerLabel = (answer.provider ?? "").capitalized
        let projectLabel = answer.project ?? answer.title
        if !providerLabel.isEmpty && !projectLabel.isEmpty {
            return "\(providerLabel) in \(projectLabel)."
        }
        return projectLabel.isEmpty ? nil : "\(projectLabel)."
    }

    private func advanceInboxQueueIfIdle() {
        guard isVisible, !isCoveredBySheet, canRunVoiceLoop,
              !WatchPresence.shared.isActiveOnWrist,
              !speaker.isPreparing, !speaker.isPlaying, !speaker.isPaused,
              !voice.isListening, !quickSending,
              !autoplayQueue.isEmpty else { return }
        let next = autoplayQueue.removeFirst()
        currentCard = next
        quickDraft = ""
        quickStatus = ""
        quickRequestID = UUID().uuidString
        let desktop = PhoneAPI.base
        let header = sessionAnnouncement(for: next)
        Task {
            let fullText = (try? await PhoneAPI.fullAnswerText(next.id, on: desktop)) ?? next.body
            let spoken = header.map { "\($0) \(fullText)" } ?? fullText
            speaker.play(next.id, text: spoken, desktop: desktop, automatic: true, title: next.title, useSegmented: header == nil)
        }
    }

    private func skipToNextQueued() {
        voice.stop()
        speaker.stop()
        quickDraft = ""
        quickStatus = ""
        quickRequestID = UUID().uuidString
        if autoplayQueue.isEmpty {
            currentCard = nil
        } else {
            let next = autoplayQueue.removeFirst()
            currentCard = next
            let desktop = PhoneAPI.base
            let header = sessionAnnouncement(for: next)
            Task {
                let fullText = (try? await PhoneAPI.fullAnswerText(next.id, on: desktop)) ?? next.body
                let spoken = header.map { "\($0) \(fullText)" } ?? fullText
                speaker.play(next.id, text: spoken, desktop: desktop, automatic: true, title: next.title, useSegmented: header == nil)
            }
        }
    }

    private func handleQuickCommand(_ command: WatchVoiceCommand, for answer: Answer) {
        switch command {
        case .send(let message):
            quickDraft = message
            Task { await sendQuickReply(for: answer) }
        case .next:
            skipToNextQueued()
        case .stop:
            voice.stop()
            speaker.pause()
            quickDraft = ""
            quickStatus = "Paused."
        case .resume:
            quickDraft = ""
            quickStatus = ""
            Task { await speaker.resumeAsync() }
        case .repeatBack:
            quickDraft = ""
            speaker.skipBackward(10)
        case .faster:
            quickDraft = ""
            speaker.adjustRate(by: 0.25)
            quickStatus = "Speed \(speaker.rateLabel)"
        case .slower:
            quickDraft = ""
            speaker.adjustRate(by: -0.25)
            quickStatus = "Speed \(speaker.rateLabel)"
        case .readCode:
            quickDraft = ""
            speaker.play(answer.id, text: answer.body, desktop: PhoneAPI.base, automatic: false, title: answer.title, modeOverride: "full", readCode: true)
        case .fullAnswer:
            quickDraft = ""
            playbackMode = "full"
            speaker.play(answer.id, text: answer.body, desktop: PhoneAPI.base, automatic: false, title: answer.title, modeOverride: "full")
        case .briefAnswer:
            quickDraft = ""
            playbackMode = "brief"
            speaker.play(answer.id, text: answer.body, desktop: PhoneAPI.base, automatic: false, title: answer.title, modeOverride: "brief")
        case .clearDraft:
            quickDraft = ""
            quickStatus = "Cleared."
        case .abort:
            quickDraft = ""
            Task {
                try? await PhoneAPI.interruptSession(answer.session, on: PhoneAPI.base)
                quickStatus = "Interrupt sent."
            }
        }
    }

    @MainActor private func sendQuickReply(for answer: Answer) async {
        let text = quickDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !quickSending, !text.isEmpty else { return }
        quickSending = true
        quickStatus = ""
        defer { quickSending = false }
        let desktop = PhoneAPI.base
        do {
            _ = try await PhoneAPI.request(
                desktop.appendingPathComponent("api/wrist"),
                body: ["session_id": answer.session, "message_id": answer.id, "text": text, "request_id": quickRequestID]
            )
            quickDraft = ""
            quickRequestID = UUID().uuidString
            quickStatus = "Sent."
            if !autoplayQueue.isEmpty {
                skipToNextQueued()
            }
        } catch {
            quickStatus = error.localizedDescription
        }
    }

    private func toggleAudio(for answer: Answer) {
        currentCard = answer
        if speaker.selectedID == answer.id && (speaker.isPreparing || speaker.isPlaying || speaker.isPaused) {
            speaker.toggle(answer.id, text: answer.body, desktop: PhoneAPI.base)
            return
        }
        let desktop = PhoneAPI.base
        Task {
            let fullText = (try? await PhoneAPI.fullAnswerText(answer.id, on: desktop)) ?? answer.body
            speaker.toggle(answer.id, text: fullText, desktop: desktop)
        }
    }

    private func replayAudio(for answer: Answer) {
        currentCard = answer
        let desktop = PhoneAPI.base
        Task {
            let fullText = (try? await PhoneAPI.fullAnswerText(answer.id, on: desktop)) ?? answer.body
            speaker.replay(answer.id, text: fullText, desktop: desktop)
        }
    }

    private func saveHiddenIDs() {
        let trimmed = Array(hiddenAnswerIDs.prefix(200))
        hiddenAnswerIDs = Set(trimmed)
        UserDefaults.standard.set(trimmed, forKey: Self.hiddenKey)
    }

    @MainActor func refresh() async {
        guard !loading else { return }
        loading = true; defer { loading = false }
        do {
            let latest: [Answer]
            if let grouped = try? await PhoneAPI.mobileInbox() {
                latest = grouped
            } else {
                let data = try await Link.shared.request(["action":"inbox"])
                latest = try JSONDecoder().decode([Answer].self, from: data)
            }
            let incomingIDs = Set(latest.map(\.id))
            if !hasLoadedOnce {
                hasLoadedOnce = true
                seenIDs = incomingIDs
            } else {
                let unseen = latest.reversed().filter { !seenIDs.contains($0.id) }
                seenIDs.formUnion(incomingIDs)
                if !unseen.isEmpty && isVisible && !isCoveredBySheet && !WatchPresence.shared.isActiveOnWrist && canRunVoiceLoop {
                    for item in unseen where !autoplayQueue.contains(where: { $0.id == item.id }) && currentCard?.id != item.id {
                        autoplayQueue.append(item)
                    }
                    advanceInboxQueueIfIdle()
                }
            }
            answers = latest
            status = ""
        } catch { status = error.localizedDescription }
    }
}
#endif

@MainActor @Observable final class AnswerSpeaker: NSObject, AVAudioPlayerDelegate {
    static let shared = AnswerSpeaker()
    private var load: Task<Void, Never>?
    private var finishTask: Task<Void, Never>?
    private var player: AVAudioPlayer?
    private nonisolated(unsafe) var routeObserver: NSObjectProtocol?
    private var cache: [(id: String, data: Data)] = []
    private var autoplayedOrder: [String] = []
    #if os(iOS)
    private var segmentBridge: URL?
    private var segmentMessageID: String?
    private var segmentMode: String = "full"
    private var segmentReadCode = false
    private var currentSegmentIndex = 0
    private var totalSegments = 1
    private var nextSegmentTask: Task<Data?, Never>?
    private var nowPlayingTitle: String = "Walk"
    var onRemoteNext: (() -> Void)?
    var onRemoteToggleMic: (() -> Void)?
    #endif
    private(set) var playbackRate: Float = {
        let saved = UserDefaults.standard.float(forKey: "walkPlaybackRate")
        return (saved >= 0.75 && saved <= 2.0) ? saved : 1.0
    }()
    var rateLabel: String {
        playbackRate == 1.0 ? "1x" : String(format: "%.2gx", playbackRate)
    }
    private(set) var selectedID: String?
    private(set) var isAutomatic = false
    var isPreparing: Bool { load != nil }
    private(set) var isPlaying = false
    private(set) var isPaused = false
    private(set) var activeRoute = ""
    private(set) var finishedSequence = 0
    private(set) var lastFinishedID: String?
    private(set) var lastFinishedAutomatic = false
    private(set) var pendingPlaybackID: String?
    private(set) var error: String?

    override init() {
        super.init()
        routeObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification,
            object: AVAudioSession.sharedInstance(),
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.updateActiveRoute() }
        }
        #if os(iOS)
        WatchPresence.shared.onWristBecameActive = { [weak self] in
            Task { @MainActor in
                guard let self, self.isAutomatic, (self.isPreparing || self.isPlaying) else { return }
                self.stop()
            }
        }
        configureRemoteCommands()
        #endif
        updateActiveRoute()
    }

    deinit {
        if let routeObserver { NotificationCenter.default.removeObserver(routeObserver) }
    }

    func buttonTitle(for id: String) -> String {
        guard selectedID == id else { return "Listen" }
        if isPreparing { return "Cancel audio" }
        if isPlaying { return "Pause" }
        if isPaused { return "Resume" }
        return "Listen"
    }

    func buttonIcon(for id: String) -> String {
        guard selectedID == id else { return "speaker.wave.2" }
        if isPreparing { return "xmark.circle" }
        if isPlaying { return "pause.fill" }
        if isPaused { return "play.fill" }
        return "speaker.wave.2"
    }

    #if os(iOS)
    func toggle(_ id: String, text: String, desktop: URL, title: String = "Walk") {
        if selectedID == id {
            if isPreparing { stop(); return }
            if isPlaying { pause(); return }
            if isPaused { Task { await resumeAsync() }; return }
        }
        play(id, text: text, desktop: desktop, automatic: false, title: title)
    }

    func play(
        _ id: String,
        text: String,
        desktop: URL,
        automatic: Bool = false,
        title: String = "Walk",
        modeOverride: String? = nil,
        readCode: Bool = false,
        useSegmented: Bool = true
    ) {
        if automatic {
            if WatchPresence.shared.isActiveOnWrist { return }
            guard !autoplayedOrder.contains(id) else { return }
            autoplayedOrder.append(id)
            if autoplayedOrder.count > 64 { autoplayedOrder.removeFirst(autoplayedOrder.count - 64) }
        }
        let bridge = PhoneAPI.speechBridge(for: desktop)
        let mode = modeOverride ?? (UserDefaults.standard.string(forKey: "walkPlaybackMode") ?? "full")
        nowPlayingTitle = title
        clearSegmentState()
        let canSegment = useSegmented && UUID(uuidString: id) != nil
        if canSegment {
            segmentBridge = bridge
            segmentMessageID = id
            segmentMode = mode
            segmentReadCode = readCode
            currentSegmentIndex = 0
            totalSegments = 1
        }
        start(id: id, automatic: automatic, bypassCache: modeOverride != nil || readCode) { [weak self] in
            if canSegment,
               let first = try? await PhoneAPI.playbackSegment(messageID: id, index: 0, mode: mode, readCode: readCode, on: bridge) {
                await MainActor.run {
                    self?.totalSegments = max(1, first.totalSegments)
                    self?.currentSegmentIndex = 0
                    self?.prefetchNextSegment()
                }
                return first.audio
            }
            await MainActor.run { self?.clearSegmentState() }
            return try await PhoneAPI.kokoroAudio(text, on: bridge)
        }
    }

    func replay(_ id: String, text: String, desktop: URL, title: String = "Walk") {
        if selectedID == id, totalSegments <= 1, let player {
            player.currentTime = 0
            Task { await resumeAsync() }
            return
        }
        play(id, text: text, desktop: desktop, automatic: false, title: title)
    }

    func skipBackward(_ seconds: TimeInterval = 10) {
        guard let player else { return }
        player.currentTime = max(0, player.currentTime - seconds)
        if !isPlaying {
            Task { await resumeAsync() }
        } else {
            updateNowPlayingInfo()
        }
    }

    func cycleRate() {
        let steps: [Float] = [1.0, 1.25, 1.5, 1.75]
        let nextIndex = (steps.firstIndex(where: { abs($0 - playbackRate) < 0.05 }).map { $0 + 1 } ?? 0) % steps.count
        setRate(steps[nextIndex])
    }

    func adjustRate(by delta: Float) {
        let clamped = max(0.75, min(2.0, (playbackRate + delta) * 4.0).rounded() / 4.0)
        setRate(clamped)
    }

    func setRate(_ rate: Float) {
        playbackRate = rate
        UserDefaults.standard.set(rate, forKey: "walkPlaybackRate")
        if let player {
            player.enableRate = true
            player.rate = rate
        }
        updateNowPlayingInfo()
    }

    private func clearSegmentState() {
        nextSegmentTask?.cancel()
        nextSegmentTask = nil
        segmentBridge = nil
        segmentMessageID = nil
        currentSegmentIndex = 0
        totalSegments = 1
    }

    private func prefetchNextSegment() {
        let nextIdx = currentSegmentIndex + 1
        guard nextIdx < totalSegments,
              let bridge = segmentBridge,
              let msgID = segmentMessageID else {
            nextSegmentTask = nil
            return
        }
        let mode = segmentMode
        let readCode = segmentReadCode
        nextSegmentTask?.cancel()
        nextSegmentTask = Task {
            try? await PhoneAPI.playbackSegment(messageID: msgID, index: nextIdx, mode: mode, readCode: readCode, on: bridge).audio
        }
    }

    private func configureRemoteCommands() {
        let center = MPRemoteCommandCenter.shared()
        center.playCommand.isEnabled = true
        center.playCommand.addTarget { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                if self.isPaused {
                    await self.resumeAsync()
                } else if !self.isPlaying {
                    self.onRemoteToggleMic?()
                }
            }
            return .success
        }
        center.pauseCommand.isEnabled = true
        center.pauseCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.pause() }
            return .success
        }
        center.togglePlayPauseCommand.isEnabled = true
        center.togglePlayPauseCommand.addTarget { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                if self.isPlaying {
                    self.pause()
                } else if self.isPaused {
                    await self.resumeAsync()
                } else {
                    self.onRemoteToggleMic?()
                }
            }
            return .success
        }
        center.nextTrackCommand.isEnabled = true
        center.nextTrackCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.onRemoteNext?() }
            return .success
        }
        center.previousTrackCommand.isEnabled = true
        center.previousTrackCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.skipBackward(10) }
            return .success
        }
        center.skipBackwardCommand.isEnabled = true
        center.skipBackwardCommand.preferredIntervals = [10]
        center.skipBackwardCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.skipBackward(10) }
            return .success
        }
    }

    private func updateNowPlayingInfo() {
        var info: [String: Any] = [
            MPMediaItemPropertyTitle: nowPlayingTitle,
            MPMediaItemPropertyArtist: "Walk · Kokoro",
            MPNowPlayingInfoPropertyPlaybackRate: isPlaying ? Double(playbackRate) : 0.0,
        ]
        if let player {
            info[MPMediaItemPropertyPlaybackDuration] = player.duration
            info[MPNowPlayingInfoPropertyElapsedPlaybackTime] = player.currentTime
        }
        MPNowPlayingInfoCenter.default().nowPlayingInfo = info
    }
    #else
    func toggle(_ answerID: String) {
        if selectedID == answerID {
            if isPreparing { stop(); return }
            if isPlaying { pause(); return }
            if isPaused { Task { await resumeAsync() }; return }
        }
        play(answerID, automatic: false)
    }

    func play(_ answerID: String, automatic: Bool = false) {
        start(id: answerID, automatic: automatic) { try await Self.download(answerID) }
    }

    func replay(_ answerID: String) {
        if selectedID == answerID, let player {
            player.currentTime = 0
            Task { await resumeAsync() }
            return
        }
        play(answerID, automatic: false)
    }

    func resumePendingIfActive() {
        guard let id = pendingPlaybackID,
              WKApplication.shared().applicationState == .active,
              !isPlaying, !isPreparing else { return }
        pendingPlaybackID = nil
        play(id, automatic: true)
    }

    private func hasExternalAudioRoute() -> Bool {
        let session = AVAudioSession.sharedInstance()
        let externalPorts: Set<AVAudioSession.Port> = [
            .bluetoothA2DP, .bluetoothHFP, .bluetoothLE, .headphones, .headsetMic, .airPlay
        ]
        return session.currentRoute.outputs.contains(where: { externalPorts.contains($0.portType) })
            || (session.availableInputs ?? []).contains(where: { externalPorts.contains($0.portType) })
    }
    #endif

    private func cachedData(for id: String) -> Data? {
        cache.first(where: { $0.id == id })?.data
    }

    private func storeCache(id: String, data: Data) {
        cache.removeAll { $0.id == id }
        cache.append((id: id, data: data))
        if cache.count > 6 { cache.removeFirst(cache.count - 6) }
    }

    private func start(id: String, automatic: Bool, bypassCache: Bool = false, loadAudio: @escaping () async throws -> Data) {
        stop()
        selectedID = id
        isAutomatic = automatic
        error = nil
        load = Task {
            do {
                #if os(iOS)
                if automatic && WatchPresence.shared.isActiveOnWrist {
                    stop()
                    return
                }
                #endif
                let data: Data
                if !bypassCache, let cached = cachedData(for: id) {
                    data = cached
                } else {
                    data = try await loadAudio()
                    if !bypassCache { storeCache(id: id, data: data) }
                }
                try Task.checkCancellation()
                #if os(iOS)
                if automatic && WatchPresence.shared.isActiveOnWrist {
                    stop()
                    return
                }
                #endif
                load = nil
                #if os(watchOS)
                if automatic && WKApplication.shared().applicationState != .active && !hasExternalAudioRoute() {
                    pendingPlaybackID = id
                    WKInterfaceDevice.current().play(.notification)
                    return
                }
                #endif
                try await activateAudioSession()
                try Task.checkCancellation()
                let player: AVAudioPlayer
                if let hinted = try? AVAudioPlayer(data: data, fileTypeHint: AVFileType.mp3.rawValue) {
                    player = hinted
                } else {
                    player = try AVAudioPlayer(data: data)
                }
                player.delegate = self
                player.enableRate = true
                player.rate = playbackRate
                player.prepareToPlay()
                self.player = player
                updateActiveRoute()
                guard player.play() else {
                    stop()
                    throw WalkError(message: "Unable to play the Kokoro speech audio.")
                }
                isPlaying = true
                isPaused = false
                #if os(iOS)
                updateNowPlayingInfo()
                #endif
            } catch {
                guard !Task.isCancelled else { return }
                load = nil
                isPlaying = false
                isPaused = false
                let raw = error.localizedDescription
                #if os(watchOS)
                let nsError = error as NSError
                Link.shared.reportDiagnostic("watch \(nsError.domain) \(nsError.code): \(raw)")
                #endif
                self.error = raw.localizedCaseInsensitiveContains("kokoro")
                    ? raw
                    : "Kokoro unavailable: \(raw)"
            }
        }
    }

    func pause(deactivateSession: Bool = true) {
        finishTask?.cancel()
        finishTask = nil
        pendingPlaybackID = nil
        if load != nil {
            stop(deactivateSession: deactivateSession)
            return
        }
        guard let player, isPlaying else { return }
        player.pause()
        isPlaying = false
        isPaused = true
        #if os(iOS)
        updateNowPlayingInfo()
        #endif
        if deactivateSession {
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
    }

    func resumeAsync() async {
        guard let player else { return }
        error = nil
        do {
            try await activateAudioSession()
            updateActiveRoute()
            player.enableRate = true
            player.rate = playbackRate
            guard player.play() else {
                throw WalkError(message: "Unable to resume Kokoro audio.")
            }
            isPlaying = true
            isPaused = false
            #if os(iOS)
            updateNowPlayingInfo()
            #endif
        } catch {
            self.error = error.localizedDescription
        }
    }

    func stop(deactivateSession: Bool = true) {
        load?.cancel()
        load = nil
        finishTask?.cancel()
        finishTask = nil
        pendingPlaybackID = nil
        #if os(iOS)
        clearSegmentState()
        #endif
        isPlaying = false
        isPaused = false
        isAutomatic = false
        guard let player else { return }
        self.player = nil
        player.stop()
        #if os(iOS)
        MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
        #endif
        if deactivateSession {
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
    }

    private func activateAudioSession() async throws {
        let session = AVAudioSession.sharedInstance()
        #if os(iOS)
        if AVAudioApplication.shared.recordPermission == .granted {
            try session.setCategory(.playAndRecord, mode: .default,
                                    options: [.defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP])
            if #available(iOS 18.2, *), session.isEchoCancelledInputAvailable {
                try? session.setPrefersEchoCancelledInput(true)
            }
        } else {
            try session.setCategory(.playback, mode: .spokenAudio)
        }
        try session.setActive(true)
        #else
        try session.setCategory(.playback, mode: .default, policy: .default)
        try session.setActive(true)
        if hasExternalAudioRoute() {
            do {
                try session.setCategory(.playback, mode: .default, policy: .longFormAudio, options: [])
                try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                    session.activate(options: []) { activated, error in
                        if activated && error == nil {
                            continuation.resume()
                        } else {
                            continuation.resume(throwing: error ?? WalkError(message: "No audio output route is available on Watch."))
                        }
                    }
                }
            } catch {
                try session.setCategory(.playback, mode: .default, policy: .default)
                try session.setActive(true)
            }
        }
        #endif
    }

    private func updateActiveRoute() {
        let outputs = AVAudioSession.sharedInstance().currentRoute.outputs
        activeRoute = outputs.map(\.portName).filter { !$0.isEmpty }.joined(separator: ", ")
    }

    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        let id = ObjectIdentifier(player)
        Task { @MainActor in
            guard self.player.map(ObjectIdentifier.init) == id else { return }
            let finishedID = self.selectedID
            let wasAuto = self.isAutomatic
            self.isPlaying = false
            self.isPaused = false
            self.player = nil
            #if os(iOS)
            if flag, self.currentSegmentIndex + 1 < self.totalSegments,
               let nextTask = self.nextSegmentTask {
                self.currentSegmentIndex += 1
                self.prefetchNextSegment()
                if let nextData = await nextTask.value {
                    do {
                        let nextPlayer: AVAudioPlayer
                        if let hinted = try? AVAudioPlayer(data: nextData, fileTypeHint: AVFileType.mp3.rawValue) {
                            nextPlayer = hinted
                        } else {
                            nextPlayer = try AVAudioPlayer(data: nextData)
                        }
                        nextPlayer.delegate = self
                        nextPlayer.enableRate = true
                        nextPlayer.rate = self.playbackRate
                        nextPlayer.prepareToPlay()
                        self.player = nextPlayer
                        if nextPlayer.play() {
                            self.isPlaying = true
                            self.isPaused = false
                            self.updateNowPlayingInfo()
                            return
                        }
                    } catch {
                        self.error = "Kokoro segment playback failed."
                    }
                }
            }
            self.clearSegmentState()
            #endif
            self.isAutomatic = false
            self.finishTask?.cancel()
            if flag, let finishedID {
                #if os(watchOS)
                let drainDelay: Duration = .milliseconds(250)
                #else
                let drainDelay: Duration = .milliseconds(50)
                #endif
                self.finishTask = Task { @MainActor in
                    do { try await Task.sleep(for: drainDelay) }
                    catch { return }
                    guard !Task.isCancelled, self.player == nil, !self.isPlaying, !self.isPreparing else { return }
                    self.finishTask = nil
                    #if os(watchOS)
                    try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
                    #endif
                    self.lastFinishedID = finishedID
                    self.lastFinishedAutomatic = wasAuto
                    self.finishedSequence += 1
                }
            } else {
                try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
                if !flag {
                    self.error = "Kokoro speech audio stopped before it finished."
                }
            }
        }
    }

    #if os(watchOS)
    private static func download(_ id: String) async throws -> Data {
        let token = UUID().uuidString
        let deadline = ContinuousClock.now + .seconds(150)
        var audio = Data()
        var offset = 0
        while ContinuousClock.now < deadline {
            try Task.checkCancellation()
            let data = try await Link.shared.request([
                "action": "speech", "id": id, "token": token, "offset": String(offset)
            ])
            let chunk = try JSONDecoder().decode(WatchSpeechChunk.self, from: data)
            guard let bytes = chunk.bytes else {
                try await Task.sleep(for: .milliseconds(350))
                continue
            }
            guard !bytes.isEmpty, audio.count + bytes.count <= 10_000_000,
                  chunk.next == 0 || chunk.next == offset + bytes.count else {
                throw WalkError(message: "Invalid Kokoro speech audio.")
            }
            audio.append(bytes)
            if chunk.next == 0 { return audio }
            offset = chunk.next
        }
        throw WalkError(message: "Kokoro took too long to prepare the audio.")
    }
    #endif
}

#if os(watchOS)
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
    @AppStorage("pocketWalkMode") private var pocketWalkMode = true
    @AppStorage("walkPlaybackMode") private var playbackMode = "full"
    @State private var lastAutoplayedSessionID: String?
    private var canRunVoiceLoop: Bool { scenePhase == .active || pocketWalkMode }
    private var speaker: AnswerSpeaker { queue.speaker }

    private var activeFailure: String? {
        if !failureBanner.isEmpty { return failureBanner }
        return queue.failedError(in: answer.session)
    }

    var body: some View {
        ScrollView {
            VStack(alignment:.leading, spacing:10) {
                Text(answer.title).foregroundStyle(.cyan)

                // Distinct state banner: Listening / Sending / Accepted / Failed
                if dictation.isListening {
                    Label(dictation.isRecording ? "Listening…" : "Starting mic…", systemImage: "waveform")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.green)
                } else if sending {
                    HStack(spacing: 6) {
                        ProgressView()
                        Text("Sending reply…").font(.caption.weight(.semibold))
                    }
                } else if let failure = activeFailure {
                    Label(failure, systemImage: "exclamationmark.triangle.fill")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .accessibilityAddTraits(.updatesFrequently)
                } else if !acceptedBanner.isEmpty || queue.isWaiting(in: answer.session) {
                    Label(queue.isWaiting(in: answer.session) ? "Accepted · Waiting for reply…" : acceptedBanner,
                          systemImage: "checkmark.circle.fill")
                        .font(.caption.weight(.semibold))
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
                        .font(.caption2)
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
                    Text(fullAnswer ?? answer.body).frame(maxWidth:.infinity,alignment:.leading)
                }
            }.padding(.horizontal,6)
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
                    let page = try JSONDecoder().decode(Page.self,from:data)
                    guard page.next == 0 || page.next > offset else {
                        throw WalkError(message:"Invalid page position.")
                    }
                    full += page.body; offset=page.next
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
            _ = try await Link.shared.request(["action":"reply","message_id":answer.id,"session_id":answer.session,
                                               "text":trimmed,"request_id":currentRequestID,"watch_delivery":"1",
                                               "desktop":queue.desktop])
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
            // Rotate requestID only on definitive pre-dispatch rejections so transport retries remain idempotent.
            let preDispatchRejection = [
                "open in the Codex desktop app", "busy", "Wait for", "Invalid", "changed", "Select a provider"
            ].contains(where: { message.localizedCaseInsensitiveContains($0) })
            if preDispatchRejection {
                requestID = UUID().uuidString
            }
        }
    }
}
#endif
