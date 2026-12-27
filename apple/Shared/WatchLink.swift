import Foundation
import WatchConnectivity

final class Link: NSObject, WCSessionDelegate, @unchecked Sendable {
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
        nonisolated(unsafe) let handler = replyHandler
        Task {
            await MainActor.run { WatchPresence.shared.noteActivity(active: true) }
            let update = await PhoneDictation.shared.handle(messageData)
            handler((try? JSONEncoder().encode(update)) ?? Data())
        }
    }

    func session(_ session: WCSession, didReceiveMessage message: [String: Any],
                 replyHandler: @escaping ([String: Any]) -> Void) {
        nonisolated(unsafe) let handler = replyHandler
        guard let packet = message as? [String: String] else {
            handler(["error": "Invalid request"])
            return
        }
        let action = packet["action"]
        if action == "watchDiagnostic" {
            let detail = String((packet["detail"] ?? "").prefix(240))
            UserDefaults.standard.set(detail, forKey: "lastWatchSpeechDiagnostic")
            handler(["data": Data("{}".utf8)])
            return
        }
        if action == "watchPresence" {
            let active = packet["active"] != "0"
            Task { @MainActor in WatchPresence.shared.noteActivity(active: active) }
            handler(["data": Data("{}".utf8)])
            return
        }
        if action == "watchInbox" || action == "watchReplyStatus" || action == "speech"
            || (action == "reply" && packet["watch_delivery"] == "1") {
            Task { @MainActor in WatchPresence.shared.noteActivity(active: true) }
        }
        Task {
            do {
                let data = try await request(packet)
                handler(["data": data])
            } catch {
                let nsError = error as NSError
                UserDefaults.standard.set(
                    "iOS \(action ?? "?"): \(nsError.domain) \(nsError.code) \(error.localizedDescription)",
                    forKey: "lastWatchSpeechDiagnostic"
                )
                handler(["error": error.localizedDescription])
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

    func request(_ packet: [String: String]) async throws -> Data {
        #if os(watchOS)
        guard WCSession.default.activationState == .activated, WCSession.default.isReachable else {
            throw WalkError(message: "Open Walk on the paired iPhone, then refresh.")
        }
        return try await withCheckedThrowingContinuation { continuation in
            WCSession.default.sendMessage(packet, replyHandler: { response in
                if let data = response["data"] as? Data { continuation.resume(returning: data) }
                else { continuation.resume(throwing: WalkError(message: response["error"] as? String ?? "iPhone unavailable")) }
            }, errorHandler: { continuation.resume(throwing: $0) })
        }
        #else
        return try await PhoneAPI.send(packet)
        #endif
    }
}
