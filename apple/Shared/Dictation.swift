import Foundation

struct DictationPacket: Codable {
    enum Action: String, Codable { case start, audio, stop }
    let action: Action
    let session: UUID
    var audio: Data? = nil
}

struct DictationUpdate: Codable {
    var transcript = ""
    var finished = false
    var error: String? = nil
}

enum ReplyCommand {
    static func strip(from transcript: String) -> String? {
        guard let command = transcript.range(
            of: #"(?<!\S)send\s+reply[\s.!?,…]*$"#,
            options: [.regularExpression, .caseInsensitive]
        ) else { return nil }
        return transcript[..<command.lowerBound].trimmingCharacters(in: .whitespacesAndNewlines)
    }
}
