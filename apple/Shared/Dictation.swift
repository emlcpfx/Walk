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
            of: #"\b(send\s+reply|send\s+it)\b[\s.!?,;:"'”’…—–-]*$"#,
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
    case resume
    case repeatBack
    case faster
    case slower
    case readCode
    case fullAnswer
    case briefAnswer
    case clearDraft
    case abort

    init?(transcript: String, existingDraft: String = "") {
        let words = transcript.lowercased().split { !$0.isLetter && !$0.isNumber }
        switch words {
        case ["next"]:
            self = .next
        case ["stop"], ["ok", "stop"], ["okay", "stop"], ["o", "k", "stop"],
             ["stop", "talking"], ["stop", "please"], ["pause"]:
            self = .stop
        case ["resume"], ["keep", "going"], ["continue"]:
            self = .resume
        case ["repeat"], ["go", "back"], ["say", "that", "again"]:
            self = .repeatBack
        case ["faster"], ["speed", "up"]:
            self = .faster
        case ["slower"], ["slow", "down"]:
            self = .slower
        case ["read", "code"], ["read", "the", "code"]:
            self = .readCode
        case ["full", "answer"], ["give", "me", "the", "full", "answer"], ["read", "all", "of", "it"]:
            self = .fullAnswer
        case ["summarize"], ["brief"], ["tldr"], ["tl", "dr"]:
            self = .briefAnswer
        case ["scratch", "that"], ["clear"], ["start", "over"]:
            self = .clearDraft
        case ["abort"], ["cancel", "turn"], ["stop", "working"]:
            self = .abort
        default:
            guard let message = ReplyCommand.strip(from: transcript) else { return nil }
            let trimmedExisting = existingDraft.trimmingCharacters(in: .whitespacesAndNewlines)
            if message.isEmpty {
                guard !trimmedExisting.isEmpty else { return nil }
                self = .send(trimmedExisting)
            } else if trimmedExisting.isEmpty {
                self = .send(message)
            } else {
                self = .send(trimmedExisting + " " + message)
            }
        }
    }
}
