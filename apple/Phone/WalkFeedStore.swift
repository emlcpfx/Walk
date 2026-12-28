import Foundation
import Observation
import SwiftUI
import UIKit

struct UnifiedConversation: Identifiable, Hashable, Sendable {
    let id: String
    let title: String
    let project: String?
    let provider: String?
    let preview: String?
    let updatedAt: TimeInterval
    let rawDate: String?
    let isUnread: Bool
    let answer: Answer?
    let desktopThread: PhoneAPI.DesktopThread?

    var providerLabel: String? {
        WalkProvider.displayName(provider)
    }
}

@MainActor @Observable final class WalkFeedStore {
    private static let hiddenKey = "walkHiddenInboxAnswerIDs"
    private let speaker = AnswerSpeaker.shared

    var answers: [Answer] = []
    var desktopThreads: [PhoneAPI.DesktopThread] = []
    var catalogLoading = false
    var openingThreadID: String?
    var hiddenAnswerIDs: Set<String> = Set(
        UserDefaults.standard.stringArray(forKey: hiddenKey) ?? []
    )
    var seenIDs: Set<String> = []
    var hasLoadedOnce = false
    var isVisible = false
    var isCoveredBySheet = false
    var scenePhase: ScenePhase = .active
    var status = ""
    var loading = false
    var autoplayQueue: [Answer] = []
    var currentCard: Answer?
    var quickDraft = ""
    var quickSending = false
    var quickStatus = ""
    var quickRequestID = UUID().uuidString
    var lastAutoplayedSessionID: String?
    let voice = PhoneVoiceCapture()

    var pocketWalkMode: Bool {
        get {
            if UserDefaults.standard.object(forKey: "pocketWalkMode") == nil { return true }
            return UserDefaults.standard.bool(forKey: "pocketWalkMode")
        }
        set {
            UserDefaults.standard.set(newValue, forKey: "pocketWalkMode")
        }
    }

    var playbackMode: String {
        get { UserDefaults.standard.string(forKey: "walkPlaybackMode") ?? "full" }
        set { UserDefaults.standard.set(newValue, forKey: "walkPlaybackMode") }
    }

    var canRunVoiceLoop: Bool {
        scenePhase == .active || pocketWalkMode
    }

    var visibleConversations: [Answer] {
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

    func unifiedConversations(providerFilter: String, query: String) -> [UnifiedConversation] {
        var threadsByExternalID: [String: PhoneAPI.DesktopThread] = [:]
        for thread in desktopThreads {
            threadsByExternalID[thread.id.lowercased()] = thread
        }
        var consumedThreadIDs = Set<String>()
        var items: [UnifiedConversation] = []

        for answer in visibleConversations {
            var matchedThread: PhoneAPI.DesktopThread?
            if let ext = answer.externalSessionID?.lowercased(), let thread = threadsByExternalID[ext] {
                matchedThread = thread
                consumedThreadIDs.insert(thread.id.lowercased())
            }
            let answerEpoch = Self.parsedEpoch(answer.date) ?? 0
            let updatedAt = max(answerEpoch, matchedThread?.updated ?? 0)
            let canonicalProvider = WalkProvider.canonical(matchedThread?.provider ?? answer.provider)
            let title = {
                if let t = matchedThread?.title, !t.isEmpty { return t }
                return answer.title
            }()
            let project: String? = {
                if let p = matchedThread?.project, !p.isEmpty { return p }
                return answer.project
            }()
            items.append(UnifiedConversation(
                id: "session:\(answer.session)",
                title: title,
                project: project,
                provider: canonicalProvider,
                preview: answer.body,
                updatedAt: updatedAt,
                rawDate: answer.date,
                isUnread: answer.listenedAt == nil,
                answer: answer,
                desktopThread: matchedThread
            ))
        }

        for thread in desktopThreads {
            guard !consumedThreadIDs.contains(thread.id.lowercased()) else { continue }
            items.append(UnifiedConversation(
                id: "desktop:\(thread.provider):\(thread.id)",
                title: thread.title,
                project: thread.project.isEmpty ? nil : thread.project,
                provider: WalkProvider.canonical(thread.provider),
                preview: nil,
                updatedAt: thread.updated,
                rawDate: nil,
                isUnread: false,
                answer: nil,
                desktopThread: thread
            ))
        }

        let canonicalFilter = WalkProvider.canonical(providerFilter)
        let filtered = items.filter { item in
            if let canonicalFilter, item.provider != canonicalFilter {
                return false
            }
            let trimmedQuery = query.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmedQuery.isEmpty { return true }
            let searchable = [
                item.title,
                item.project ?? "",
                item.providerLabel ?? "",
                item.preview ?? ""
            ].joined(separator: " ")
            return VoiceSearch.matches(searchable, query: trimmedQuery)
        }

        return filtered.sorted { lhs, rhs in
            if lhs.updatedAt != rhs.updatedAt {
                return lhs.updatedAt > rhs.updatedAt
            }
            return lhs.title.localizedCaseInsensitiveCompare(rhs.title) == .orderedAscending
        }
    }

    var activeCard: Answer? {
        currentCard ?? answers.first(where: { $0.id == speaker.selectedID }) ?? visibleConversations.first
    }

    private var draftBinding: Binding<String> {
        Binding(
            get: { self.quickDraft },
            set: { self.quickDraft = $0 }
        )
    }

    func attachRemoteHandlers() {
        speaker.onRemoteNext = { [weak self] in self?.skipToNextQueued() }
        speaker.onRemoteToggleMic = { [weak self] in
            guard let self, let target = self.currentCard ?? self.visibleConversations.first else { return }
            self.toggleMic(for: target)
        }
    }

    func detachRemoteHandlers() {
        speaker.onRemoteNext = nil
        speaker.onRemoteToggleMic = nil
        UIApplication.shared.isIdleTimerDisabled = false
    }

    func updateIdleTimer() {
        let busy = speaker.isPlaying || speaker.isPreparing || voice.isListening || quickSending
        UIApplication.shared.isIdleTimerDisabled = isVisible && busy && !pocketWalkMode
    }

    func handleSpeakerPlayingChanged(_ playing: Bool) {
        updateIdleTimer()
        guard playing, isVisible, !isCoveredBySheet, canRunVoiceLoop,
              !voice.isListening, !quickSending,
              quickDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              let target = currentCard, speaker.selectedID == target.id else { return }
        Task { @MainActor [weak self] in
            guard let self else { return }
            await self.voice.start(
                updating: self.draftBinding,
                automatic: true,
                playingText: target.body,
                onBargeIn: { [weak self] in self?.speaker.pause(deactivateSession: false) },
                onBargeInFalseAlarm: { [weak self] in Task { await self?.speaker.resumeAsync() } },
                onSend: { [weak self] in Task { await self?.sendQuickReply(for: target) } },
                onCommand: { [weak self] in self?.handleQuickCommand($0, for: target) }
            )
        }
    }

    func handleSpeakerFinished() {
        guard isVisible, !isCoveredBySheet, canRunVoiceLoop,
              !WatchPresence.shared.isActiveOnWrist,
              let target = currentCard,
              speaker.lastFinishedID == target.id else { return }
        if voice.isListening {
            voice.playbackFinished(updating: draftBinding)
            WalkEarcon.shared.play(.micReady)
            return
        }
        Task { @MainActor [weak self] in
            do { try await Task.sleep(for: .milliseconds(150)) }
            catch { return }
            guard let self, self.isVisible, !self.isCoveredBySheet, self.canRunVoiceLoop,
                  !WatchPresence.shared.isActiveOnWrist,
                  self.currentCard?.id == target.id,
                  !self.speaker.isPlaying, !self.speaker.isPreparing,
                  !self.voice.isListening, !self.quickSending,
                  self.quickDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
            await self.voice.start(
                updating: self.draftBinding,
                automatic: true,
                onSend: { [weak self] in Task { await self?.sendQuickReply(for: target) } },
                onCommand: { [weak self] in self?.handleQuickCommand($0, for: target) }
            )
        }
    }

    func handleListeningChanged(_ listening: Bool) {
        updateIdleTimer()
        if !listening { advanceInboxQueueIfIdle() }
    }

    func toggleMic(for answer: Answer) {
        currentCard = answer
        if voice.isListening {
            voice.stop()
        } else {
            speaker.pause(deactivateSession: false)
            quickStatus = ""
            Task { [weak self] in
                guard let self else { return }
                await self.voice.start(
                    updating: self.draftBinding,
                    automatic: false,
                    onSend: { [weak self] in Task { await self?.sendQuickReply(for: answer) } },
                    onCommand: { [weak self] in self?.handleQuickCommand($0, for: answer) }
                )
            }
        }
    }

    func toggleAudio(for answer: Answer) {
        currentCard = answer
        if speaker.selectedID == answer.id && (speaker.isPreparing || speaker.isPlaying || speaker.isPaused) {
            speaker.toggle(answer.id, text: answer.body, desktop: PhoneAPI.base, title: answer.title)
            return
        }
        let desktop = PhoneAPI.base
        Task {
            let fullText = (try? await PhoneAPI.fullAnswerText(answer.id, on: desktop)) ?? answer.body
            speaker.toggle(answer.id, text: fullText, desktop: desktop, title: answer.title)
        }
    }

    func replayAudio(for answer: Answer) {
        currentCard = answer
        let desktop = PhoneAPI.base
        Task {
            let fullText = (try? await PhoneAPI.fullAnswerText(answer.id, on: desktop)) ?? answer.body
            speaker.replay(answer.id, text: fullText, desktop: desktop, title: answer.title)
        }
    }

    func hide(_ answer: Answer) {
        if speaker.selectedID == answer.id { speaker.stop() }
        hiddenAnswerIDs.insert(answer.id)
        saveHiddenIDs()
    }

    func restoreHidden() {
        hiddenAnswerIDs.removeAll()
        saveHiddenIDs()
    }

    func resetForBridgeSwitch() {
        voice.stop()
        speaker.stop()
        answers = []
        desktopThreads = []
        openingThreadID = nil
        autoplayQueue = []
        seenIDs = []
        hasLoadedOnce = false
        currentCard = nil
        quickDraft = ""
        quickStatus = ""
        lastAutoplayedSessionID = nil
        status = ""
        Task {
            async let inbox: Void = refresh()
            async let catalog: Void = refreshCatalog()
            _ = await (inbox, catalog)
        }
    }

    func refreshCatalog() async {
        guard !catalogLoading else { return }
        catalogLoading = true
        defer { catalogLoading = false }
        let desktop = PhoneAPI.base
        let providers = WalkProvider.allCases.map(\.rawValue)
        let fetched = await withTaskGroup(of: [PhoneAPI.DesktopThread].self) { group in
            for provider in providers {
                group.addTask {
                    (try? await PhoneAPI.desktopThreads(provider: provider, on: desktop)) ?? []
                }
            }
            var combined: [PhoneAPI.DesktopThread] = []
            for await batch in group {
                combined.append(contentsOf: batch)
            }
            return combined
        }
        guard desktop == PhoneAPI.base else { return }
        desktopThreads = fetched
    }

    func openDesktopThread(_ thread: PhoneAPI.DesktopThread) async -> PhoneAPI.OpenedConversation? {
        guard openingThreadID == nil else { return nil }
        openingThreadID = thread.id
        defer { openingThreadID = nil }
        do {
            let opened = try await PhoneAPI.openDesktopThread(provider: thread.provider, id: thread.id, on: PhoneAPI.base)
            status = ""
            return opened
        } catch {
            status = error.localizedDescription
            return nil
        }
    }

    func refresh() async {
        guard !loading else { return }
        loading = true
        defer { loading = false }
        do {
            let latest: [Answer]
            if let grouped = try? await PhoneAPI.mobileInbox() {
                latest = grouped
            } else {
                let data = try await Link.shared.request(["action": "inbox"])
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
        } catch {
            status = error.localizedDescription
        }
    }

    func advanceInboxQueueIfIdle() {
        guard isVisible, !isCoveredBySheet, canRunVoiceLoop,
              !WatchPresence.shared.isActiveOnWrist,
              !speaker.isPreparing, !speaker.isPlaying, !speaker.isPaused,
              !voice.isListening, !quickSending,
              !autoplayQueue.isEmpty else { return }
        let next = autoplayQueue.removeFirst()
        playQueued(next)
    }

    func skipToNextQueued() {
        voice.stop()
        speaker.stop()
        quickDraft = ""
        quickStatus = ""
        quickRequestID = UUID().uuidString
        if autoplayQueue.isEmpty {
            currentCard = nil
        } else {
            let next = autoplayQueue.removeFirst()
            playQueued(next)
        }
    }

    private func playQueued(_ next: Answer) {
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

    private func sessionAnnouncement(for answer: Answer) -> String? {
        defer { lastAutoplayedSessionID = answer.session }
        guard let previous = lastAutoplayedSessionID, previous != answer.session else { return nil }
        let providerLabel = WalkProvider.displayName(answer.provider) ?? ""
        let projectLabel = answer.project ?? answer.title
        if !providerLabel.isEmpty && !projectLabel.isEmpty {
            return "\(providerLabel) in \(projectLabel)."
        }
        return projectLabel.isEmpty ? nil : "\(projectLabel)."
    }

    func handleQuickCommand(_ command: WatchVoiceCommand, for answer: Answer) {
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

    func sendQuickReply(for answer: Answer) async {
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

    private func saveHiddenIDs() {
        let trimmed = Array(hiddenAnswerIDs.prefix(200))
        hiddenAnswerIDs = Set(trimmed)
        UserDefaults.standard.set(trimmed, forKey: Self.hiddenKey)
    }

    static func parsedEpoch(_ raw: String) -> TimeInterval? {
        PhoneAPI.MobileInboxResponse.FlexibleTimestamp.parseEpoch(raw)
    }

    static func formattedTimestamp(_ raw: String) -> String {
        if let epoch = parsedEpoch(raw), epoch > 0 {
            let date = Date(timeIntervalSince1970: epoch)
            return date.formatted(.relative(presentation: .numeric))
        }
        return String(raw.prefix(16))
    }

    static func formattedEpoch(_ epoch: TimeInterval, fallbackRaw: String? = nil) -> String {
        if epoch > 0 {
            return Date(timeIntervalSince1970: epoch).formatted(.relative(presentation: .numeric))
        }
        if let fallbackRaw, !fallbackRaw.isEmpty {
            return formattedTimestamp(fallbackRaw)
        }
        return ""
    }
}
