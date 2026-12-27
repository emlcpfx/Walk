import SwiftUI
import WatchConnectivity
import AVFoundation
#if os(watchOS)
import WatchKit
#endif

struct Answer: Codable, Hashable, Identifiable {
    let id, session, body, title, date: String
}
struct Page: Decodable { let body: String; let next: Int }
struct WatchSpeechChunk: Codable { let bytes: Data?; let next: Int }
struct WatchReplyUpdate: Codable {
    let requestID: String
    let sessionID: String
    let desktop: String
    var answer: Answer? = nil
    var failed = false
}
struct WatchInboxSnapshot: Codable { let desktop: String; let answers: [Answer] }
struct WalkError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

final class Link: NSObject, WCSessionDelegate {
    static let shared = Link()
    private override init() {
        super.init()
        if WCSession.isSupported() {
            WCSession.default.delegate = self
            WCSession.default.activate()
        }
    }
    func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) {}
    #if os(iOS)
    func sessionDidBecomeInactive(_ session: WCSession) {}
    func sessionDidDeactivate(_ session: WCSession) { session.activate() }
    func session(_ session: WCSession, didReceiveMessageData messageData: Data,
                 replyHandler: @escaping (Data) -> Void) {
        Task {
            let update = await PhoneDictation.shared.handle(messageData)
            replyHandler((try? JSONEncoder().encode(update)) ?? Data())
        }
    }
    func session(_ session: WCSession, didReceiveMessage message: [String: Any],
                 replyHandler: @escaping ([String: Any]) -> Void) {
        guard let packet = message as? [String:String] else {
            replyHandler(["error":"Invalid request"]); return
        }
        Task {
            do {
                let data = try await request(packet)
                replyHandler(["data": data])
            } catch { replyHandler(["error":error.localizedDescription]) }
        }
    }
    #endif

    #if os(watchOS)
    func session(_ session: WCSession, didReceiveUserInfo userInfo: [String: Any]) {
        if let data = userInfo["walkReply"] as? Data,
           let update = try? JSONDecoder().decode(WatchReplyUpdate.self, from: data) {
            Task { @MainActor in await WatchReplyQueue.shared.receive(update) }
        } else if let data = userInfo["walkInbox"] as? Data,
                  let snapshot = try? JSONDecoder().decode(WatchInboxSnapshot.self, from: data) {
            Task { @MainActor in await WatchReplyQueue.shared.receiveInbox(snapshot) }
        }
    }

    func dictation(_ packet: DictationPacket) async throws -> DictationUpdate {
        guard WCSession.default.activationState == .activated, WCSession.default.isReachable else {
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

    func request(_ packet: [String:String]) async throws -> Data {
        #if os(watchOS)
        guard WCSession.default.activationState == .activated, WCSession.default.isReachable else {
            throw WalkError(message:"Open Walk on the paired iPhone, then refresh.")
        }
        return try await withCheckedThrowingContinuation { continuation in
            WCSession.default.sendMessage(packet, replyHandler: { response in
                if let data = response["data"] as? Data { continuation.resume(returning:data) }
                else { continuation.resume(throwing:WalkError(message: response["error"] as? String ?? "iPhone unavailable")) }
            }, errorHandler: { continuation.resume(throwing:$0) })
        }
        #else
        return try await PhoneAPI.send(packet)
        #endif
    }
}

struct Inbox: View {
    @State private var answers: [Answer] = []
    @State private var status = ""
    @State private var loading = false
    var body: some View {
        List {
            if !status.isEmpty { Text(status).foregroundStyle(.secondary) }
            if answers.isEmpty && !loading && status.isEmpty { Text("No answers yet. Start a new conversation on iPhone.") }
            ForEach(answers) { answer in
                NavigationLink {
                    #if os(iOS)
                    ConversationHistory(session: answer.session, replyTo: answer, title: answer.title)
                    #else
                    Detail(answer: answer, queue: .shared)
                    #endif
                } label: {
                    VStack(alignment:.leading, spacing:4) {
                        Text(answer.title).font(.caption).foregroundStyle(.cyan)
                        Text(answer.body).lineLimit(3)
                        Text(String(answer.date.prefix(16))).font(.caption2).foregroundStyle(.secondary)
                    }
                }
            }
            Button("Refresh") { Task { await refresh() } }.disabled(loading)
        }
        .navigationTitle("Answers")
        .toolbar {
            ToolbarItem(placement:.confirmationAction) {
                Button { Task { await refresh() } } label: { Image(systemName:"arrow.clockwise") }
                .disabled(loading)
            }
        }
        .task { await refresh() }
    }
    @MainActor func refresh() async {
        loading=true; defer { loading=false }
        do {
            let data = try await Link.shared.request(["action":"inbox"])
            answers = try JSONDecoder().decode([Answer].self,from:data)
            status=""
        } catch { status=error.localizedDescription }
    }
}

#if os(iOS)
@MainActor final class AnswerSpeaker: NSObject, AVSpeechSynthesizerDelegate {
    private let voice = AVSpeechSynthesizer()
    private var current: AVSpeechUtterance?

    override init() {
        super.init()
        voice.usesApplicationAudioSession = true
        voice.delegate = self
    }

    func toggle(_ text: String) throws {
        if current != nil { stop(); return }
        let audio = AVAudioSession.sharedInstance()
        // Media playback uses the loudspeaker locally and honors selected
        // headphones, Bluetooth and AirPlay without forcing an output override.
        try audio.setCategory(.playback, mode: .spokenAudio)
        try audio.setActive(true)
        let utterance = AVSpeechUtterance(string: text)
        current = utterance
        voice.speak(utterance)
    }

    func stop() {
        guard let utterance = current else { return }
        voice.stopSpeaking(at: .immediate)
        finish(ObjectIdentifier(utterance))
    }

    private func finish(_ id: ObjectIdentifier) {
        guard current.map(ObjectIdentifier.init) == id else { return }
        current = nil
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        let id = ObjectIdentifier(utterance)
        Task { @MainActor in self.finish(id) }
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        let id = ObjectIdentifier(utterance)
        Task { @MainActor in self.finish(id) }
    }
}
#else
@MainActor @Observable final class WatchAnswerSpeaker: NSObject, AVAudioPlayerDelegate {
    private var load: Task<Void, Never>?
    private var player: AVAudioPlayer?
    var isPreparing: Bool { load != nil }
    private(set) var error: String?

    func toggle(_ answerID: String) {
        if load != nil || player != nil { stop(); return }
        play(answerID)
    }

    func play(_ answerID: String) {
        stop()
        error = nil
        load = Task {
            do {
                let data = try await Self.download(answerID)
                try Task.checkCancellation()
                load = nil
                let player = try AVAudioPlayer(data: data)
                player.delegate = self
                let session = AVAudioSession.sharedInstance()
                try session.setCategory(.playback, mode: .default, policy: .default)
                try session.setActive(true)
                self.player = player
                guard player.play() else {
                    stop()
                    throw WalkError(message: "Unable to play the speech audio.")
                }
            } catch {
                guard !Task.isCancelled else { return }
                load = nil
                self.error = error.localizedDescription
            }
        }
    }

    func stop() {
        load?.cancel()
        load = nil
        guard let player else { return }
        self.player = nil
        player.stop()
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        let id = ObjectIdentifier(player)
        Task { @MainActor in
            guard self.player.map(ObjectIdentifier.init) == id else { return }
            self.stop()
            if !flag { self.error = "Speech audio stopped before it finished." }
        }
    }

    private static func download(_ id: String) async throws -> Data {
        let token = UUID().uuidString
        let deadline = ContinuousClock.now + .seconds(150)
        var audio = Data()
        var offset = 0
        while ContinuousClock.now < deadline {
            try Task.checkCancellation()
            let data = try await Link.shared.request([
                "action": "speech", "id": id, "token": token, "offset": String(offset)
            ])
            let chunk = try JSONDecoder().decode(WatchSpeechChunk.self, from: data)
            guard let bytes = chunk.bytes else {
                try await Task.sleep(for: .seconds(1))
                continue
            }
            guard !bytes.isEmpty, audio.count + bytes.count <= 10_000_000,
                  chunk.next == 0 || chunk.next == offset + bytes.count else {
                throw WalkError(message: "Invalid speech audio.")
            }
            audio.append(bytes)
            if chunk.next == 0 { return audio }
            offset = chunk.next
        }
        throw WalkError(message: "Kokoro took too long to prepare the audio.")
    }
}
#endif

#if os(watchOS)
struct Detail: View {
    let answer: Answer
    let queue: WatchReplyQueue
    @State private var fullAnswer: String?
    @State private var draft = ""
    @State private var status = ""
    @State private var sending = false
    @State private var requestID = UUID().uuidString
    @State private var showingTranscript = false
    @State private var dictation = LiveWatchDictation()
    @State private var typing = false
    @State private var systemDictation = false
    @Environment(\.scenePhase) private var scenePhase
    private var speaker: WatchAnswerSpeaker { queue.speaker }
    var body: some View {
        ScrollView {
            VStack(alignment:.leading, spacing:10) {
                Text(answer.title).foregroundStyle(.cyan)
                if dictation.isListening {
                    Button("Stop listening", systemImage: "stop.circle", action: dictation.stop)
                    if !dictation.isRecording {
                        ProgressView("Starting dictation…")
                    } else {
                        Text(dictation.transcript.isEmpty ? "Say a reply, then “send reply”. Or say “next” or “stop”." : dictation.transcript)
                            .font(.caption)
                    }
                } else {
                    if let error = dictation.error {
                        Text(error).font(.caption)
                            .accessibilityAddTraits(.updatesFrequently)
                    }
                    Button("Dictate reply", systemImage: "mic", action: startLiveReply)
                        .disabled(sending)
                    Button("System dictation", action: dictateReply)
                        .font(.caption)
                        .disabled(sending)
                    Button(typing ? "Hide text entry" : "Type or edit reply", systemImage: "keyboard") {
                        typing.toggle()
                    }.font(.caption)
                    if typing {
                        TextField("Reply", text: $draft)
                            .disabled(sending)
                    }
                    if !draft.isEmpty {
                        if !typing { Text(draft).font(.caption) }
                        Button("Send reply") { Task { await send() } }
                            .disabled(sending || queue.isWaiting(in: answer.session)
                                      || draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    }
                }
                if !status.isEmpty { Text(status).font(.caption) }
                if queue.isWaiting(in: answer.session) { ProgressView("Waiting for a reply…") }
                if queue.ready.count > 1 {
                    Text("\(queue.ready.count - 1) more in Queue").font(.caption).foregroundStyle(.secondary)
                }
                if queue.ready.first?.id == answer.id {
                    Button("Next in Queue") { queue.advance(after: answer) }.font(.caption)
                }
                if let error = speaker.error { Text(error).font(.caption) }
                Button(speaker.isPreparing ? "Cancel audio" : "Listen / Stop", systemImage: "speaker.wave.2") {
                    speaker.toggle(answer.id)
                }
                    .disabled(fullAnswer?.isEmpty != false || dictation.isListening)
                if fullAnswer == nil && status.isEmpty { ProgressView("Loading full answer…") }
                Button(showingTranscript ? "Hide transcript" : "Read transcript", systemImage: "text.alignleft") {
                    showingTranscript.toggle()
                }.font(.caption)
                if showingTranscript {
                    Text(fullAnswer ?? answer.body).frame(maxWidth:.infinity,alignment:.leading)
                }
            }.padding(.horizontal,6)
        }.onDisappear {
            dictation.interrupt()
            queue.setEditing(false)
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .background { dictation.interrupt() }
        }
        .onChange(of: dictation.isListening) { _, listening in
            if !listening && !dictation.transcript.isEmpty { draft = dictation.transcript }
        }
        .onChange(of: dictation.isListening || typing || systemDictation || !draft.isEmpty) { _, active in
            queue.setEditing(active)
        }
        .task(id: answer.id) { queue.playOpenedAnswer(answer) }
        .task {
            do {
                var offset = 0
                var full = ""
                repeat {
                    let data = try await Link.shared.request([
                        "action": "read", "id": answer.id, "session": answer.session, "offset": String(offset)
                    ])
                    let page = try JSONDecoder().decode(Page.self,from:data)
                    guard page.next == 0 || page.next > offset else {
                        throw WalkError(message:"Invalid page position.")
                    }
                    full += page.body; offset=page.next
                } while offset > 0 && !Task.isCancelled
                guard !Task.isCancelled else { return }
                fullAnswer = full
            } catch { status="Preview only. " + error.localizedDescription }
        }
    }

    @MainActor private func startLiveReply() {
        speaker.stop()
        status = ""
        dictation.start(onCommand: handle)
    }

    @MainActor private func dictateReply() {
        guard let controller = WKApplication.shared().visibleInterfaceController else {
            status = "Dictation is unavailable. Try again."
            return
        }
        speaker.stop()
        systemDictation = true
        controller.presentTextInputController(withSuggestions: nil, allowedInputMode: .plain) { results in
            systemDictation = false
            guard let text = results?.first as? String else { return }
            acceptDictation(text)
        }
    }

    @MainActor private func acceptDictation(_ text: String) {
        let transcript = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !transcript.isEmpty else { return }
        if let command = WatchVoiceCommand(transcript: transcript) {
            handle(command)
            return
        }
        if ReplyCommand.strip(from: transcript) != nil {
            status = "Dictate a message before saying “send reply”."
            return
        }
        draft = transcript
    }

    @MainActor private func handle(_ command: WatchVoiceCommand) {
        switch command {
        case .send(let message):
            draft = message
            if queue.isWaiting(in: answer.session) {
                status = "Your previous reply is still being processed. This draft is saved here."
                return
            }
            Task { await send() }
        case .next:
            draft = ""
            typing = false
            queue.advance(after: answer)
            queue.setEditing(false)
            status = queue.ready.isEmpty ? "No more replies in Queue." : ""
        case .stop:
            queue.pausePlayback()
            status = "Playback paused."
        }
    }

    @MainActor func send() async {
        guard !sending, !queue.isWaiting(in: answer.session),
              !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        sending=true; defer { sending=false }
        let pending = WatchReplyUpdate(requestID: requestID, sessionID: answer.session, desktop: queue.desktop)
        queue.setSending(true)
        defer { queue.setSending(false) }
        do {
            _ = try await Link.shared.request(["action":"reply","message_id":answer.id,"session_id":answer.session,
                                                "text":draft,"request_id":requestID,"watch_delivery":"1",
                                                "desktop":queue.desktop])
            status = ""
            queue.accepted(pending, after: answer)
            draft = ""
            typing = false
            queue.setEditing(false)
            requestID = UUID().uuidString
        } catch { status=error.localizedDescription + " Check history before retrying." }
    }
}
#endif
