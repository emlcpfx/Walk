import AVFoundation
import Speech
import SwiftUI
import UIKit

@MainActor @Observable final class PhoneVoiceCapture {
    private var session: UUID?
    private var engine: AVAudioEngine?
    private var recognizer: SFSpeechRecognizer?
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var recognition: SFSpeechRecognitionTask?
    private var expiry: Task<Void, Never>?
    private var quietExpiry: Task<Void, Never>?
    private var commandConfirmation: Task<Void, Never>?
    private var pendingCommand: WatchVoiceCommand?
    private(set) var error: String?
    var isListening: Bool { session != nil }
    var isRecording: Bool { engine != nil }

    func start(
        updating text: Binding<String>,
        automatic: Bool = false,
        playingText: String? = nil,
        onBargeIn: (() -> Void)? = nil,
        onSend: (() -> Void)?,
        onCommand: ((WatchVoiceCommand) -> Void)? = nil
    ) async {
        guard !isListening else { return }
        let id = UUID()
        session = id
        error = nil
        var bargedIn = playingText == nil
        let normalizedPlaying = Self.normalizeWords(playingText ?? "")
        do {
            if SFSpeechRecognizer.authorizationStatus() != .authorized {
                guard await PhoneDictation.requestPermission() else {
                    throw WalkError(message: "Allow Speech Recognition for Walk in Settings.")
                }
                guard session == id else { return }
            }
            if AVAudioApplication.shared.recordPermission != .granted {
                guard await AVAudioApplication.requestRecordPermission() else {
                    throw WalkError(message: "Allow microphone access for Walk in Settings.")
                }
                guard session == id else { return }
            }
            let recognizer = try PhoneDictation.makeRecognizer()
            let request = PhoneDictation.makeRequest(allowsSendCommand: onSend != nil || onCommand != nil)
            if onCommand != nil {
                request.contextualStrings += ["next", "stop", "OK stop", "okay stop", "pause"]
            }
            let audio = AVAudioSession.sharedInstance()
            try audio.setCategory(.playAndRecord, mode: .default,
                                  options: [.defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP])
            if #available(iOS 18.2, *), audio.isEchoCancelledInputAvailable {
                try? audio.setPrefersEchoCancelledInput(true)
            }
            try audio.setActive(true)
            var hwAEC = false
            if #available(iOS 18.2, *) {
                hwAEC = audio.isEchoCancelledInputEnabled
            }
            let engine = AVAudioEngine()
            let input = engine.inputNode
            if playingText != nil && !hwAEC {
                try? input.setVoiceProcessingEnabled(true)
            }
            let format = input.outputFormat(forBus: 0)
            guard input.inputFormat(forBus: 0).channelCount > 0, format.sampleRate > 0, format.channelCount > 0 else {
                try? audio.setActive(false, options: .notifyOthersOnDeactivation)
                throw WalkError(message: "The iPhone microphone is unavailable.")
            }
            UserDefaults.standard.set(
                "started playing=\(playingText != nil) hwAEC=\(hwAEC) sr=\(Int(format.sampleRate))",
                forKey: "lastPhoneBargeInDiagnostic"
            )
            input.installTap(onBus: 0, bufferSize: 1024, format: format, block: Self.tap(request))
            self.engine = engine
            self.recognizer = recognizer
            self.request = request
            recognition = recognizer.recognitionTask(with: request) { [weak self] result, error in
                let recognized = result?.bestTranscription.formattedString
                let finished = result?.isFinal == true || error != nil
                Task { @MainActor in
                    guard let self, self.session == id else { return }
                    if let recognized {
                        if let onCommand, Self.endsWithStopCommand(recognized) {
                            self.commandConfirmation?.cancel()
                            self.commandConfirmation = nil
                            self.pendingCommand = nil
                            text.wrappedValue = ""
                            self.stop()
                            onCommand(.stop)
                            return
                        }
                        if let command = WatchVoiceCommand(transcript: recognized) {
                            if case .send(let message) = command {
                                self.commandConfirmation?.cancel()
                                self.commandConfirmation = nil
                                self.pendingCommand = nil
                                if !bargedIn {
                                    bargedIn = true
                                    onBargeIn?()
                                }
                                text.wrappedValue = message
                                self.stop()
                                if let onCommand {
                                    onCommand(.send(message))
                                } else {
                                    onSend?()
                                }
                                return
                            }
                            if case .stop = command, let onCommand {
                                self.commandConfirmation?.cancel()
                                self.commandConfirmation = nil
                                self.pendingCommand = nil
                                text.wrappedValue = ""
                                self.stop()
                                onCommand(.stop)
                                return
                            }
                            if let onCommand {
                                self.confirmStandalone(command, text: text, onCommand: onCommand)
                                text.wrappedValue = recognized
                                if !finished { return }
                            }
                        } else {
                            self.commandConfirmation?.cancel()
                            self.commandConfirmation = nil
                            self.pendingCommand = nil
                        }
                        if !bargedIn {
                            if Self.shouldTriggerBargeIn(recognized: recognized, playingWords: normalizedPlaying) {
                                bargedIn = true
                                UserDefaults.standard.set(
                                    "bargedIn: \(String(recognized.prefix(80)))",
                                    forKey: "lastPhoneBargeInDiagnostic"
                                )
                                onBargeIn?()
                                text.wrappedValue = recognized
                            }
                        } else {
                            text.wrappedValue = recognized
                        }
                    }
                    if finished {
                        if let onCommand, let command = WatchVoiceCommand(transcript: text.wrappedValue) {
                            if case .send(let message) = command {
                                text.wrappedValue = message
                            } else {
                                text.wrappedValue = ""
                            }
                            self.stop()
                            onCommand(command)
                            return
                        }
                        if error != nil, text.wrappedValue.isEmpty, !automatic {
                            self.error = "No speech was recognized. Try again or type instead."
                        }
                        self.stop()
                    }
                }
            }
            try engine.start()
            if playingText == nil {
                UIImpactFeedbackGenerator(style: .light).impactOccurred()
            }
            expiry = Task {
                do { try await Task.sleep(for: .seconds(55)) }
                catch { return }
                if session == id { stop() }
            }
            if automatic && playingText == nil {
                armQuietTimeout(sessionID: id, text: text)
            }
        } catch {
            guard session == id else { return }
            UserDefaults.standard.set(
                "error: \((error as NSError).domain) \((error as NSError).code) \(error.localizedDescription)",
                forKey: "lastPhoneBargeInDiagnostic"
            )
            self.error = error.localizedDescription
            stop()
        }
    }

    func playbackFinished(updating text: Binding<String>) {
        guard let id = session, quietExpiry == nil else { return }
        armQuietTimeout(sessionID: id, text: text)
    }

    private func armQuietTimeout(sessionID id: UUID, text: Binding<String>) {
        quietExpiry?.cancel()
        quietExpiry = Task {
            do { try await Task.sleep(for: .seconds(20)) }
            catch { return }
            if session == id && text.wrappedValue.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                stop()
            }
        }
    }

    private static func normalizeWords(_ raw: String) -> [String] {
        raw.lowercased()
            .split { !$0.isLetter && !$0.isNumber }
            .map(String.init)
    }

    private static func endsWithStopCommand(_ recognized: String) -> Bool {
        let words = normalizeWords(recognized)
        guard !words.isEmpty else { return false }
        if words.suffix(1) == ["stop"] && words.count <= 4 { return true }
        if words.suffix(2) == ["ok", "stop"] || words.suffix(2) == ["okay", "stop"] { return true }
        if words.suffix(3) == ["o", "k", "stop"] { return true }
        if words.suffix(2) == ["stop", "talking"] || words.suffix(2) == ["stop", "please"] { return true }
        return false
    }

    private static func shouldTriggerBargeIn(recognized: String, playingWords: [String]) -> Bool {
        let heard = normalizeWords(recognized)
        guard !heard.isEmpty else { return false }
        if WatchVoiceCommand(transcript: recognized) != nil || endsWithStopCommand(recognized) { return true }
        if playingWords.isEmpty { return heard.count >= 1 }
        // Ignore words that match a contiguous slice of the currently spoken Kokoro text (speaker bleed).
        let playingJoined = " " + playingWords.joined(separator: " ") + " "
        let heardJoined = " " + heard.joined(separator: " ") + " "
        if playingJoined.contains(heardJoined) { return false }
        let playingSet = Set(playingWords)
        // Trigger on the very first substantive non-echo word so short replies can be cut off immediately.
        if heard.contains(where: { $0.count >= 3 && !playingSet.contains($0) }) {
            return true
        }
        return heard.count >= 2 && !heard.allSatisfy({ playingSet.contains($0) })
    }

    private func confirmStandalone(
        _ command: WatchVoiceCommand,
        text: Binding<String>,
        onCommand: @escaping (WatchVoiceCommand) -> Void
    ) {
        guard command != pendingCommand else { return }
        commandConfirmation?.cancel()
        pendingCommand = command
        let id = session
        commandConfirmation = Task {
            do { try await Task.sleep(for: .milliseconds(450)) }
            catch { return }
            guard session == id else { return }
            text.wrappedValue = ""
            stop()
            onCommand(command)
        }
    }

    func stop() {
        session = nil
        expiry?.cancel()
        expiry = nil
        quietExpiry?.cancel()
        quietExpiry = nil
        commandConfirmation?.cancel()
        commandConfirmation = nil
        pendingCommand = nil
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
    let onCommand: ((WatchVoiceCommand) -> Void)?
    @State private var capture: PhoneVoiceCapture
    @State private var typing = false
    @Environment(\.scenePhase) private var scenePhase

    init(
        title: String,
        text: Binding<String>,
        onStart: (() -> Void)? = nil,
        onSend: (() -> Void)? = nil,
        onCommand: ((WatchVoiceCommand) -> Void)? = nil,
        capture: PhoneVoiceCapture? = nil
    ) {
        self.title = title
        _text = text
        self.onStart = onStart
        self.onSend = onSend
        self.onCommand = onCommand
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
                    Task { await capture.start(updating: $text, onSend: onSend, onCommand: onCommand) }
                }
            }
            .buttonStyle(.borderedProminent)
            if capture.isListening && !capture.isRecording { ProgressView("Starting dictation…") }
            if capture.isRecording && (onSend != nil || onCommand != nil) {
                Text(onCommand != nil ? "Say “send reply”, “next”, or “stop”." : "Say “send reply” to send.")
                    .font(.caption)
            }
            if let error = capture.error { Text(error).font(.caption) }
            if !typing && !text.isEmpty { Text(text) }
            if !capture.isListening {
                DisclosureGroup("Type or edit", isExpanded: $typing) {
                    TextField(title, text: $text, axis: (onSend == nil && onCommand == nil) ? .horizontal : .vertical)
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
