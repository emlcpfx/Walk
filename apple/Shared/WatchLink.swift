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

    func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) {
        #if os(iOS)
        if activationState == .activated {
            pushMacPairingIfAvailable()
        }
        #else
        if let data = session.receivedApplicationContext["macPairing"] as? Data {
            WatchDirectAPI.save(data)
        }
        #endif
    }

    #if os(iOS)
    func pushMacPairingIfAvailable() {
        guard WCSession.default.activationState == .activated,
              let pair = MacPairing.current,
              let data = try? JSONEncoder().encode(pair) else { return }
        try? WCSession.default.updateApplicationContext(["macPairing": data])
    }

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
        pushMacPairingIfAvailable()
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
    func session(_ session: WCSession, didReceiveApplicationContext applicationContext: [String: Any]) {
        if let data = applicationContext["macPairing"] as? Data {
            WatchDirectAPI.save(data)
        }
    }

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

    private func waitForReachablePhone() async -> Bool {
        for _ in 0..<10 {
            if WCSession.default.activationState == .activated && WCSession.default.isReachable {
                return true
            }
            do { try await Task.sleep(for: .milliseconds(250)) }
            catch { return false }
        }
        return WCSession.default.activationState == .activated && WCSession.default.isReachable
    }

    func dictation(_ packet: DictationPacket) async throws -> DictationUpdate {
        guard await waitForReachablePhone() else {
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
        // Prefer direct pinned-TLS Watch-to-Mac Wi-Fi when paired; fall back to iPhone relay if unreachable.
        if WatchDirectAPI.current != nil {
            switch packet["action"] {
            case "watchInbox":
                if let snapshot = try? await WatchDirectAPI.watchInbox(),
                   let data = try? JSONEncoder().encode(snapshot) {
                    return data
                }
            case "read":
                if let id = packet["id"], let offset = Int(packet["offset"] ?? "0"),
                   let page = try? await WatchDirectAPI.readPage(id: id, offset: offset),
                   let data = try? JSONEncoder().encode(page) {
                    return data
                }
            case "reply":
                if let messageID = packet["message_id"],
                   let sessionID = packet["session_id"],
                   let text = packet["text"],
                   let requestID = packet["request_id"],
                   (try? await WatchDirectAPI.sendReply(messageID: messageID, sessionID: sessionID, text: text, requestID: requestID)) != nil {
                    return Data("{\"status\":\"accepted\"}".utf8)
                }
            default:
                break
            }
        }
        guard await waitForReachablePhone() else {
            throw WalkError(message: "Couldn’t reach your Mac on Wi-Fi or the paired iPhone.")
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
