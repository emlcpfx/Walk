import SwiftUI

struct LiveFeedCard: View {
    let active: Answer?
    @Binding var pocketWalkMode: Bool
    let isListening: Bool
    let isRecording: Bool
    let isSending: Bool
    let isPreparing: Bool
    let isPlaying: Bool
    let isPaused: Bool
    let speakerError: String?
    let quickDraft: String
    let quickStatus: String
    let queuedCount: Int
    let playButtonTitle: String
    let playButtonIcon: String
    let rateLabel: String
    let onToggleMic: () -> Void
    let onTogglePlay: () -> Void
    let onSkipBackward: () -> Void
    let onCycleRate: () -> Void
    let onNext: () -> Void

    private var statusIcon: String {
        if speakerError != nil { return "exclamationmark.triangle.fill" }
        if isListening { return "mic.fill" }
        if isSending { return "paperplane.fill" }
        if isPlaying { return "waveform" }
        if isPaused { return "pause.circle.fill" }
        return "dot.radiowaves.left.and.right"
    }

    private var statusColor: Color {
        if speakerError != nil { return .orange }
        if isListening || isPlaying || pocketWalkMode { return .green }
        return .secondary
    }

    private var statusText: String {
        if isListening {
            return isRecording ? "Listening — reply + “send reply”, or “next”" : "Starting microphone…"
        }
        if isSending { return "Sending reply…" }
        if speakerError != nil { return "Audio blocked" }
        if isPreparing { return "Preparing Kokoro audio…" }
        if isPlaying { return "Playing agent recap" }
        if isPaused { return "Paused — say “resume” or tap Play" }
        return pocketWalkMode ? "Live Feed — waiting for agent recaps" : "Live Feed paused"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Image(systemName: statusIcon)
                    .foregroundStyle(statusColor)
                    .symbolEffect(.pulse, isActive: isListening || isPlaying)
                Text(statusText)
                    .font(.subheadline.weight(.semibold))
                    .lineLimit(2)
                Spacer(minLength: 8)
                Toggle("Live Feed", isOn: $pocketWalkMode)
                    .labelsHidden()
                    .tint(.green)
                    .accessibilityLabel("Live agent audio feed")
            }

            if let active {
                HStack(spacing: 6) {
                    if let provider = active.provider, !provider.isEmpty {
                        Text(provider.capitalized)
                            .font(.caption2.weight(.semibold))
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2)
                            .background(Color.accentColor.opacity(0.15), in: Capsule())
                    }
                    Text(active.project ?? active.title)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                    if queuedCount > 0 {
                        Spacer()
                        Text("+\(queuedCount) queued")
                            .font(.caption2.weight(.medium))
                            .foregroundStyle(.secondary)
                    }
                }
            }

            if !quickDraft.isEmpty {
                Text(quickDraft)
                    .font(.callout)
                    .padding(8)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color.secondary.opacity(0.1), in: RoundedRectangle(cornerRadius: 8))
            }

            if let speakerError {
                Text(speakerError)
                    .font(.caption)
                    .foregroundStyle(.orange)
            } else if !quickStatus.isEmpty {
                Text(quickStatus)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            if let active {
                HStack(spacing: 10) {
                    Button(isListening ? "Stop mic" : "Reply",
                           systemImage: isListening ? "stop.circle.fill" : "mic.fill",
                           action: onToggleMic)
                        .buttonStyle(.borderedProminent)
                        .controlSize(.small)
                        .disabled(isSending)

                    Button(playButtonTitle, systemImage: playButtonIcon, action: onTogglePlay)
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                        .disabled(isListening)

                    if isPlaying || isPaused {
                        Button("Skip back 10 seconds", systemImage: "gobackward.10", action: onSkipBackward)
                            .labelStyle(.iconOnly)
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                        Button("Playback speed \(rateLabel)", action: onCycleRate)
                            .font(.caption.monospacedDigit().weight(.medium))
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                            .accessibilityLabel("Playback speed \(rateLabel)")
                    }

                    if queuedCount > 0 {
                        Button("Next", systemImage: "forward.fill", action: onNext)
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                    }

                    Spacer(minLength: 4)
                    NavigationLink("Thread", value: active)
                        .font(.footnote)
                }
            }
        }
        .padding(.vertical, 4)
    }
}
