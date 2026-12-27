import Foundation
import Security

struct MacPairing: Codable {
    let url: URL
    let certificate: Data
    let password: String

    static let current: MacPairing? = {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: PhoneAPI.appIdentifier + ".mac",
            kSecAttrAccount as String: "walk"
        ]
        let file = FileManager.default.temporaryDirectory.appendingPathComponent("WalkPair.json")
        let decoder = JSONDecoder()
        if let data = try? Data(contentsOf: file) {
            defer { try? FileManager.default.removeItem(at: file) }
            if let pair = try? decoder.decode(Self.self, from: data),
               pair.url.scheme == "https", pair.url.host?.hasSuffix(".local") == true,
               !pair.password.isEmpty, !pair.certificate.isEmpty {
                var item = query
                item[kSecValueData as String] = data
                item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
                let status = SecItemAdd(item as CFDictionary, nil)
                if status == errSecSuccess || (status == errSecDuplicateItem &&
                    SecItemUpdate(query as CFDictionary, [kSecValueData as String: data] as CFDictionary) == errSecSuccess) {
                    UserDefaults.standard.set(true, forKey: "useMac")
                    return pair
                }
            }
        }
        var read = query
        read[kSecReturnData as String] = true
        var result: CFTypeRef?
        guard SecItemCopyMatching(read as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data else { return nil }
        return try? decoder.decode(Self.self, from: data)
    }()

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
