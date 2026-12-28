import Foundation

struct Answer: Codable, Hashable, Identifiable, Sendable {
    let id, session, body, title, date: String
    var project: String? = nil
    var provider: String? = nil
    var externalSessionID: String? = nil
    var listenedAt: Double? = nil
}

enum WalkProvider: String, CaseIterable, Identifiable, Sendable {
    case codex = "codex"
    case claude = "claude"
    case antigravity = "antigravity-desktop"

    var id: String { rawValue }

    var label: String {
        switch self {
        case .codex: "Codex"
        case .claude: "Claude"
        case .antigravity: "Antigravity"
        }
    }

    static func canonical(_ raw: String?) -> String? {
        guard let raw else { return nil }
        let value = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !value.isEmpty else { return nil }
        if value == "codex" { return WalkProvider.codex.rawValue }
        if value == "claude" || value == "claude code" { return WalkProvider.claude.rawValue }
        if value.hasPrefix("antigravity") { return WalkProvider.antigravity.rawValue }
        return value
    }

    static func displayName(_ raw: String?) -> String? {
        guard let canonical = canonical(raw) else { return nil }
        if let known = WalkProvider(rawValue: canonical) { return known.label }
        return canonical.capitalized
    }
}

struct Page: Codable, Sendable {
    let body: String
    let next: Int
}

struct WatchSpeechChunk: Codable, Sendable {
    let bytes: Data?
    let next: Int
}

struct WatchReplyUpdate: Codable, Sendable {
    let requestID: String
    let sessionID: String
    let desktop: String
    var answer: Answer? = nil
    var failed = false
    var error: String? = nil
}

struct WatchInboxSnapshot: Codable, Sendable {
    let desktop: String
    let answers: [Answer]
}

struct WalkError: LocalizedError, Sendable {
    let message: String
    var errorDescription: String? { message }
}
