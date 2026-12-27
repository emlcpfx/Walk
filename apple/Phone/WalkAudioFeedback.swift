import AVFoundation
import Foundation
import UIKit

@MainActor final class WalkEarcon {
    static let shared = WalkEarcon()

    enum Tone {
        case micReady
        case sent
        case micClosed
        case attention
    }

    private var player: AVAudioPlayer?
    private var cache: [Tone: Data] = [:]

    var isEnabled: Bool {
        if UserDefaults.standard.object(forKey: "walkEarconsEnabled") == nil { return true }
        return UserDefaults.standard.bool(forKey: "walkEarconsEnabled")
    }

    func play(_ tone: Tone) {
        switch tone {
        case .micReady:
            UIImpactFeedbackGenerator(style: .light).impactOccurred()
        case .sent:
            UINotificationFeedbackGenerator().notificationOccurred(.success)
        case .micClosed:
            UIImpactFeedbackGenerator(style: .soft).impactOccurred()
        case .attention:
            UINotificationFeedbackGenerator().notificationOccurred(.warning)
        }
        guard isEnabled else { return }
        let data = cache[tone] ?? Self.synthesize(tone)
        cache[tone] = data
        do {
            let p = try AVAudioPlayer(data: data)
            p.volume = tone == .attention ? 0.45 : 0.28
            p.prepareToPlay()
            p.play()
            player = p
        } catch {
            // Audio session may be inactive; haptic already fired.
        }
    }

    private static func synthesize(_ tone: Tone) -> Data {
        let notes: [(freq: Double, duration: Double, gap: Double)]
        switch tone {
        case .micReady:
            notes = [(523.25, 0.055, 0.02), (659.25, 0.075, 0.0)]
        case .sent:
            notes = [(587.33, 0.06, 0.02), (880.0, 0.09, 0.0)]
        case .micClosed:
            notes = [(493.88, 0.065, 0.02), (369.99, 0.085, 0.0)]
        case .attention:
            notes = [(440.0, 0.08, 0.04), (329.63, 0.08, 0.04), (440.0, 0.11, 0.0)]
        }
        let sampleRate = 24_000
        var samples: [Int16] = []
        for note in notes {
            let count = Int(note.duration * Double(sampleRate))
            let fade = max(1, Int(0.012 * Double(sampleRate)))
            for i in 0..<count {
                let t = Double(i) / Double(sampleRate)
                var env = 1.0
                if i < fade {
                    env = 0.5 - 0.5 * cos(.pi * Double(i) / Double(fade))
                } else if i > count - fade {
                    env = 0.5 - 0.5 * cos(.pi * Double(count - i) / Double(fade))
                }
                let wave = sin(2.0 * .pi * note.freq * t) * 0.85 + sin(4.0 * .pi * note.freq * t) * 0.15
                let value = max(-1.0, min(1.0, wave * env * 0.65))
                samples.append(Int16(value * Double(Int16.max)))
            }
            let gapCount = Int(note.gap * Double(sampleRate))
            if gapCount > 0 {
                samples.append(contentsOf: repeatElement(Int16(0), count: gapCount))
            }
        }
        return makeWAV(samples: samples, sampleRate: sampleRate)
    }

    private static func makeWAV(samples: [Int16], sampleRate: Int) -> Data {
        let dataSize = UInt32(samples.count * MemoryLayout<Int16>.size)
        let chunkSize = 36 + dataSize
        var wav = Data(capacity: Int(44 + dataSize))
        wav.append(contentsOf: "RIFF".utf8)
        wav.append(littleEndian: chunkSize)
        wav.append(contentsOf: "WAVE".utf8)
        wav.append(contentsOf: "fmt ".utf8)
        wav.append(littleEndian: UInt32(16))
        wav.append(littleEndian: UInt16(1)) // PCM
        wav.append(littleEndian: UInt16(1)) // Mono
        wav.append(littleEndian: UInt32(sampleRate))
        wav.append(littleEndian: UInt32(sampleRate * 2))
        wav.append(littleEndian: UInt16(2))
        wav.append(littleEndian: UInt16(16))
        wav.append(contentsOf: "data".utf8)
        wav.append(littleEndian: dataSize)
        samples.withUnsafeBufferPointer { buf in
            wav.append(UnsafeBufferPointer(start: UnsafeRawPointer(buf.baseAddress!).assumingMemoryBound(to: UInt8.self),
                                           count: Int(dataSize)))
        }
        return wav
    }
}

private extension Data {
    mutating func append<T: FixedWidthInteger>(littleEndian value: T) {
        var le = value.littleEndian
        Swift.withUnsafeBytes(of: &le) { append(contentsOf: $0) }
    }
}
