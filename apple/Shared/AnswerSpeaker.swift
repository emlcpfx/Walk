import AVFoundation
import Foundation
import Observation
#if os(iOS)
import MediaPlayer
#else
import WatchKit
#endif

@MainActor @Observable final class AnswerSpeaker: NSObject, AVAudioPlayerDelegate {
    static let shared = AnswerSpeaker()
    private var load: Task<Void, Never>?
    private var finishTask: Task<Void, Never>?
    private var player: AVAudioPlayer?
    @ObservationIgnored private nonisolated(unsafe) var routeObserver: NSObjectProtocol?
    private var cache: [(id: String, data: Data)] = []
    private var autoplayedOrder: [String] = []
    #if os(iOS)
    private var segmentBridge: URL?
    private var segmentMessageID: String?
    private var segmentMode: String = "full"
    private var segmentReadCode = false
    private var currentSegmentIndex = 0
    private var totalSegments = 1
    private var nextSegmentTask: Task<Data?, Never>?
    private var nowPlayingTitle: String = "Walk"
    var onRemoteNext: (() -> Void)?
    var onRemoteToggleMic: (() -> Void)?
    #endif
    private(set) var playbackRate: Float = {
        let saved = UserDefaults.standard.float(forKey: "walkPlaybackRate")
        return (saved >= 0.75 && saved <= 2.0) ? saved : 1.0
    }()
    var rateLabel: String {
        playbackRate == 1.0 ? "1x" : String(format: "%.2gx", playbackRate)
    }
    private(set) var selectedID: String?
    private(set) var isAutomatic = false
    var isPreparing: Bool { load != nil }
    private(set) var isPlaying = false
    private(set) var isPaused = false
    private(set) var activeRoute = ""
    private(set) var finishedSequence = 0
    private(set) var lastFinishedID: String?
    private(set) var lastFinishedAutomatic = false
    private(set) var pendingPlaybackID: String?
    private(set) var error: String?

    override init() {
        super.init()
        routeObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification,
            object: AVAudioSession.sharedInstance(),
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.updateActiveRoute() }
        }
        #if os(iOS)
        WatchPresence.shared.onWristBecameActive = { [weak self] in
            Task { @MainActor in
                guard let self, self.isAutomatic, (self.isPreparing || self.isPlaying) else { return }
                self.stop()
            }
        }
        configureRemoteCommands()
        #endif
        updateActiveRoute()
    }

    deinit {
        if let routeObserver { NotificationCenter.default.removeObserver(routeObserver) }
    }

    func buttonTitle(for id: String) -> String {
        guard selectedID == id else { return "Listen" }
        if isPreparing { return "Cancel audio" }
        if isPlaying { return "Pause" }
        if isPaused { return "Resume" }
        return "Listen"
    }

    func buttonIcon(for id: String) -> String {
        guard selectedID == id else { return "speaker.wave.2" }
        if isPreparing { return "xmark.circle" }
        if isPlaying { return "pause.fill" }
        if isPaused { return "play.fill" }
        return "speaker.wave.2"
    }

    #if os(iOS)
    func toggle(_ id: String, text: String, desktop: URL, title: String = "Walk") {
        if selectedID == id {
            if isPreparing { stop(); return }
            if isPlaying { pause(); return }
            if isPaused { Task { await resumeAsync() }; return }
        }
        play(id, text: text, desktop: desktop, automatic: false, title: title)
    }

    func play(
        _ id: String,
        text: String,
        desktop: URL,
        automatic: Bool = false,
        title: String = "Walk",
        modeOverride: String? = nil,
        readCode: Bool = false,
        useSegmented: Bool = true
    ) {
        if automatic {
            if WatchPresence.shared.isActiveOnWrist { return }
            guard !autoplayedOrder.contains(id) else { return }
            autoplayedOrder.append(id)
            if autoplayedOrder.count > 64 { autoplayedOrder.removeFirst(autoplayedOrder.count - 64) }
        }
        let bridge = PhoneAPI.speechBridge(for: desktop)
        let mode = modeOverride ?? (UserDefaults.standard.string(forKey: "walkPlaybackMode") ?? "full")
        nowPlayingTitle = title
        clearSegmentState()
        let canSegment = useSegmented && UUID(uuidString: id) != nil
        if canSegment {
            segmentBridge = bridge
            segmentMessageID = id
            segmentMode = mode
            segmentReadCode = readCode
            currentSegmentIndex = 0
            totalSegments = 1
        }
        start(id: id, automatic: automatic, bypassCache: modeOverride != nil || readCode) { [weak self] in
            if canSegment,
               let first = try? await PhoneAPI.playbackSegment(messageID: id, index: 0, mode: mode, readCode: readCode, on: bridge) {
                await MainActor.run {
                    self?.totalSegments = max(1, first.totalSegments)
                    self?.currentSegmentIndex = 0
                    self?.prefetchNextSegment()
                }
                return first.audio
            }
            await MainActor.run { self?.clearSegmentState() }
            return try await PhoneAPI.kokoroAudio(text, on: bridge)
        }
    }

    func replay(_ id: String, text: String, desktop: URL, title: String = "Walk") {
        if selectedID == id, totalSegments <= 1, let player {
            player.currentTime = 0
            Task { await resumeAsync() }
            return
        }
        play(id, text: text, desktop: desktop, automatic: false, title: title)
    }

    func skipBackward(_ seconds: TimeInterval = 10) {
        guard let player else { return }
        player.currentTime = max(0, player.currentTime - seconds)
        if !isPlaying {
            Task { await resumeAsync() }
        } else {
            updateNowPlayingInfo()
        }
    }

    func cycleRate() {
        let steps: [Float] = [1.0, 1.25, 1.5, 1.75]
        let nextIndex = (steps.firstIndex(where: { abs($0 - playbackRate) < 0.05 }).map { $0 + 1 } ?? 0) % steps.count
        setRate(steps[nextIndex])
    }

    func adjustRate(by delta: Float) {
        let clamped = max(0.75, min(2.0, (playbackRate + delta) * 4.0).rounded() / 4.0)
        setRate(clamped)
    }

    func setRate(_ rate: Float) {
        playbackRate = rate
        UserDefaults.standard.set(rate, forKey: "walkPlaybackRate")
        if let player {
            player.enableRate = true
            player.rate = rate
        }
        updateNowPlayingInfo()
    }

    private func clearSegmentState() {
        nextSegmentTask?.cancel()
        nextSegmentTask = nil
        segmentBridge = nil
        segmentMessageID = nil
        currentSegmentIndex = 0
        totalSegments = 1
    }

    private func prefetchNextSegment() {
        let nextIdx = currentSegmentIndex + 1
        guard nextIdx < totalSegments,
              let bridge = segmentBridge,
              let msgID = segmentMessageID else {
            nextSegmentTask = nil
            return
        }
        let mode = segmentMode
        let readCode = segmentReadCode
        nextSegmentTask?.cancel()
        nextSegmentTask = Task {
            try? await PhoneAPI.playbackSegment(messageID: msgID, index: nextIdx, mode: mode, readCode: readCode, on: bridge).audio
        }
    }

    private func configureRemoteCommands() {
        let center = MPRemoteCommandCenter.shared()
        center.playCommand.isEnabled = true
        center.playCommand.addTarget { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                if self.isPaused {
                    await self.resumeAsync()
                } else if !self.isPlaying {
                    self.onRemoteToggleMic?()
                }
            }
            return .success
        }
        center.pauseCommand.isEnabled = true
        center.pauseCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.pause() }
            return .success
        }
        center.togglePlayPauseCommand.isEnabled = true
        center.togglePlayPauseCommand.addTarget { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                if self.isPlaying {
                    self.pause()
                } else if self.isPaused {
                    await self.resumeAsync()
                } else {
                    self.onRemoteToggleMic?()
                }
            }
            return .success
        }
        center.nextTrackCommand.isEnabled = true
        center.nextTrackCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.onRemoteNext?() }
            return .success
        }
        center.previousTrackCommand.isEnabled = true
        center.previousTrackCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.skipBackward(10) }
            return .success
        }
        center.skipBackwardCommand.isEnabled = true
        center.skipBackwardCommand.preferredIntervals = [10]
        center.skipBackwardCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.skipBackward(10) }
            return .success
        }
    }

    private func updateNowPlayingInfo() {
        var info: [String: Any] = [
            MPMediaItemPropertyTitle: nowPlayingTitle,
            MPMediaItemPropertyArtist: "Walk · Kokoro",
            MPNowPlayingInfoPropertyPlaybackRate: isPlaying ? Double(playbackRate) : 0.0,
        ]
        if let player {
            info[MPMediaItemPropertyPlaybackDuration] = player.duration
            info[MPNowPlayingInfoPropertyElapsedPlaybackTime] = player.currentTime
        }
        MPNowPlayingInfoCenter.default().nowPlayingInfo = info
    }
    #else
    func toggle(_ answerID: String) {
        if selectedID == answerID {
            if isPreparing { stop(); return }
            if isPlaying { pause(); return }
            if isPaused { Task { await resumeAsync() }; return }
        }
        play(answerID, automatic: false)
    }

    func play(_ answerID: String, automatic: Bool = false) {
        start(id: answerID, automatic: automatic) { try await Self.download(answerID) }
    }

    func replay(_ answerID: String) {
        if selectedID == answerID, let player {
            player.currentTime = 0
            Task { await resumeAsync() }
            return
        }
        play(answerID, automatic: false)
    }

    func resumePendingIfActive() {
        guard let id = pendingPlaybackID,
              WKApplication.shared().applicationState == .active,
              !isPlaying, !isPreparing else { return }
        pendingPlaybackID = nil
        play(id, automatic: true)
    }

    private func hasExternalAudioRoute() -> Bool {
        let session = AVAudioSession.sharedInstance()
        let externalPorts: Set<AVAudioSession.Port> = [
            .bluetoothA2DP, .bluetoothHFP, .bluetoothLE, .headphones, .headsetMic, .airPlay
        ]
        return session.currentRoute.outputs.contains(where: { externalPorts.contains($0.portType) })
            || (session.availableInputs ?? []).contains(where: { externalPorts.contains($0.portType) })
    }
    #endif

    private func cachedData(for id: String) -> Data? {
        cache.first(where: { $0.id == id })?.data
    }

    private func storeCache(id: String, data: Data) {
        cache.removeAll { $0.id == id }
        cache.append((id: id, data: data))
        if cache.count > 6 { cache.removeFirst(cache.count - 6) }
    }

    private func start(id: String, automatic: Bool, bypassCache: Bool = false, loadAudio: @escaping @Sendable () async throws -> Data) {
        stop()
        selectedID = id
        isAutomatic = automatic
        error = nil
        load = Task {
            do {
                #if os(iOS)
                if automatic && WatchPresence.shared.isActiveOnWrist {
                    stop()
                    return
                }
                #endif
                let data: Data
                if !bypassCache, let cached = cachedData(for: id) {
                    data = cached
                } else {
                    data = try await loadAudio()
                    if !bypassCache { storeCache(id: id, data: data) }
                }
                try Task.checkCancellation()
                #if os(iOS)
                if automatic && WatchPresence.shared.isActiveOnWrist {
                    stop()
                    return
                }
                #endif
                load = nil
                #if os(watchOS)
                if automatic && WKApplication.shared().applicationState != .active && !hasExternalAudioRoute() {
                    pendingPlaybackID = id
                    WKInterfaceDevice.current().play(.notification)
                    return
                }
                #endif
                try await activateAudioSession()
                try Task.checkCancellation()
                let player: AVAudioPlayer
                if let hinted = try? AVAudioPlayer(data: data, fileTypeHint: AVFileType.mp3.rawValue) {
                    player = hinted
                } else {
                    player = try AVAudioPlayer(data: data)
                }
                player.delegate = self
                player.enableRate = true
                player.rate = playbackRate
                player.prepareToPlay()
                self.player = player
                updateActiveRoute()
                guard player.play() else {
                    stop()
                    throw WalkError(message: "Unable to play the Kokoro speech audio.")
                }
                isPlaying = true
                isPaused = false
                #if os(iOS)
                updateNowPlayingInfo()
                #endif
            } catch {
                guard !Task.isCancelled else { return }
                load = nil
                isPlaying = false
                isPaused = false
                let raw = error.localizedDescription
                #if os(watchOS)
                let nsError = error as NSError
                Link.shared.reportDiagnostic("watch \(nsError.domain) \(nsError.code): \(raw)")
                #endif
                self.error = raw.localizedCaseInsensitiveContains("kokoro")
                    ? raw
                    : "Kokoro unavailable: \(raw)"
            }
        }
    }

    func pause(deactivateSession: Bool = true) {
        finishTask?.cancel()
        finishTask = nil
        pendingPlaybackID = nil
        if load != nil {
            stop(deactivateSession: deactivateSession)
            return
        }
        guard let player, isPlaying else { return }
        player.pause()
        isPlaying = false
        isPaused = true
        #if os(iOS)
        updateNowPlayingInfo()
        #endif
        if deactivateSession {
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
    }

    func resumeAsync() async {
        guard let player else { return }
        error = nil
        do {
            try await activateAudioSession()
            updateActiveRoute()
            player.enableRate = true
            player.rate = playbackRate
            guard player.play() else {
                throw WalkError(message: "Unable to resume Kokoro audio.")
            }
            isPlaying = true
            isPaused = false
            #if os(iOS)
            updateNowPlayingInfo()
            #endif
        } catch {
            self.error = error.localizedDescription
        }
    }

    func stop(deactivateSession: Bool = true) {
        load?.cancel()
        load = nil
        finishTask?.cancel()
        finishTask = nil
        pendingPlaybackID = nil
        #if os(iOS)
        clearSegmentState()
        #endif
        isPlaying = false
        isPaused = false
        isAutomatic = false
        guard let player else { return }
        self.player = nil
        player.stop()
        #if os(iOS)
        MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
        #endif
        if deactivateSession {
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
    }

    private func activateAudioSession() async throws {
        let session = AVAudioSession.sharedInstance()
        #if os(iOS)
        if AVAudioApplication.shared.recordPermission == .granted {
            try session.setCategory(.playAndRecord, mode: .default,
                                    options: [.defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP])
            if #available(iOS 18.2, *), session.isEchoCancelledInputAvailable {
                try? session.setPrefersEchoCancelledInput(true)
            }
        } else {
            try session.setCategory(.playback, mode: .spokenAudio)
        }
        try session.setActive(true)
        #else
        try session.setCategory(.playback, mode: .default, policy: .default)
        try session.setActive(true)
        if hasExternalAudioRoute() {
            do {
                try session.setCategory(.playback, mode: .default, policy: .longFormAudio, options: [])
                try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                    session.activate(options: []) { activated, error in
                        if activated && error == nil {
                            continuation.resume()
                        } else {
                            continuation.resume(throwing: error ?? WalkError(message: "No audio output route is available on Watch."))
                        }
                    }
                }
            } catch {
                try session.setCategory(.playback, mode: .default, policy: .default)
                try session.setActive(true)
            }
        }
        #endif
    }

    private func updateActiveRoute() {
        let outputs = AVAudioSession.sharedInstance().currentRoute.outputs
        activeRoute = outputs.map(\.portName).filter { !$0.isEmpty }.joined(separator: ", ")
    }

    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        let id = ObjectIdentifier(player)
        Task { @MainActor in
            guard self.player.map(ObjectIdentifier.init) == id else { return }
            let finishedID = self.selectedID
            let wasAuto = self.isAutomatic
            self.isPlaying = false
            self.isPaused = false
            self.player = nil
            #if os(iOS)
            if flag, self.currentSegmentIndex + 1 < self.totalSegments,
               let nextTask = self.nextSegmentTask {
                self.currentSegmentIndex += 1
                self.prefetchNextSegment()
                if let nextData = await nextTask.value {
                    do {
                        let nextPlayer: AVAudioPlayer
                        if let hinted = try? AVAudioPlayer(data: nextData, fileTypeHint: AVFileType.mp3.rawValue) {
                            nextPlayer = hinted
                        } else {
                            nextPlayer = try AVAudioPlayer(data: nextData)
                        }
                        nextPlayer.delegate = self
                        nextPlayer.enableRate = true
                        nextPlayer.rate = self.playbackRate
                        nextPlayer.prepareToPlay()
                        self.player = nextPlayer
                        if nextPlayer.play() {
                            self.isPlaying = true
                            self.isPaused = false
                            self.updateNowPlayingInfo()
                            return
                        }
                    } catch {
                        self.error = "Kokoro segment playback failed."
                    }
                }
            }
            self.clearSegmentState()
            #endif
            self.isAutomatic = false
            self.finishTask?.cancel()
            if flag, let finishedID {
                #if os(watchOS)
                let drainDelay: Duration = .milliseconds(250)
                #else
                let drainDelay: Duration = .milliseconds(50)
                #endif
                self.finishTask = Task { @MainActor in
                    do { try await Task.sleep(for: drainDelay) }
                    catch { return }
                    guard !Task.isCancelled, self.player == nil, !self.isPlaying, !self.isPreparing else { return }
                    self.finishTask = nil
                    #if os(watchOS)
                    try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
                    #endif
                    self.lastFinishedID = finishedID
                    self.lastFinishedAutomatic = wasAuto
                    self.finishedSequence += 1
                }
            } else {
                try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
                if !flag {
                    self.error = "Kokoro speech audio stopped before it finished."
                }
            }
        }
    }

    #if os(watchOS)
    private static func download(_ id: String) async throws -> Data {
        if WatchDirectAPI.current != nil,
           let directAudio = try? await WatchDirectAPI.kokoroAudio(id: id) {
            return directAudio
        }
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
                try await Task.sleep(for: .milliseconds(350))
                continue
            }
            guard !bytes.isEmpty, audio.count + bytes.count <= 10_000_000,
                  chunk.next == 0 || chunk.next == offset + bytes.count else {
                throw WalkError(message: "Invalid Kokoro speech audio.")
            }
            audio.append(bytes)
            if chunk.next == 0 { return audio }
            offset = chunk.next
        }
        throw WalkError(message: "Kokoro took too long to prepare the audio.")
    }
    #endif
}
