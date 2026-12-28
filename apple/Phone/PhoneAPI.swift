import Foundation
import Security

enum PhoneAPI {
    static let bridgeAddressPreference = "windowsBridgeAddress"
    static let appIdentifier = Bundle.main.bundleIdentifier ?? "org.walkbridge.app"
    private static let desktopSession: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 20
        config.timeoutIntervalForResource = 45
        return URLSession(configuration: config, delegate: NoBridgeRedirects(), delegateQueue: nil)
    }()

    static var base: URL {
        if let pair = MacPairing.current, UserDefaults.standard.bool(forKey: "useMac") { return pair.url }
        return windows
    }

    static var windows: URL { configuredWindows ?? URL(string: "https://walk.invalid")! }

    static var configuredWindows: URL? {
        bridgeURL(UserDefaults.standard.string(forKey: bridgeAddressPreference) ?? "")
    }

    static var hasWindowsPassword: Bool {
        guard let desktop = configuredWindows else { return false }
        return SecItemCopyMatching(key(for: desktop) as CFDictionary, nil) == errSecSuccess
    }

    static func bridgeURL(_ input: String) -> URL? {
        guard var origin = URLComponents(string: input.trimmingCharacters(in: .whitespacesAndNewlines)),
              origin.scheme?.lowercased() == "https", let host = origin.host, !host.isEmpty,
              origin.port.map({ (1...65535).contains($0) }) ?? true,
              origin.user == nil, origin.password == nil, origin.query == nil, origin.fragment == nil,
              origin.path.isEmpty || origin.path == "/" else { return nil }
        origin.scheme = "https"
        origin.host = host.lowercased()
        origin.path = ""
        if origin.port == 443 { origin.port = nil }
        return origin.url
    }

    private static func key(for desktop: URL) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: appIdentifier,
         kSecAttrAccount as String: desktop.absoluteString]
    }

    static func save(_ password: String) -> Bool {
        guard let desktop = configuredWindows else { return false }
        let key = key(for: desktop)
        var q = key
        q[kSecValueData as String] = Data(password.utf8)
        q[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status = SecItemAdd(q as CFDictionary, nil)
        if status == errSecDuplicateItem {
            return SecItemUpdate(key as CFDictionary, [kSecValueData as String: Data(password.utf8)] as CFDictionary) == errSecSuccess
        }
        return status == errSecSuccess
    }

    static func send(_ packet: [String: String]) async throws -> Data {
        switch packet["action"] {
        case "speech":
            return try await WatchSpeechRelay.shared.chunk(packet)
        case "watchInbox":
            return try await PhoneWatchReplies.shared.watchInbox()
        case "watchReplyStatus":
            return try await PhoneWatchReplies.shared.status(packet)
        case "reply" where packet["watch_delivery"] == "1":
            return try await PhoneWatchReplies.shared.submit(packet)
        case "siriAsk":
            let answer = try await SiriWalk.ask(packet["text"] ?? "")
            return try JSONEncoder().encode(answer)
        case "siriRead":
            let answer = try await SiriWalk.read()
            return try JSONEncoder().encode(answer)
        case "inbox", "read", "reply":
            break
        default:
            throw WalkError(message: "Unsupported Walk action.")
        }
        let desktop = base
        var url = desktop.appendingPathComponent("api/wrist")
        if packet["action"] == "read", let id = packet["id"], UUID(uuidString: id) != nil {
            url = url.appendingPathComponent(id).appending(queryItems: [.init(name: "offset", value: packet["offset"])])
        }
        let data = try await request(url, body: packet["action"] == "reply" ? packet : nil)
        if packet["action"] == "read", packet["offset"] == "0", let session = packet["session"], base == desktop {
            SiriConversation.remember(session, on: desktop)
        }
        return data
    }

    static func speechBridge(for desktop: URL) -> URL {
        desktop
    }

    static func fullAnswerText(_ id: String, on desktop: URL) async throws -> String {
        let answer = desktop.appendingPathComponent("api/wrist").appendingPathComponent(id)
        var text = ""
        var offset = 0
        repeat {
            try Task.checkCancellation()
            let url = answer.appending(queryItems: [.init(name: "offset", value: String(offset))])
            let page = try JSONDecoder().decode(Page.self, from: await request(url))
            guard page.next == 0 || page.next > offset else {
                throw WalkError(message: "Invalid answer position.")
            }
            text += page.body
            guard text.unicodeScalars.count <= 32_000 else {
                throw WalkError(message: "This answer is too long for Kokoro playback.")
            }
            offset = page.next
        } while offset > 0
        return text
    }

    static func kokoroAudio(_ text: String, on bridge: URL) async throws -> Data {
        guard text.unicodeScalars.count <= 32_000 else {
            throw WalkError(message: "This answer is too long for Kokoro playback.")
        }
        let endpoint = bridge.appendingPathComponent("api/wrist/speech")
        let audio = try await request(endpoint, body: ["text": text], timeout: 40)
        guard !audio.isEmpty, audio.count <= 10_000_000 else {
            throw WalkError(message: "Invalid speech audio.")
        }
        return audio
    }

    struct DesktopThread: Decodable, Hashable, Identifiable, Sendable {
        let id, title, project: String
        let updated: TimeInterval
        var provider: String = ""

        enum CodingKeys: String, CodingKey {
            case id, title, project, updated
        }
    }

    struct OpenedConversation: Decodable, Hashable, Sendable {
        let session, thread: String
        let title: String?
        var provider: String? = nil

        enum CodingKeys: String, CodingKey {
            case session, thread, title
        }
    }

    static func desktopThreads(provider: String, on desktop: URL = base) async throws -> [DesktopThread] {
        let url = desktop.appendingPathComponent("api/desktop/\(provider)")
        let data = try await request(url, timeout: 60)
        var rows = try JSONDecoder().decode([DesktopThread].self, from: data)
        for index in rows.indices {
            rows[index].provider = provider
        }
        return rows
    }

    static func openDesktopThread(provider: String, id: String, on desktop: URL = base) async throws -> OpenedConversation {
        let url = desktop.appendingPathComponent("api/desktop/\(provider)").appendingPathComponent(id)
        let data = try await request(url, timeout: 60)
        var opened = try JSONDecoder().decode(OpenedConversation.self, from: data)
        opened.provider = provider
        return opened
    }

    struct MobileInboxResponse: Decodable {
        struct FlexibleTimestamp: Decodable {
            let raw: String
            let epoch: Double?

            init(from decoder: Decoder) throws {
                let container = try decoder.singleValueContainer()
                if let number = try? container.decode(Double.self) {
                    self.raw = String(Int(number))
                    self.epoch = number
                } else if let text = try? container.decode(String.self) {
                    self.raw = text
                    self.epoch = Self.parseEpoch(text)
                } else {
                    self.raw = ""
                    self.epoch = nil
                }
            }

            static func parseEpoch(_ text: String) -> Double? {
                let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
                if let number = Double(trimmed) { return number }
                let isoFrac = ISO8601DateFormatter()
                isoFrac.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
                if let date = isoFrac.date(from: trimmed) { return date.timeIntervalSince1970 }
                let iso = ISO8601DateFormatter()
                iso.formatOptions = [.withInternetDateTime]
                if let date = iso.date(from: trimmed) { return date.timeIntervalSince1970 }
                return nil
            }
        }

        struct Row: Decodable {
            let id: String
            let session_id: String
            let body: String
            let created_at: FlexibleTimestamp
            let title: String
            let project: String?
            let provider: String?
            let external_session_id: String?
            let listened_at: FlexibleTimestamp?
        }
        let answers: [Row]
    }

    static func mobileInbox(on desktop: URL = base) async throws -> [Answer] {
        let url = desktop.appendingPathComponent("api/mobile/inbox")
        let data = try await request(url)
        let decoded = try JSONDecoder().decode(MobileInboxResponse.self, from: data)
        return decoded.answers.map {
            Answer(
                id: $0.id,
                session: $0.session_id,
                body: $0.body,
                title: $0.title,
                date: $0.created_at.raw,
                project: $0.project,
                provider: $0.provider,
                externalSessionID: $0.external_session_id,
                listenedAt: $0.listened_at?.epoch
            )
        }
    }

    struct PlaybackSegmentResponse: Decodable {
        let segment_index: Int
        let total_segments: Int
        let audio_url: String?
        let text: String?
    }

    static func playbackSegment(
        messageID: String,
        index: Int,
        mode: String,
        readCode: Bool = false,
        on bridge: URL
    ) async throws -> (audio: Data, totalSegments: Int) {
        var components = URLComponents(
            url: bridge.appendingPathComponent("api/playback/\(messageID)/segments/\(index)"),
            resolvingAgainstBaseURL: false
        )!
        var items = [URLQueryItem(name: "mode", value: mode)]
        if readCode { items.append(URLQueryItem(name: "read_code", value: "true")) }
        components.queryItems = items
        guard let url = components.url else { throw WalkError(message: "Invalid playback URL.") }
        let metaData = try await request(url, timeout: 35)
        let meta = try JSONDecoder().decode(PlaybackSegmentResponse.self, from: metaData)
        guard let audioPath = meta.audio_url, !audioPath.isEmpty else {
            throw WalkError(message: "Playback audio unavailable.")
        }
        let audioURL = bridge.appendingPathComponent(audioPath.trimmingCharacters(in: CharacterSet(charactersIn: "/")))
        let audio = try await request(audioURL, timeout: 30)
        guard !audio.isEmpty, audio.count <= 10_000_000 else {
            throw WalkError(message: "Invalid speech audio.")
        }
        return (audio, meta.total_segments)
    }

    static func interruptSession(_ sessionID: String, on desktop: URL) async throws {
        let url = desktop.appendingPathComponent("api/direct/sessions/\(sessionID)/interrupt")
        _ = try await request(url, body: [:], timeout: 10)
    }

    static func request(_ url: URL, body: [String: String]? = nil, timeout: TimeInterval = 15) async throws -> Data {
        if let mac = MacPairing.current, url.host == mac.url.host, url.port == mac.url.port, url.scheme == "https" {
            return try await perform(url, body, timeout, mac.password, MacPairing.session)
        }
        guard let desktop = configuredWindows else {
            throw WalkError(message: "Set your desktop bridge address in Walk.")
        }
        guard url.host == desktop.host, url.port == desktop.port, url.scheme == desktop.scheme,
              url.user == nil, url.password == nil else {
            throw WalkError(message: "Unknown Walk host.")
        }
        var q = key(for: desktop)
        q[kSecReturnData as String] = true
        var saved: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &saved) == errSecSuccess,
              let raw = saved as? Data, let password = String(data: raw, encoding: .utf8) else {
            throw WalkError(message: "Save your Walk password on iPhone.")
        }
        return try await perform(url, body, timeout, password, desktopSession)
    }

    private static func isTransientTransportError(_ error: Error, attempt: Int) -> Bool {
        let nsError = error as NSError
        if nsError.domain == NSURLErrorDomain {
            switch nsError.code {
            case NSURLErrorResourceUnavailable,
                 NSURLErrorNetworkConnectionLost,
                 NSURLErrorCannotConnectToHost,
                 NSURLErrorCannotFindHost,
                 NSURLErrorNotConnectedToInternet,
                 NSURLErrorDNSLookupFailed:
                return true
            case NSURLErrorTimedOut:
                return attempt == 0
            default:
                return false
            }
        }
        if nsError.domain == NSPOSIXErrorDomain {
            return [35, 53, 54, 57, 60].contains(nsError.code)
        }
        return false
    }

    static func perform(_ url: URL, _ body: [String: String]?, _ timeout: TimeInterval,
                        _ password: String, _ session: URLSession) async throws -> Data {
        var r = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: timeout)
        r.setValue("Basic " + Data(("walk:" + password).utf8).base64EncodedString(), forHTTPHeaderField: "Authorization")
        if let body {
            r.httpMethod = "POST"
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
            r.httpBody = try JSONEncoder().encode(body)
        }
        let canRetry = body == nil || url.path == "/api/wrist/speech" || body?["request_id"] != nil
        let maxAttempts = canRetry ? 3 : 1
        let delays: [Duration] = [.milliseconds(250), .milliseconds(600)]
        var data: Data?
        var response: URLResponse?
        for attempt in 0..<maxAttempts {
            try Task.checkCancellation()
            do {
                let result = try await session.data(for: r)
                data = result.0
                response = result.1
                break
            } catch {
                guard !Task.isCancelled else { throw error }
                if attempt + 1 < maxAttempts && isTransientTransportError(error, attempt: attempt) {
                    try await Task.sleep(for: delays[min(attempt, delays.count - 1)])
                    continue
                }
                let nsError = error as NSError
                if nsError.domain == NSURLErrorDomain,
                   [NSURLErrorResourceUnavailable, NSURLErrorCannotConnectToHost, NSURLErrorCannotFindHost].contains(nsError.code) {
                    throw WalkError(message: "Couldn’t reach your Walk bridge on Wi-Fi. Check that your Mac is awake.")
                }
                throw error
            }
        }
        guard let data, let response else {
            throw WalkError(message: "Couldn’t reach your Walk bridge on Wi-Fi. Check that your Mac is awake.")
        }
        guard let http = response as? HTTPURLResponse, (200...299).contains(http.statusCode) else {
            if (response as? HTTPURLResponse)?.statusCode == 404 && url.path.hasPrefix("/api/desktop/") {
                throw WalkError(message: "Desktop conversations unavailable. Update the bridge or refresh the list.")
            }
            if (response as? HTTPURLResponse)?.statusCode == 404 && url.path == "/api/wrist/speech" {
                throw WalkError(message: "Update your Walk bridge for Kokoro playback.")
            }
            if (response as? HTTPURLResponse)?.statusCode == 401 {
                throw WalkError(message: "Incorrect password. Tap the key to update it.")
            }
            let detail = (try? JSONSerialization.jsonObject(with: data) as? [String: String])?["detail"]
            throw WalkError(message: detail ?? "Check Tailscale and your Walk password.")
        }
        return data
    }
}

private final class NoBridgeRedirects: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}
