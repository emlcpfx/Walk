import CryptoKit
import Foundation
import Security

struct MacPairing: Codable, Identifiable, Sendable {
    let url: URL
    let certificate: Data
    let password: String

    var id: String { url.absoluteString + "#" + fingerprint }

    var fingerprint: String {
        let digest = SHA256.hash(data: certificate)
        return digest.prefix(8).map { String(format: "%02X", $0) }.joined(separator: ":")
    }

    private static let lock = NSLock()
    private nonisolated(unsafe) static var cached: MacPairing?
    private nonisolated(unsafe) static var loadedFromKeychain = false

    private static var keychainQuery: [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: PhoneAPI.appIdentifier + ".mac",
            kSecAttrAccount as String: "walk"
        ]
    }

    static var current: MacPairing? {
        lock.lock()
        defer { lock.unlock() }
        if loadedFromKeychain { return cached }
        loadedFromKeychain = true
        cached = loadFromKeychain()
        // On first launch with no existing pairing, auto-import WalkPair.json so initial USB pairing works seamlessly.
        if cached == nil, let pending = consumePendingFile() {
            if saveToKeychain(pending) {
                UserDefaults.standard.set(true, forKey: "useMac")
                cached = pending
            }
        }
        return cached
    }

    /// Reads and removes any newly staged `tmp/WalkPair.json` so foreground confirmation can prompt before overwriting.
    static func consumePendingImport() -> MacPairing? {
        guard let pending = consumePendingFile() else { return nil }
        if current == nil {
            if acceptPendingImport(pending) { return nil }
        }
        return pending
    }

    @discardableResult
    static func acceptPendingImport(_ pair: MacPairing) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard saveToKeychain(pair) else { return false }
        UserDefaults.standard.set(true, forKey: "useMac")
        cached = pair
        loadedFromKeychain = true
        return true
    }

    private static func consumePendingFile() -> MacPairing? {
        let file = FileManager.default.temporaryDirectory.appendingPathComponent("WalkPair.json")
        guard let data = try? Data(contentsOf: file) else { return nil }
        defer { try? FileManager.default.removeItem(at: file) }
        guard let pair = try? JSONDecoder().decode(Self.self, from: data),
              pair.url.scheme == "https", pair.url.host?.hasSuffix(".local") == true,
              !pair.password.isEmpty, !pair.certificate.isEmpty else { return nil }
        return pair
    }

    private static func loadFromKeychain() -> MacPairing? {
        var read = keychainQuery
        read[kSecReturnData as String] = true
        var result: CFTypeRef?
        guard SecItemCopyMatching(read as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data else { return nil }
        return try? JSONDecoder().decode(Self.self, from: data)
    }

    private static func saveToKeychain(_ pair: MacPairing) -> Bool {
        guard let data = try? JSONEncoder().encode(pair) else { return false }
        var item = keychainQuery
        item[kSecValueData as String] = data
        item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status = SecItemAdd(item as CFDictionary, nil)
        return status == errSecSuccess || (status == errSecDuplicateItem &&
            SecItemUpdate(keychainQuery as CFDictionary, [kSecValueData as String: data] as CFDictionary) == errSecSuccess)
    }

    static let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 20
        config.timeoutIntervalForResource = 45
        return URLSession(configuration: config, delegate: MacTrust(), delegateQueue: nil)
    }()
}

final class MacTrust: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard let pair = MacPairing.current, challenge.protectionSpace.host.lowercased() == pair.url.host?.lowercased(),
              challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = challenge.protectionSpace.serverTrust,
              let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate], let leaf = chain.first,
              SecCertificateCopyData(leaf) as Data == pair.certificate,
              SecTrustSetAnchorCertificates(trust, [leaf] as CFArray) == errSecSuccess,
              SecTrustEvaluateWithError(trust, nil) else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }
}
