import AVFoundation
import Speech
import SwiftUI

@MainActor @Observable final class PhoneVoiceCapture {
    private var session: UUID?
    private var engine: AVAudioEngine?
    private var recognizer: SFSpeechRecognizer?
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var recognition: SFSpeechRecognitionTask?
    private var expiry: Task<Void, Never>?
    private(set) var error: String?
    var isListening: Bool { session != nil }
    var isRecording: Bool { engine != nil }

    func start(updating text: Binding<String>, onSend: (() -> Void)?) async {
        guard !isListening else { return }
        let id = UUID()
        session = id
        error = nil
        do {
            guard await PhoneDictation.requestPermission() else {
                throw WalkError(message: "Allow Speech Recognition for Walk in Settings.")
            }
            guard session == id else { return }
            guard await AVAudioApplication.requestRecordPermission() else {
                throw WalkError(message: "Allow microphone access for Walk in Settings.")
            }
            guard session == id else { return }
            let recognizer = try PhoneDictation.makeRecognizer()
            let request = PhoneDictation.makeRequest(allowsSendCommand: onSend != nil)
            let audio = AVAudioSession.sharedInstance()
            try audio.setCategory(.playAndRecord, mode: .default)
            try audio.setActive(true)
            let engine = AVAudioEngine()
            let input = engine.inputNode
            let format = input.outputFormat(forBus: 0)
            guard input.inputFormat(forBus: 0).channelCount > 0, format.sampleRate > 0, format.channelCount > 0 else {
                try? audio.setActive(false, options: .notifyOthersOnDeactivation)
                throw WalkError(message: "The iPhone microphone is unavailable.")
            }
            input.installTap(onBus: 0, bufferSize: 2048, format: format, block: Self.tap(request))
            self.engine = engine
            self.recognizer = recognizer
            self.request = request
            recognition = recognizer.recognitionTask(with: request) { [weak self] result, error in
                let recognized = result?.bestTranscription.formattedString
                let finished = result?.isFinal == true || error != nil
                Task { @MainActor in
                    guard let self, self.session == id else { return }
                    if let recognized {
                        if let onSend, let message = ReplyCommand.strip(from: recognized), !message.isEmpty {
                            text.wrappedValue = message
                            self.stop()
                            onSend()
                            return
                        }
                        text.wrappedValue = recognized
                    }
                    if finished {
                        if error != nil, text.wrappedValue.isEmpty { self.error = "No speech was recognized. Try again or type instead." }
                        self.stop()
                    }
                }
            }
            try engine.start()
            expiry = Task {
                do { try await Task.sleep(for: .seconds(55)) }
                catch { return }
                if session == id { stop() }
            }
        } catch {
            guard session == id else { return }
            self.error = error.localizedDescription
            stop()
        }
    }

    func stop() {
        session = nil
        expiry?.cancel()
        expiry = nil
        if let engine {
            engine.stop()
            engine.inputNode.removeTap(onBus: 0)
            self.engine = nil
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
        request?.endAudio()
        recognition?.cancel()
        request = nil
        recognition = nil
        recognizer = nil
    }

    private nonisolated static func tap(_ request: SFSpeechAudioBufferRecognitionRequest) -> AVAudioNodeTapBlock {
        { buffer, _ in request.append(buffer) }
    }
}

@MainActor struct PhoneVoiceInput: View {
    let title: String
    @Binding var text: String
    let onStart: (() -> Void)?
    let onSend: (() -> Void)?
    @State private var capture: PhoneVoiceCapture
    @State private var typing = false
    @Environment(\.scenePhase) private var scenePhase

    init(title: String, text: Binding<String>, onStart: (() -> Void)? = nil,
         onSend: (() -> Void)? = nil, capture: PhoneVoiceCapture? = nil) {
        self.title = title
        _text = text
        self.onStart = onStart
        self.onSend = onSend
        _capture = State(initialValue: capture ?? PhoneVoiceCapture())
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Button(capture.isListening ? "Stop listening" : title,
                   systemImage: capture.isListening ? "stop.circle" : "mic") {
                if capture.isListening {
                    capture.stop()
                } else {
                    typing = false
                    onStart?()
                    Task { await capture.start(updating: $text, onSend: onSend) }
                }
            }
            .buttonStyle(.borderedProminent)
            if capture.isListening && !capture.isRecording { ProgressView("Starting dictation…") }
            if capture.isRecording && onSend != nil { Text("Say “send reply” to send.").font(.caption) }
            if let error = capture.error { Text(error).font(.caption) }
            if !typing && !text.isEmpty { Text(text) }
            if !capture.isListening {
                DisclosureGroup("Type or edit", isExpanded: $typing) {
                    TextField(title, text: $text, axis: onSend == nil ? .horizontal : .vertical)
                }
            }
        }
        .onDisappear { capture.stop() }
        .onChange(of: scenePhase) { _, phase in
            if phase == .background { capture.stop() }
        }
    }
}

enum VoiceSearch {
    static func matches(_ title: String, query: String) -> Bool {
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty || title.localizedCaseInsensitiveContains(trimmed) { return true }
        let words = trimmed.split { !$0.isLetter && !$0.isNumber }
        return !words.isEmpty && words.allSatisfy { title.localizedCaseInsensitiveContains(String($0)) }
    }
}
