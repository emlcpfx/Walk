import BackgroundTasks
import CryptoKit
import UIKit
import WatchConnectivity

@MainActor final class PhoneWatchReplies {
    static let shared = PhoneWatchReplies()
    static let taskID = PhoneAPI.appIdentifier + ".watch-replies"

    private struct Job: Codable {
        let update: WatchReplyUpdate
        let startingSequence: Int
        let digest: SHA256DigestText
        let expires: Date
    }

    private struct SHA256DigestText: Codable, Equatable {
        let value: String
        init(_ text: String) {
            let normalized = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
            value = Data(SHA256.hash(data: Data(normalized.utf8))).base64EncodedString()
        }
    }

    private struct Saved: Codable {
        var jobs: [Job] = []
        var completed: [WatchReplyUpdate] = []
        var desktop: String?
        var inboxIDs: [String]?
    }

    private static let key = "phoneWatchReplyDelivery"
    private var saved = UserDefaults.standard.data(forKey: key)
        .flatMap { try? JSONDecoder().decode(Saved.self, from: $0) } ?? Saved()
    private var loop: Task<Void, Never>?
    private var polling = false

    func watchInbox() async throws -> Data {
        let desktop = PhoneAPI.base
        let snapshot = try await inbox(desktop)
        if saved.desktop != snapshot.desktop, desktop == PhoneAPI.base {
            saved.desktop = snapshot.desktop
            saved.inboxIDs = snapshot.answers.map(\.id)
            save()
            schedule()
            resume()
        }
        if let head = snapshot.answers.first {
            Task { await WatchSpeechRelay.shared.prewarm(head.id) }
        }
        return try JSONEncoder().encode(snapshot)
    }

    func pollWhileForeground() async {
        let base = PhoneAPI.base
        if saved.desktop != base.absoluteString,
           let snapshot = try? await inbox(base),
           base == PhoneAPI.base {
            saved.desktop = snapshot.desktop
            saved.inboxIDs = snapshot.answers.map(\.id)
            save()
            schedule()
        }
        resume()
        while !Task.isCancelled {
            if saved.jobs.isEmpty && saved.desktop != nil { await poll() }
            do { try await Task.sleep(for: .seconds(4)) }
            catch { return }
        }
    }

    func submit(_ packet: [String: String]) async throws -> Data {
        let base = PhoneAPI.base
        guard packet["desktop"] == base.absoluteString else {
            throw WalkError(message: "The selected desktop changed. Refresh the Watch inbox.")
        }
        guard let session = packet["session_id"], UUID(uuidString: session) != nil,
              let requestID = packet["request_id"], UUID(uuidString: requestID) != nil,
              let text = packet["text"], !text.isEmpty else {
            throw WalkError(message: "Invalid Watch reply.")
        }
        let before = try await history(base, session)
        try Task.checkCancellation()
        let update = WatchReplyUpdate(requestID: requestID, sessionID: session, desktop: base.absoluteString)
        let reply = try await PhoneAPI.request(base.appendingPathComponent("api/wrist"), body: packet)
        if !saved.jobs.contains(where: { $0.update.requestID == requestID }) &&
            !saved.completed.contains(where: { $0.requestID == requestID }) {
            saved.jobs.append(Job(update: update, startingSequence: before.messages.map(\.seq).max() ?? 0,
                                  digest: SHA256DigestText(text), expires: Date().addingTimeInterval(1800)))
            save()
        }
        resume()
        return reply
    }

    func status(_ packet: [String: String]) throws -> Data {
        guard let id = packet["request_id"], let session = packet["session_id"],
              let desktop = packet["desktop"], desktop == PhoneAPI.base.absoluteString else {
            throw WalkError(message: "Refresh the Watch inbox and try again.")
        }
        let update = saved.completed.first(where: { $0.requestID == id && $0.desktop == desktop })
            ?? saved.jobs.first(where: { $0.update.requestID == id && $0.update.desktop == desktop })?.update
            ?? WatchReplyUpdate(requestID: id, sessionID: session, desktop: desktop, failed: true)
        resume()
        return try JSONEncoder().encode(update)
    }

    func resume() {
        guard !saved.jobs.isEmpty, loop == nil else { return }
        loop = Task {
            defer { loop = nil }
            await finishPendingReplies()
        }
    }

    private func finishPendingReplies() async {
        schedule()
        let background = UIApplication.shared.beginBackgroundTask(withName: "Watch reply delivery") { [weak self] in
            self?.loop?.cancel()
        }
        defer { if background != .invalid { UIApplication.shared.endBackgroundTask(background) } }
        while !saved.jobs.isEmpty && !Task.isCancelled {
            await poll()
            if !saved.jobs.isEmpty {
                do { try await Task.sleep(for: .seconds(3)) }
                catch { break }
            }
        }
    }

    func backgroundRefresh() async {
        await poll()
        schedule()
    }

    private func schedule() {
        let scheduler = BGTaskScheduler.shared
        scheduler.cancel(taskRequestWithIdentifier: Self.taskID)
        guard !saved.jobs.isEmpty || saved.desktop != nil else { return }
        let request = BGAppRefreshTaskRequest(identifier: Self.taskID)
        request.earliestBeginDate = Date().addingTimeInterval(30)
        try? scheduler.submit(request)
    }

    private func poll() async {
        guard !polling else { return }
        polling = true
        defer { polling = false }
        await relayNewAnswers()
        guard !Task.isCancelled else { return }
        for job in saved.jobs {
            guard !Task.isCancelled else { return }
            let update = job.update
            if job.expires < Date() {
                finish(job, failed: true)
                continue
            }
            guard let desktop = URL(string: update.desktop),
                  let page = try? await history(desktop, update.sessionID) else { continue }
            if page.failed_request_id == update.requestID {
                finish(job, failed: true, error: page.failed_error)
                continue
            }
            let messages = page.messages.sorted { $0.seq < $1.seq }
            guard let sent = messages.first(where: {
                $0.seq > job.startingSequence && $0.role == "user" && SHA256DigestText($0.markdown_text) == job.digest
            }), let answer = messages.first(where: { $0.seq > sent.seq && $0.role == "assistant" }) else { continue }
            finish(job, answer: Answer(id: answer.id, session: update.sessionID,
                                       body: String(answer.markdown_text.prefix(520)), title: "Walk reply", date: ""))
        }
    }

    private func inbox(_ desktop: URL) async throws -> WatchInboxSnapshot {
        let data = try await PhoneAPI.request(desktop.appendingPathComponent("api/wrist"))
        return try WatchInboxSnapshot(desktop: desktop.absoluteString,
                                      answers: JSONDecoder().decode([Answer].self, from: data))
    }

    private func relayNewAnswers() async {
        let session = WCSession.default
        let desktop = PhoneAPI.base
        guard session.activationState == .activated, session.isWatchAppInstalled,
              saved.desktop == desktop.absoluteString,
              let snapshot = try? await inbox(desktop),
              saved.desktop == snapshot.desktop, desktop == PhoneAPI.base else { return }
        let known = Set(saved.inboxIDs ?? [])
        let newAnswers = snapshot.answers.filter { !known.contains($0.id) }
        guard !newAnswers.isEmpty else { return }
        let update = WatchInboxSnapshot(desktop: snapshot.desktop, answers: newAnswers)
        guard let data = try? JSONEncoder().encode(update) else { return }
        let payload = ["walkInbox": data]
        session.transferUserInfo(payload)
        if session.isReachable {
            session.sendMessage(payload, replyHandler: nil, errorHandler: nil)
        }
        if let latest = newAnswers.first {
            Task { await WatchSpeechRelay.shared.prewarm(latest.id) }
        }
        saved.inboxIDs = Array(((saved.inboxIDs ?? []) + newAnswers.map(\.id)).suffix(120))
        save()
    }

    private func history(_ desktop: URL, _ session: String) async throws -> ConversationHistory.History {
        let url = desktop.appendingPathComponent("api/mobile/history").appendingPathComponent(session)
        return try JSONDecoder().decode(ConversationHistory.History.self, from: await PhoneAPI.request(url))
    }

    private func finish(_ job: Job, answer: Answer? = nil, failed: Bool = false, error: String? = nil) {
        var update = job.update
        update.answer = answer
        update.failed = failed
        update.error = error
        saved.jobs.removeAll { $0.update.requestID == update.requestID }
        saved.completed = Array((saved.completed + [update]).suffix(32))
        save()
        if let answer {
            Task { await WatchSpeechRelay.shared.prewarm(answer.id) }
        }
        let session = WCSession.default
        if session.activationState == .activated, let data = try? JSONEncoder().encode(update) {
            let payload = ["walkReply": data]
            session.transferUserInfo(payload)
            if session.isReachable {
                session.sendMessage(payload, replyHandler: nil, errorHandler: nil)
            }
        }
    }

    private func save() {
        if let data = try? JSONEncoder().encode(saved) { UserDefaults.standard.set(data, forKey: Self.key) }
    }
}
