import AVFoundation
import os
import Speech
import SwiftUI
import UIKit

@MainActor @Observable final class PhoneVoiceCapture {
    private static let logger = Logger(subsystem: PhoneAPI.appIdentifier, category: "VoiceCapture")
    private var session: UUID?
    private var engine: AVAudioEngine?
    private var recognizer: SFSpeechRecognizer?
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var recognition: SFSpeechRecognitionTask?
    private var expiry: Task<Void, Never>?
    private var quietExpiry: Task<Void, Never>?
    private var autoSendTask: Task<Void, Never>?
    private var commandConfirmation: Task<Void, Never>?
    private var pendingCommand: WatchVoiceCommand?
    private var bargeInTriggered = false
    private(set) var error: String?
    var isListening: Bool { session != nil }
    var isRecording: Bool { engine != nil }

    func start(
        updating text: Binding<String>,
        automatic: Bool = false,
        playingText: String? = nil,
        onBargeIn: (() -> Void)? = nil,
        onBargeInFalseAlarm: (() -> Void)? = nil,
        onSend: (() -> Void)?,
        onCommand: ((WatchVoiceCommand) -> Void)? = nil
    ) async {
        guard !isListening else { return }
        let id = UUID()
        session = id
        error = nil
        var bargedIn = playingText == nil
        bargeInTriggered = false
        let existingPrefix = text.wrappedValue.trimmingCharacters(in: .whitespacesAndNewlines)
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
                request.contextualStrings += [
                    "next", "stop", "OK stop", "okay stop", "pause",
                    "resume", "keep going", "repeat", "go back",
                    "faster", "slower", "read code", "full answer",
                    "summarize", "scratch that", "abort", "send it"
                ]
            }
            let audio = AVAudioSession.sharedInstance()
            try audio.setCategory(.playAndRecord, mode: .default,
                                  options: [.defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP])
            if #available(iOS 18.2, *), audio.isEchoCancelledInputAvailable {
                try? audio.setPrefersEchoCancelledInput(true)
            }
            try audio.setActive(true)
            let externalRoute = Self.hasExternalAudioRoute(audio)
            var hwAEC = false
            if #available(iOS 18.2, *) {
                hwAEC = audio.isEchoCancelledInputEnabled
            }
            let engine = AVAudioEngine()
            let input = engine.inputNode
            if playingText != nil && !hwAEC && !externalRoute {
                try? input.setVoiceProcessingEnabled(true)
            }
            let format = input.outputFormat(forBus: 0)
            guard input.inputFormat(forBus: 0).channelCount > 0, format.sampleRate > 0, format.channelCount > 0 else {
                try? audio.setActive(false, options: .notifyOthersOnDeactivation)
                throw WalkError(message: "The iPhone microphone is unavailable.")
            }
            #if DEBUG
            Self.logger.debug("Voice capture started playing=\(playingText != nil) hwAEC=\(hwAEC) ext=\(externalRoute) sr=\(Int(format.sampleRate))")
            #endif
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
                            self.cancelPendingTasks()
                            text.wrappedValue = existingPrefix
                            self.stop()
                            WalkEarcon.shared.play(.micClosed)
                            onCommand(.stop)
                            return
                        }
                        if let command = WatchVoiceCommand(transcript: recognized, existingDraft: existingPrefix) {
                            if case .send(let message) = command {
                                self.cancelPendingTasks()
                                if !bargedIn {
                                    bargedIn = true
                                    self.bargeInTriggered = true
                                    onBargeIn?()
                                }
                                text.wrappedValue = message
                                self.stop()
                                WalkEarcon.shared.play(.sent)
                                if let onCommand {
                                    onCommand(.send(message))
                                } else {
                                    onSend?()
                                }
                                return
                            }
                            if case .clearDraft = command {
                                self.cancelPendingTasks()
                                text.wrappedValue = ""
                                self.stop()
                                WalkEarcon.shared.play(.micClosed)
                                onCommand?(.clearDraft)
                                return
                            }
                            if case .stop = command, let onCommand {
                                self.cancelPendingTasks()
                                text.wrappedValue = existingPrefix
                                self.stop()
                                WalkEarcon.shared.play(.micClosed)
                                onCommand(.stop)
                                return
                            }
                            if let onCommand {
                                self.confirmStandalone(command, text: text, existingPrefix: existingPrefix, onCommand: onCommand)
                                text.wrappedValue = Self.combine(existingPrefix, recognized)
                                if !finished { return }
                            }
                        } else {
                            self.commandConfirmation?.cancel()
                            self.commandConfirmation = nil
                            self.pendingCommand = nil
                        }
                        if !bargedIn {
                            if Self.shouldTriggerBargeIn(
                                recognized: recognized,
                                playingWords: normalizedPlaying,
                                externalRoute: externalRoute
                            ) {
                                bargedIn = true
                                self.bargeInTriggered = true
                                onBargeIn?()
                                text.wrappedValue = Self.combine(existingPrefix, recognized)
                                self.armQuietTimeout(
                                    sessionID: id,
                                    text: text,
                                    existingPrefix: existingPrefix,
                                    onFalseAlarm: onBargeInFalseAlarm
                                )
                                self.armAutoSendIfEnabled(sessionID: id, text: text, onSend: onSend, onCommand: onCommand)
                            }
                        } else {
                            text.wrappedValue = Self.combine(existingPrefix, recognized)
                            self.armAutoSendIfEnabled(sessionID: id, text: text, onSend: onSend, onCommand: onCommand)
                        }
                    }
                    if finished {
                        if let onCommand, let command = WatchVoiceCommand(transcript: text.wrappedValue, existingDraft: "") {
                            if case .send(let message) = command {
                                text.wrappedValue = message
                                WalkEarcon.shared.play(.sent)
                            } else {
                                text.wrappedValue = existingPrefix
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
                WalkEarcon.shared.play(.micReady)
            }
            expiry = Task {
                do { try await Task.sleep(for: .seconds(55)) }
                catch { return }
                if session == id {
                    WalkEarcon.shared.play(.micClosed)
                    stop()
                }
            }
            if automatic && playingText == nil {
                armQuietTimeout(sessionID: id, text: text, existingPrefix: existingPrefix, onFalseAlarm: nil)
            }
        } catch {
            guard session == id else { return }
            #if DEBUG
            Self.logger.error("Voice capture error: \(error.localizedDescription, privacy: .public)")
            #endif
            self.error = error.localizedDescription
            stop()
        }
    }

    func playbackFinished(updating text: Binding<String>) {
        guard let id = session, quietExpiry == nil else { return }
        armQuietTimeout(sessionID: id, text: text, existingPrefix: "", onFalseAlarm: nil)
    }

    private func armQuietTimeout(
        sessionID id: UUID,
        text: Binding<String>,
        existingPrefix: String,
        onFalseAlarm: (() -> Void)?
    ) {
        quietExpiry?.cancel()
        quietExpiry = Task {
            do { try await Task.sleep(for: .seconds(20)) }
            catch { return }
            guard session == id else { return }
            let current = text.wrappedValue.trimmingCharacters(in: .whitespacesAndNewlines)
            if current.isEmpty || current == existingPrefix {
                let wasBargeIn = bargeInTriggered
                stop()
                WalkEarcon.shared.play(.micClosed)
                if wasBargeIn {
                    onFalseAlarm?()
                }
            }
        }
    }

    private func armAutoSendIfEnabled(
        sessionID id: UUID,
        text: Binding<String>,
        onSend: (() -> Void)?,
        onCommand: ((WatchVoiceCommand) -> Void)?
    ) {
        autoSendTask?.cancel()
        autoSendTask = nil
        guard UserDefaults.standard.bool(forKey: "walkAutoSendPause"),
              onSend != nil || onCommand != nil else { return }
        let draft = text.wrappedValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.normalizeWords(draft).count >= 2 else { return }
        autoSendTask = Task {
            do { try await Task.sleep(for: .milliseconds(1800)) }
            catch { return }
            guard session == id else { return }
            let finalText = text.wrappedValue.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !finalText.isEmpty else { return }
            self.stop()
            WalkEarcon.shared.play(.sent)
            if let onCommand {
                onCommand(.send(finalText))
            } else {
                onSend?()
            }
        }
    }

    private func cancelPendingTasks() {
        commandConfirmation?.cancel()
        commandConfirmation = nil
        pendingCommand = nil
        autoSendTask?.cancel()
        autoSendTask = nil
    }

    private static func combine(_ prefix: String, _ addition: String) -> String {
        let trimmedAdd = addition.trimmingCharacters(in: .whitespacesAndNewlines)
        if prefix.isEmpty { return addition }
        if trimmedAdd.isEmpty { return prefix }
        return prefix + " " + trimmedAdd
    }

    static func hasExternalAudioRoute(_ audio: AVAudioSession = .sharedInstance()) -> Bool {
        let external: Set<AVAudioSession.Port> = [.bluetoothA2DP, .bluetoothHFP, .bluetoothLE, .headphones, .usbAudio]
        return audio.currentRoute.outputs.contains { external.contains($0.portType) }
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

    private static func shouldTriggerBargeIn(
        recognized: String,
        playingWords: [String],
        externalRoute: Bool
    ) -> Bool {
        let heard = normalizeWords(recognized)
        guard !heard.isEmpty else { return false }
        if WatchVoiceCommand(transcript: recognized) != nil || endsWithStopCommand(recognized) { return true }
        // With headphones/AirPods there is no speaker bleed, so accept any spoken word immediately.
        if externalRoute || playingWords.isEmpty { return heard.count >= 1 }
        // On built-in speaker, ignore words that match a contiguous slice of the currently spoken Kokoro text.
        let playingJoined = " " + playingWords.joined(separator: " ") + " "
        let heardJoined = " " + heard.joined(separator: " ") + " "
        if playingJoined.contains(heardJoined) { return false }
        let playingSet = Set(playingWords)
        if heard.contains(where: { $0.count >= 3 && !playingSet.contains($0) }) {
            return true
        }
        return heard.count >= 2 && !heard.allSatisfy({ playingSet.contains($0) })
    }

    private func confirmStandalone(
        _ command: WatchVoiceCommand,
        text: Binding<String>,
        existingPrefix: String,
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
            text.wrappedValue = existingPrefix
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
        autoSendTask?.cancel()
        autoSendTask = nil
        commandConfirmation?.cancel()
        commandConfirmation = nil
        pendingCommand = nil
        bargeInTriggered = false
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
                Text(onCommand != nil
                     ? "Say “send reply”, “stop”, “resume”, “repeat”, “faster”, or “next”."
                     : "Say “send reply” to send.")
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
            if phase == .background && !UserDefaults.standard.bool(forKey: "pocketWalkMode") {
                capture.stop()
            }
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
