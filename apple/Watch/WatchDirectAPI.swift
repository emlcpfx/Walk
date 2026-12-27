import Foundation
import Security

struct WatchMacCredential: Codable, Sendable {
    let url: URL
    let certificate: Data
    let password: String
}

enum WatchDirectAPI {
    private static let lock = NSLock()
    private nonisolated(unsafe) static var cached: WatchMacCredential?
    private nonisolated(unsafe) static var loadedFromKeychain = false

    private static var keychainQuery: [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: (Bundle.main.bundleIdentifier ?? "org.walkbridge.app.watchkitapp") + ".mac",
            kSecAttrAccount as String: "walk"
        ]
    }

    static var current: WatchMacCredential? {
        lock.lock()
        defer { lock.unlock() }
        if loadedFromKeychain { return cached }
        loadedFromKeychain = true
        cached = loadFromKeychain()
        return cached
    }

    @discardableResult
    static func save(_ data: Data) -> Bool {
        guard let credential = try? JSONDecoder().decode(WatchMacCredential.self, from: data),
              credential.url.scheme?.lowercased() == "https",
              credential.url.host?.lowercased().hasSuffix(".local") == true,
              !credential.password.isEmpty,
              !credential.certificate.isEmpty else {
            return false
        }
        lock.lock()
        defer { lock.unlock() }
        var item = keychainQuery
        item[kSecValueData as String] = data
        item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status = SecItemAdd(item as CFDictionary, nil)
        let ok = status == errSecSuccess || (
            status == errSecDuplicateItem &&
            SecItemUpdate(keychainQuery as CFDictionary, [kSecValueData as String: data] as CFDictionary) == errSecSuccess
        )
        if ok {
            cached = credential
            loadedFromKeychain = true
        }
        return ok
    }

    private static func loadFromKeychain() -> WatchMacCredential? {
        var read = keychainQuery
        read[kSecReturnData as String] = true
        var result: CFTypeRef?
        guard SecItemCopyMatching(read as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data else { return nil }
        return try? JSONDecoder().decode(WatchMacCredential.self, from: data)
    }

    static let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 6
        config.timeoutIntervalForResource = 35
        return URLSession(configuration: config, delegate: WatchMacTrust(), delegateQueue: nil)
    }()

    static func request(
        _ path: String,
        query: [URLQueryItem] = [],
        body: [String: String]? = nil,
        timeout: TimeInterval = 6
    ) async throws -> Data {
        guard let credential = current else {
            throw WalkError(message: "Watch is not paired with your Mac yet.")
        }
        guard var components = URLComponents(
            url: credential.url.appendingPathComponent(path.trimmingCharacters(in: CharacterSet(charactersIn: "/"))),
            resolvingAgainstBaseURL: false
        ) else {
            throw WalkError(message: "Invalid bridge URL.")
        }
        if !query.isEmpty {
            components.queryItems = query
        }
        guard let url = components.url else {
            throw WalkError(message: "Invalid bridge URL.")
        }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: timeout)
        request.setValue("Basic " + Data(("walk:" + credential.password).utf8).base64EncodedString(),
                         forHTTPHeaderField: "Authorization")
        if let body {
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONEncoder().encode(body)
        }
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse, (200...299).contains(http.statusCode) else {
            let detail = (try? JSONSerialization.jsonObject(with: data) as? [String: String])?["detail"]
            throw WalkError(message: detail ?? "Mac bridge unavailable.")
        }
        return data
    }

    static func watchInbox() async throws -> WatchInboxSnapshot {
        guard let credential = current else {
            throw WalkError(message: "Watch is not paired with your Mac yet.")
        }
        let data = try await request("api/wrist", timeout: 6)
        let answers = try JSONDecoder().decode([Answer].self, from: data)
        return WatchInboxSnapshot(desktop: credential.url.absoluteString, answers: answers)
    }

    static func readPage(id: String, offset: Int) async throws -> Page {
        guard UUID(uuidString: id) != nil, offset >= 0 else {
            throw WalkError(message: "Invalid answer ID.")
        }
        let data = try await request("api/wrist/\(id)", query: [URLQueryItem(name: "offset", value: String(offset))], timeout: 8)
        return try JSONDecoder().decode(Page.self, from: data)
    }

    static func fullAnswerText(_ id: String) async throws -> String {
        var text = ""
        var offset = 0
        repeat {
            try Task.checkCancellation()
            let page = try await readPage(id: id, offset: offset)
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

    static func kokoroAudio(id: String) async throws -> Data {
        let text = try await fullAnswerText(id)
        let audio = try await request("api/wrist/speech", body: ["text": text], timeout: 35)
        guard !audio.isEmpty, audio.count <= 10_000_000 else {
            throw WalkError(message: "Invalid speech audio.")
        }
        return audio
    }

    static func sendReply(messageID: String, sessionID: String, text: String, requestID: String) async throws {
        _ = try await request(
            "api/wrist",
            body: [
                "message_id": messageID,
                "session_id": sessionID,
                "text": text,
                "request_id": requestID
            ],
            timeout: 10
        )
    }
}

private final class WatchMacTrust: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard let credential = WatchDirectAPI.current,
              challenge.protectionSpace.host.lowercased() == credential.url.host?.lowercased(),
              challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = challenge.protectionSpace.serverTrust,
              let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate],
              let leaf = chain.first,
              SecCertificateCopyData(leaf) as Data == credential.certificate,
              SecTrustSetAnchorCertificates(trust, [leaf] as CFArray) == errSecSuccess,
              SecTrustEvaluateWithError(trust, nil) else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }
}
