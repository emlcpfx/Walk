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
            of: #"\bsend\s+reply\b[\s.!?,;:"'”’…—–-]*$"#,
            options: [.regularExpression, .caseInsensitive]
        ) else { return nil }
        var body = transcript[..<command.lowerBound]
            .trimmingCharacters(in: .whitespacesAndNewlines)
        while let last = body.last, ",;:—–-".contains(last) {
            body.removeLast()
            body = body.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return body
    }
}

enum WatchVoiceCommand: Equatable {
    case send(String)
    case next
    case stop

    init?(transcript: String) {
        let words = transcript.lowercased().split { !$0.isLetter && !$0.isNumber }
        switch words {
        case ["next"]: self = .next
        case ["stop"], ["ok", "stop"], ["okay", "stop"], ["o", "k", "stop"],
             ["stop", "talking"], ["stop", "please"], ["pause"]:
            self = .stop
        default:
            guard let message = ReplyCommand.strip(from: transcript), !message.isEmpty else { return nil }
            self = .send(message)
        }
    }
}
