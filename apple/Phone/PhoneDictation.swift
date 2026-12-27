import AVFoundation
import OSLog
import Speech
import UIKit

@MainActor final class PhoneDictation {
    static let shared = PhoneDictation()
    private static let log = Logger(subsystem: PhoneAPI.appIdentifier, category: "WatchDictation")
    private var session: UUID?
    private var startingSession: UUID?
    private var recognizer: SFSpeechRecognizer?
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var recognition: SFSpeechRecognitionTask?
    private var expiry: Task<Void, Never>?
    private var backgroundTask: UIBackgroundTaskIdentifier = .invalid
    private var update = DictationUpdate()
    private let format = AVAudioFormat(
        standardFormatWithSampleRate: 16_000, channels: 1
    )!

    static var needsPermission: Bool { SFSpeechRecognizer.authorizationStatus() != .authorized }

    static func requestPermission() async -> Bool {
        let status = await withCheckedContinuation { continuation in
            SFSpeechRecognizer.requestAuthorization { continuation.resume(returning: $0) }
        }
        return status == .authorized
    }

    func handle(_ data: Data) async -> DictationUpdate {
        do {
            let packet = try JSONDecoder().decode(DictationPacket.self, from: data)
            switch packet.action {
            case .start:
                startingSession = packet.session
                defer { if startingSession == packet.session { startingSession = nil } }
                try await start(packet.session)
            case .audio:
                guard session == packet.session else {
                    throw WalkError(message: "Dictation ended. Tap Dictate reply to start again.")
                }
                if !update.finished, let audio = packet.audio {
                    try append(audio)
                }
            case .stop:
                if startingSession == packet.session { startingSession = nil }
                guard session == packet.session else {
                    return DictationUpdate(finished: true)
                }
                request?.endAudio()
                if !update.finished {
                    try? await Task.sleep(for: .milliseconds(180))
                }
                let finalUpdate = DictationUpdate(
                    transcript: update.transcript,
                    finished: true,
                    error: update.error
                )
                stop()
                return finalUpdate
            }
            return update
        } catch {
            let failure = error as NSError
            Self.log.error("Dictation request failed: \(failure.domain, privacy: .public) \(failure.code)")
            return DictationUpdate(finished: true, error: error.localizedDescription)
        }
    }

    private func start(_ id: UUID) async throws {
        var authorized = !Self.needsPermission
        if SFSpeechRecognizer.authorizationStatus() == .notDetermined {
            guard UIApplication.shared.applicationState == .active else {
                throw WalkError(message: "On iPhone, open Walk and tap Enable Watch dictation.")
            }
            authorized = await Self.requestPermission()
        }
        guard startingSession == id else { throw CancellationError() }
        guard authorized else {
            throw WalkError(message: "Allow Speech Recognition for Walk in iPhone Settings.")
        }
        let recognizer = try Self.makeRecognizer()
        stop()
        backgroundTask = UIApplication.shared.beginBackgroundTask(withName: "Walk Watch Dictation") { [weak self] in
            Task { @MainActor in self?.stop() }
        }
        session = id
        update = DictationUpdate()
        self.recognizer = recognizer
        let request = Self.makeRequest(allowsSendCommand: true)
        request.contextualStrings += ["next", "stop", "OK stop"]
        self.request = request
        recognition = recognizer.recognitionTask(with: request) { [weak self] result, error in
            let transcript = result?.bestTranscription.formattedString
            let finished = result?.isFinal == true || error != nil
            if let failure = error as NSError? {
                Self.log.error("Recognition ended: \(failure.domain, privacy: .public) \(failure.code)")
            }
            Task { @MainActor in
                guard let self, self.session == id, !self.update.finished else { return }
                if let transcript { self.update.transcript = transcript }
                if finished {
                    self.update.finished = true
                    if error != nil { self.update.error = "Live dictation ended on iPhone." }
                }
            }
        }
        expiry = Task {
            do { try await Task.sleep(for: .seconds(65)) }
            catch { return }
            if session == id { stop() }
        }
    }

    static func makeRecognizer() throws -> SFSpeechRecognizer {
        let english = Locale(identifier: "en-US")
        let locales = Locale.current.identifier == english.identifier ? [english] : [Locale.current, english]
        guard let recognizer = locales.lazy.compactMap({ SFSpeechRecognizer(locale: $0) })
            .first(where: { $0.isAvailable && $0.supportsOnDeviceRecognition }) else {
            throw WalkError(message: "On-device dictation is unavailable on iPhone.")
        }
        recognizer.queue = .main
        return recognizer
    }

    static func makeRequest(allowsSendCommand: Bool) -> SFSpeechAudioBufferRecognitionRequest {
        let request = SFSpeechAudioBufferRecognitionRequest()
        request.requiresOnDeviceRecognition = true
        request.shouldReportPartialResults = true
        request.addsPunctuation = allowsSendCommand
        request.taskHint = .dictation
        if allowsSendCommand { request.contextualStrings = ["send reply"] }
        return request
    }

    private func append(_ audio: Data) throws {
        let bytesPerFrame = MemoryLayout<Int16>.size
        guard !audio.isEmpty, audio.count <= 32_000, audio.count.isMultiple(of: bytesPerFrame),
              let buffer = AVAudioPCMBuffer(
                pcmFormat: format, frameCapacity: AVAudioFrameCount(audio.count / bytesPerFrame)
              ), let frames = buffer.floatChannelData?[0] else {
            throw WalkError(message: "Invalid Watch microphone audio.")
        }
        buffer.frameLength = buffer.frameCapacity
        audio.withUnsafeBytes { source in
            for index in 0..<Int(buffer.frameLength) {
                let sample = source.loadUnaligned(fromByteOffset: index * bytesPerFrame, as: Int16.self)
                frames[index] = Float(sample) / 32_768
            }
        }
        request?.append(buffer)
    }

    private func stop() {
        session = nil
        expiry?.cancel()
        expiry = nil
        request?.endAudio()
        recognition?.cancel()
        request = nil
        recognition = nil
        recognizer = nil
        update = DictationUpdate()
        if backgroundTask != .invalid {
            UIApplication.shared.endBackgroundTask(backgroundTask)
            backgroundTask = .invalid
        }
    }
}
