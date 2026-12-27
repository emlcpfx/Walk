import Observation
import UserNotifications
import WatchKit

@MainActor @Observable final class WatchReplyQueue: NSObject, UNUserNotificationCenterDelegate {
    static let shared = WatchReplyQueue()
    private static let key = "watchReplyQueue"
    private struct Saved: Codable {
        var desktop = ""
        var seen: [String] = []
        var ready: [Answer] = []
        var pending: [WatchReplyUpdate] = []
        var completed: [String]? = nil
        var drafts: [String: String]? = nil
        var failedErrors: [String: String]? = nil
        var answersBySession: [String: Answer]? = nil
    }

    private var saved: Saved
    private var active = false
    private var editing = false
    private var sending = false
    private var advancing = false
    private var paused = false
    private var userPoppedToRoot = false
    private(set) var answers: [Answer] = []
    private(set) var error: String?
    private(set) var notificationWarning: String?
    private(set) var canEnableNotifications = false
    var path: [Answer] = [] {
        didSet {
            if !oldValue.isEmpty && path.isEmpty && !ready.isEmpty {
                userPoppedToRoot = true
            }
        }
    }
    let speaker = AnswerSpeaker()
    var desktop: String { saved.desktop }
    var ready: [Answer] { saved.ready }

    private override init() {
        saved = UserDefaults.standard.data(forKey: Self.key)
            .flatMap { try? JSONDecoder().decode(Saved.self, from: $0) } ?? Saved()
        super.init()
        advancing = !saved.ready.isEmpty
        UNUserNotificationCenter.current().delegate = self
    }

    func isWaiting(in session: String) -> Bool {
        saved.pending.contains { $0.sessionID == session }
    }

    func savedDraft(in session: String) -> String? {
        saved.drafts?[session]
    }

    func clearDraft(in session: String) {
        saved.drafts?.removeValue(forKey: session)
        saved.failedErrors?.removeValue(forKey: session)
        save()
    }

    func failedError(in session: String) -> String? {
        saved.failedErrors?[session]
    }

    func setActive(_ value: Bool) {
        active = value
        Link.shared.reportPresence(active: value)
        if active {
            speaker.resumePendingIfActive()
            if !userPoppedToRoot && path.isEmpty && !saved.ready.isEmpty {
                advancing = true
            }
            playNextIfReady()
        }
    }

    func setEditing(_ value: Bool) {
        editing = value
        if !value { playNextIfReady() }
    }

    func setSending(_ value: Bool) {
        sending = value
        if !value { playNextIfReady() }
    }

    func clearQueue() {
        saved.ready.removeAll()
        paused = false
        advancing = false
        userPoppedToRoot = false
        speaker.stop()
        path = []
        save()
    }

    func accepted(_ update: WatchReplyUpdate, draft: String, after answer: Answer) {
        var drafts = saved.drafts ?? [:]
        drafts[answer.session] = draft
        saved.drafts = drafts
        saved.failedErrors?.removeValue(forKey: answer.session)
        var bySession = saved.answersBySession ?? [:]
        bySession[answer.session] = answer
        saved.answersBySession = bySession

        if saved.completed?.contains(update.requestID) != true,
           !saved.pending.contains(where: { $0.requestID == update.requestID }) {
            saved.pending.append(update)
        }
        save()

        userPoppedToRoot = false
        if ready.first?.id == answer.id {
            advance(after: answer)
        } else {
            saved.ready.removeAll { $0.id == answer.id }
            save()
            paused = false
            advancing = true
            playNextIfReady()
        }
    }

    func advance(after answer: Answer) {
        let wasFirst = saved.ready.first?.id == answer.id
        saved.ready.removeAll { $0.id == answer.id }
        if wasFirst || path.last?.id == answer.id { speaker.stop() }
        save()
        paused = false
        userPoppedToRoot = false
        advancing = true
        playNextIfReady()
    }

    func openQueue() {
        paused = false
        userPoppedToRoot = false
        advancing = true
        playNextIfReady()
    }

    func openAnswer(_ answer: Answer) {
        paused = false
        userPoppedToRoot = false
        advancing = false
        if path.last?.id == answer.id {
            speaker.play(answer.id, automatic: false)
        } else {
            path = [answer]
        }
    }

    func pausePlayback() {
        paused = true
        advancing = false
        speaker.pause()
    }

    func playOpenedAnswer(_ answer: Answer) {
        guard !paused, path.last?.id == answer.id else { return }
        if speaker.selectedID == answer.id && (speaker.isPlaying || speaker.isPreparing) { return }
        speaker.play(answer.id, automatic: ready.contains(where: { $0.id == answer.id }))
    }

    func sync() async {
        do {
            Link.shared.reportPresence(active: active)
            let result = try await Link.shared.request(["action": "watchInbox"])
            let snapshot = try JSONDecoder().decode(WatchInboxSnapshot.self, from: result)
            try Task.checkCancellation()
            answers = snapshot.answers
            error = nil
            await receiveInbox(snapshot, resetIfNeeded: true)
            for pending in saved.pending {
                guard !Task.isCancelled else { return }
                let data = try await Link.shared.request([
                    "action": "watchReplyStatus", "request_id": pending.requestID,
                    "session_id": pending.sessionID, "desktop": pending.desktop
                ])
                await receive(try JSONDecoder().decode(WatchReplyUpdate.self, from: data))
            }
        } catch {
            if !Task.isCancelled { self.error = error.localizedDescription }
        }
    }

    func receiveInbox(_ snapshot: WatchInboxSnapshot, resetIfNeeded: Bool = false) async {
        if saved.desktop != snapshot.desktop {
            guard resetIfNeeded else { return }
            saved = Saved(desktop: snapshot.desktop, seen: snapshot.answers.map(\.id))
            advancing = false
            userPoppedToRoot = false
            speaker.stop()
            path = []
            save()
            return
        }
        for answer in snapshot.answers.reversed() { await enqueue(answer) }
    }

    func receive(_ update: WatchReplyUpdate) async {
        guard update.answer != nil || update.failed else { return }
        if saved.desktop.isEmpty { saved.desktop = update.desktop }
        guard saved.desktop == update.desktop else { return }
        guard saved.completed?.contains(update.requestID) != true else { return }
        saved.completed = Array(((saved.completed ?? []) + [update.requestID]).suffix(64))
        saved.pending.removeAll { $0.requestID == update.requestID }
        if let answer = update.answer {
            saved.drafts?.removeValue(forKey: update.sessionID)
            saved.failedErrors?.removeValue(forKey: update.sessionID)
            save()
            await enqueue(answer)
        } else if update.failed {
            let detail = update.error ?? "The assistant couldn’t complete this turn."
            var failed = saved.failedErrors ?? [:]
            failed[update.sessionID] = detail
            saved.failedErrors = failed
            save()
            self.error = detail
            WKInterfaceDevice.current().play(.failure)
            if !speaker.isPlaying && !speaker.isPreparing,
               let target = saved.answersBySession?[update.sessionID]
                ?? answers.first(where: { $0.session == update.sessionID }) {
                paused = true
                advancing = false
                path = [target]
            }
        }
    }

    func checkNotificationPermission() async {
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        canEnableNotifications = settings.authorizationStatus == .notDetermined
        switch settings.authorizationStatus {
        case .denied:
            notificationWarning = "Enable Walk alerts and sounds in Watch Settings > Notifications."
        case .authorized, .provisional, .ephemeral:
            if settings.soundSetting == .disabled || settings.alertSetting == .disabled {
                notificationWarning = "Turn on Alerts and Sound for Walk in Watch Settings > Notifications."
            } else {
                notificationWarning = nil
            }
        default:
            notificationWarning = nil
        }
    }

    func enableNotifications() async {
        do {
            if try await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) {
                canEnableNotifications = false
            } else {
                error = "Allow Walk notifications in the Watch notification settings."
            }
        } catch {
            self.error = error.localizedDescription
        }
        await checkNotificationPermission()
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        let isActive = await MainActor.run { self.active }
        if !isActive {
            await MainActor.run { WKInterfaceDevice.current().play(.notification) }
            return [.banner, .list, .sound]
        }
        return []
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse
    ) async {
        let id = response.notification.request.identifier
        await showNotificationReply(id)
    }

    private func showNotificationReply(_ id: String) {
        let target = saved.ready.first(where: { $0.id == id })
            ?? answers.first(where: { $0.id == id })
            ?? saved.ready.first
        guard let target else { return }
        if let idx = saved.ready.firstIndex(where: { $0.id == target.id }), idx > 0 {
            let item = saved.ready.remove(at: idx)
            saved.ready.insert(item, at: 0)
            save()
        }
        paused = false
        userPoppedToRoot = false
        advancing = false
        if path.last?.id == target.id {
            speaker.play(target.id, automatic: true)
        } else {
            path = [target]
        }
    }

    private func enqueue(_ answer: Answer) async {
        guard !saved.seen.contains(answer.id) else { return }
        let wasEmpty = saved.ready.isEmpty
        saved.seen = Array((saved.seen + [answer.id]).suffix(120))
        saved.ready.append(answer)
        save()
        userPoppedToRoot = false
        if wasEmpty || (path.isEmpty && !paused) {
            advancing = true
            playNextIfReady()
        }
        if !active {
            WKInterfaceDevice.current().play(.notification)
            let center = UNUserNotificationCenter.current()
            let settings = await center.notificationSettings()
            guard settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional else { return }
            let content = UNMutableNotificationContent()
            content.title = answer.title.isEmpty ? "Walk reply" : "Walk · \(answer.title)"
            content.body = String(answer.body.prefix(160))
            content.sound = .default
            try? await center.add(UNNotificationRequest(identifier: answer.id, content: content, trigger: nil))
        }
    }

    private func playNextIfReady() {
        guard active, advancing, !paused, !editing, !sending, !userPoppedToRoot,
              !speaker.isPlaying, !speaker.isPreparing, let next = ready.first else { return }
        advancing = false
        if path.last?.id == next.id {
            playOpenedAnswer(next)
        } else {
            path = [next]
        }
    }

    private func save() {
        if let data = try? JSONEncoder().encode(saved) { UserDefaults.standard.set(data, forKey: Self.key) }
    }
}
