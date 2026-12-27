import Foundation

struct Answer: Codable, Hashable, Identifiable, Sendable {
    let id, session, body, title, date: String
    var project: String? = nil
    var provider: String? = nil
    var listenedAt: Double? = nil
}

struct Page: Decodable, Sendable {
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
