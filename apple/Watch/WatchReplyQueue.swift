import Observation
import UserNotifications

@MainActor @Observable final class WatchReplyQueue: NSObject, UNUserNotificationCenterDelegate {
    static let shared = WatchReplyQueue()
    private static let key = "watchReplyQueue"
    private struct Saved: Codable {
        var desktop = ""
        var seen: [String] = []
        var ready: [Answer] = []
        var pending: [WatchReplyUpdate] = []
        var completed: [String]? = nil
    }

    private var saved: Saved
    private var active = false
    private var editing = false
    private var sending = false
    private var advancing = false
    private var paused = false
    private(set) var answers: [Answer] = []
    private(set) var error: String?
    private(set) var canEnableNotifications = false
    var path: [Answer] = []
    let speaker = WatchAnswerSpeaker()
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

    func setActive(_ value: Bool) {
        active = value
        if active { playNextIfReady() }
    }

    func setEditing(_ value: Bool) {
        editing = value
        if !value { playNextIfReady() }
    }

    func setSending(_ value: Bool) {
        sending = value
        if !value { playNextIfReady() }
    }

    func accepted(_ update: WatchReplyUpdate, after answer: Answer) {
        if ready.first?.id == answer.id { advance(after: answer) }
        if saved.completed?.contains(update.requestID) != true,
           !saved.pending.contains(where: { $0.requestID == update.requestID }) {
            saved.pending.append(update)
            save()
        }
    }

    func advance(after answer: Answer) {
        let wasFirst = saved.ready.first?.id == answer.id
        saved.ready.removeAll { $0.id == answer.id }
        if wasFirst || path.last?.id == answer.id { speaker.stop() }
        save()
        paused = false
        advancing = true
        playNextIfReady()
    }

    func openQueue() {
        paused = false
        advancing = true
        playNextIfReady()
    }

    func pausePlayback() {
        paused = true
        advancing = false
        speaker.stop()
    }

    func playOpenedAnswer(_ answer: Answer) {
        guard !paused, path.last?.id == answer.id, ready.contains(where: { $0.id == answer.id }) else { return }
        speaker.play(answer.id)
    }

    func sync() async {
        do {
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
        save()
        if let answer = update.answer { await enqueue(answer) }
        else if update.failed { error = "A reply failed. Check the conversation before retrying." }
    }

    func checkNotificationPermission() async {
        canEnableNotifications = await UNUserNotificationCenter.current().notificationSettings().authorizationStatus == .notDetermined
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

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse) async {
        let id = response.notification.request.identifier
        await showNotificationReply(id)
    }

    private func showNotificationReply(_ id: String) {
        guard let first = saved.ready.first, saved.ready.contains(where: { $0.id == id }) else { return }
        if paused || path.last?.id != first.id { openQueue() }
    }

    private func enqueue(_ answer: Answer) async {
        guard !saved.seen.contains(answer.id) else { return }
        let wasEmpty = saved.ready.isEmpty
        saved.seen = Array((saved.seen + [answer.id]).suffix(120))
        saved.ready.append(answer)
        save()
        if wasEmpty {
            advancing = true
            playNextIfReady()
        }
        if !active {
            let center = UNUserNotificationCenter.current()
            let status = await center.notificationSettings().authorizationStatus
            guard status == .authorized || status == .provisional else { return }
            let content = UNMutableNotificationContent()
            content.title = "Walk"
            content.body = "A reply is ready in your queue."
            content.sound = .default
            try? await center.add(UNNotificationRequest(identifier: answer.id, content: content, trigger: nil))
        }
    }

    private func playNextIfReady() {
        guard active, advancing, !paused, !editing, !sending, let next = ready.first else { return }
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
