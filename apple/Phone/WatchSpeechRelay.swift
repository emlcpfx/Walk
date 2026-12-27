import Foundation
import UIKit

@MainActor private final class WatchSpeechBackgroundGuard {
    static let shared = WatchSpeechBackgroundGuard()
    private var taskID: UIBackgroundTaskIdentifier = .invalid
    private var idleTask: Task<Void, Never>?

    func hold() {
        idleTask?.cancel()
        idleTask = nil
        if taskID == .invalid {
            taskID = UIApplication.shared.beginBackgroundTask(withName: "Walk Watch Kokoro Speech") { [weak self] in
                Task { @MainActor in self?.endNow() }
            }
        }
        scheduleRelease()
    }

    func releaseSoon() {
        guard taskID != .invalid else { return }
        scheduleRelease()
    }

    private func scheduleRelease() {
        idleTask?.cancel()
        idleTask = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(30)) }
            catch { return }
            self?.endNow()
        }
    }

    private func endNow() {
        idleTask?.cancel()
        idleTask = nil
        guard taskID != .invalid else { return }
        let current = taskID
        taskID = .invalid
        UIApplication.shared.endBackgroundTask(current)
    }
}

actor WatchSpeechRelay {
    static let shared = WatchSpeechRelay()
    private var cache: [(id: String, data: Data)] = []
    private var inFlight: [String: Task<Data, Error>] = [:]

    func prewarm(_ id: String) async {
        guard UUID(uuidString: id) != nil else { return }
        guard cachedData(for: id) == nil, inFlight[id] == nil else { return }
        _ = await ensureJob(for: id)
    }

    func chunk(_ packet: [String: String]) async throws -> Data {
        guard UUID(uuidString: packet["token"] ?? "") != nil,
              let id = packet["id"], UUID(uuidString: id) != nil,
              let offset = Int(packet["offset"] ?? ""), offset >= 0 else {
            throw WalkError(message: "Invalid speech request.")
        }
        await WatchSpeechBackgroundGuard.shared.hold()

        let encoder = JSONEncoder()
        let audio: Data
        if let cached = cachedData(for: id) {
            audio = cached
        } else {
            let job = await ensureJob(for: id)
            let waited: Result<Data, Error>? = await withTaskGroup(of: Result<Data, Error>?.self) { group in
                group.addTask {
                    do { return .success(try await job.value) }
                    catch { return .failure(error) }
                }
                group.addTask {
                    do { try await Task.sleep(for: .milliseconds(3500)) }
                    catch { return nil }
                    return nil
                }
                let first = await group.next() ?? nil
                group.cancelAll()
                return first
            }
            guard let waited else {
                return try encoder.encode(WatchSpeechChunk(bytes: nil, next: 0))
            }
            audio = try waited.get()
        }

        guard offset < audio.count else { throw WalkError(message: "Invalid audio position.") }
        let end = min(offset + 16_384, audio.count)
        let next = end == audio.count ? 0 : end
        if next == 0 && inFlight.isEmpty {
            await WatchSpeechBackgroundGuard.shared.releaseSoon()
        }
        return try encoder.encode(WatchSpeechChunk(
            bytes: audio.subdata(in: offset..<end), next: next
        ))
    }

    private func cachedData(for id: String) -> Data? {
        cache.first(where: { $0.id == id })?.data
    }

    private func storeCache(id: String, data: Data) {
        cache.removeAll { $0.id == id }
        cache.append((id: id, data: data))
        if cache.count > 8 { cache.removeFirst(cache.count - 8) }
    }

    private func ensureJob(for id: String) async -> Task<Data, Error> {
        if let existing = inFlight[id] { return existing }
        await WatchSpeechBackgroundGuard.shared.hold()
        let desktop = PhoneAPI.base
        let voiceBridge = PhoneAPI.speechBridge(for: desktop)
        let job = Task<Data, Error> {
            do {
                let audio = try await Self.prepare(id, desktop: desktop, voiceBridge: voiceBridge)
                self.finishJob(id: id, audio: audio)
                return audio
            } catch {
                self.finishJob(id: id, audio: nil)
                throw error
            }
        }
        inFlight[id] = job
        return job
    }

    private func finishJob(id: String, audio: Data?) {
        if let audio {
            storeCache(id: id, data: audio)
        }
        inFlight.removeValue(forKey: id)
        if inFlight.isEmpty {
            Task { await WatchSpeechBackgroundGuard.shared.releaseSoon() }
        }
    }

    private static func prepare(_ id: String, desktop: URL, voiceBridge: URL) async throws -> Data {
        let answer = desktop.appendingPathComponent("api/wrist").appendingPathComponent(id)
        var text = ""
        var offset = 0
        repeat {
            try Task.checkCancellation()
            let url = answer.appending(queryItems: [.init(name: "offset", value: String(offset))])
            let page = try JSONDecoder().decode(Page.self, from: await PhoneAPI.request(url))
            guard page.next == 0 || page.next > offset else { throw WalkError(message: "Invalid answer position.") }
            text += page.body
            guard text.unicodeScalars.count <= 32_000 else { throw WalkError(message: "This answer is too long for Kokoro playback.") }
            offset = page.next
        } while offset > 0
        return try await PhoneAPI.kokoroAudio(text, on: voiceBridge)
    }
}
