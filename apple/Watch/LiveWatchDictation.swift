import AVFoundation
import Observation
import OSLog

private final class PCMBufferQueue: @unchecked Sendable {
    private let lock = NSLock()
    private var buffer = Data()
    private var overflowed = false
    private let maxBufferedBytes = 480_000 // 15 seconds at 16kHz mono Int16

    func append(_ chunk: Data) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if buffer.count + chunk.count > maxBufferedBytes {
            overflowed = true
            return false
        }
        buffer.append(chunk)
        return true
    }

    func drain(maxBytes: Int = 32_000) -> Data {
        lock.lock()
        defer { lock.unlock() }
        guard !buffer.isEmpty else { return Data() }
        let count = min(buffer.count, maxBytes - (maxBytes % MemoryLayout<Int16>.size))
        let out = buffer.prefix(count)
        buffer.removeFirst(count)
        return Data(out)
    }

    var didOverflow: Bool {
        lock.lock()
        defer { lock.unlock() }
        return overflowed
    }
}

@MainActor @Observable final class LiveWatchDictation {
    private static let log = Logger(subsystem: Bundle.main.bundleIdentifier ?? "org.walkbridge.app.watchkitapp",
                                    category: "WatchDictation")
    private var session: UUID?
    private var listening: Task<Void, Never>?
    private var expiry: Task<Void, Never>?
    private var quietExpiry: Task<Void, Never>?
    private var commandConfirmation: Task<Void, Never>?
    private var pendingCommand: WatchVoiceCommand?
    private var engine: AVAudioEngine?
    private(set) var transcript = ""
    private(set) var error: String?
    var isListening: Bool { session != nil }
    var isRecording: Bool { engine != nil }

    func start(automatic: Bool = false, onCommand: @escaping (WatchVoiceCommand) -> Void) {
        guard !isListening else { return }
        let id = UUID()
        session = id
        error = nil
        transcript = ""
        listening = Task {
            var stage = "microphone permission"
            do {
                guard await AVAudioApplication.requestRecordPermission() else {
                    throw WalkError(message: "Allow microphone access for Walk on the Watch.")
                }
                try Task.checkCancellation()
                stage = "iPhone recognition setup"
                _ = try await update(.init(action: .start, session: id))
                try Task.checkCancellation()
                stage = "Watch microphone startup"
                let pcmQueue = try microphone()
                stage = "recognition"
                expiry = Task {
                    do { try await Task.sleep(for: .seconds(55)) }
                    catch { return }
                    if session == id {
                        error = "Listening timed out."
                        stop()
                    }
                }
                if automatic {
                    quietExpiry = Task {
                        do { try await Task.sleep(for: .seconds(20)) }
                        catch { return }
                        if session == id && transcript.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                            stop()
                        }
                    }
                }

                while !Task.isCancelled && session == id {
                    let bytes = pcmQueue.drain(maxBytes: 32_000)
                    if bytes.isEmpty {
                        if pcmQueue.didOverflow {
                            throw WalkError(message: "The iPhone connection was too slow for live dictation.")
                        }
                        try await Task.sleep(for: .milliseconds(120))
                        continue
                    }
                    let result = try await update(.init(action: .audio, session: id, audio: bytes))
                    try Task.checkCancellation()
                    if !result.transcript.isEmpty {
                        transcript = result.transcript
                    }
                    let command = WatchVoiceCommand(transcript: transcript)
                    if case .send(let message) = command {
                        finish(.send(message), onCommand: onCommand)
                        return
                    }
                    if let command, result.finished {
                        finish(command, onCommand: onCommand)
                        return
                    }
                    confirmStandalone(command, onCommand: onCommand)
                    if result.finished {
                        if !automatic {
                            error = result.error ?? (transcript.isEmpty ? "No speech was recognized. Try system dictation." : nil)
                        } else if !transcript.isEmpty {
                            error = result.error
                        }
                        break
                    }
                }
            } catch {
                guard session == id else { return }
                let failure = error as NSError
                Self.log.error("Dictation stopped at \(stage, privacy: .public): \(failure.domain, privacy: .public) \(failure.code)")
                self.error = error.localizedDescription
            }
            if session == id { stop() }
        }
    }

    func interrupt() {
        guard isListening else { return }
        error = "Dictation stopped when Walk left the foreground. Tap Dictate reply to retry."
        stop()
    }

    func stop() {
        guard let id = session else { return }
        session = nil
        expiry?.cancel()
        expiry = nil
        quietExpiry?.cancel()
        quietExpiry = nil
        commandConfirmation?.cancel()
        commandConfirmation = nil
        pendingCommand = nil
        listening?.cancel()
        listening = nil
        if let engine {
            engine.stop()
            engine.inputNode.removeTap(onBus: 0)
            self.engine = nil
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
        Task {
            _ = try? await Link.shared.dictation(.init(action: .stop, session: id))
        }
    }

    private func confirmStandalone(_ command: WatchVoiceCommand?, onCommand: @escaping (WatchVoiceCommand) -> Void) {
        guard command != pendingCommand else { return }
        commandConfirmation?.cancel()
        pendingCommand = command
        guard let command else { return }
        commandConfirmation = Task {
            do { try await Task.sleep(for: .milliseconds(850)) }
            catch { return }
            finish(command, onCommand: onCommand)
        }
    }

    private func finish(_ command: WatchVoiceCommand, onCommand: (WatchVoiceCommand) -> Void) {
        transcript = ""
        stop()
        onCommand(command)
    }

    private func update(_ packet: DictationPacket) async throws -> DictationUpdate {
        let result = try await Link.shared.dictation(packet)
        if let error = result.error, result.transcript.isEmpty {
            throw WalkError(message: error)
        }
        return result
    }

    private func microphone() throws -> PCMBufferQueue {
        let session = AVAudioSession.sharedInstance()
        do {
            if #available(watchOS 11.0, *) {
                try session.setCategory(.playAndRecord, mode: .default, options: [.allowBluetoothHFP, .allowBluetoothA2DP])
            } else {
                try session.setCategory(.playAndRecord, mode: .default, options: [.allowBluetoothA2DP])
            }
            try session.setActive(true)
        } catch {
            throw WalkError(message: "Couldn’t start the Watch microphone. \(error.localizedDescription)")
        }
        let engine = AVAudioEngine()
        let input = engine.inputNode
        let source = input.outputFormat(forBus: 0)
        guard source.sampleRate > 0, source.channelCount > 0,
              let destination = AVAudioFormat(
                commonFormat: .pcmFormatInt16, sampleRate: 16_000, channels: 1, interleaved: false
              ),
              let converter = AVAudioConverter(from: source, to: destination) else {
            try? session.setActive(false, options: .notifyOthersOnDeactivation)
            throw WalkError(message: "The Watch microphone is unavailable.")
        }
        let pcmQueue = PCMBufferQueue()
        input.installTap(onBus: 0, bufferSize: AVAudioFrameCount(source.sampleRate / 5), format: source,
                         block: Self.audioTap(converter, source: source, destination: destination, queue: pcmQueue))
        self.engine = engine
        try engine.start()
        return pcmQueue
    }

    private nonisolated static func audioTap(
        _ converter: AVAudioConverter, source: AVAudioFormat, destination: AVAudioFormat,
        queue: PCMBufferQueue
    ) -> AVAudioNodeTapBlock {
        { buffer, _ in
            let capacity = AVAudioFrameCount(ceil(Double(buffer.frameLength) * 16_000 / source.sampleRate)) + 32
            guard let output = AVAudioPCMBuffer(pcmFormat: destination, frameCapacity: capacity) else { return }
            var fed = false
            var error: NSError?
            let conversion = converter.convert(to: output, error: &error) { _, status in
                status.pointee = fed ? .noDataNow : .haveData
                if fed { return nil }
                fed = true
                return buffer
            }
            if conversion == .error {
                return
            }
            guard output.frameLength > 0, let samples = output.int16ChannelData?[0] else { return }
            let chunk = Data(bytes: samples, count: Int(output.frameLength) * MemoryLayout<Int16>.size)
            _ = queue.append(chunk)
        }
    }
}
