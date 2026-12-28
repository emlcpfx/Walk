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

    @Namespace private var dockNamespace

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
        if #available(iOS 26, *) {
            GlassEffectContainer(spacing: 12) {
                dockContent(useGlassButtons: true)
                    .padding()
                    .glassEffect(.regular.interactive(), in: .rect(cornerRadius: 24))
                    .glassEffectID(dockMorphID, in: dockNamespace)
            }
            .padding(.horizontal)
            .padding(.bottom, 8)
            .animation(.snappy, value: dockMorphID)
        } else {
            dockContent(useGlassButtons: false)
                .padding()
                .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 24))
                .padding(.horizontal)
                .padding(.bottom, 8)
        }
    }

    private var dockMorphID: String {
        if isListening { return "listening" }
        if isPlaying { return "playing" }
        if isPreparing { return "preparing" }
        return "idle"
    }

    private func dockContent(useGlassButtons: Bool) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Label {
                    Text(statusText)
                        .font(.subheadline.bold())
                        .lineLimit(2)
                } icon: {
                    Image(systemName: statusIcon)
                        .foregroundStyle(statusColor)
                        .symbolEffect(.pulse, isActive: isListening || isPlaying)
                }
                Spacer(minLength: 8)
                Toggle("Live Feed", isOn: $pocketWalkMode)
                    .labelsHidden()
                    .tint(.green)
                    .accessibilityLabel("Live agent audio feed")
            }

            if let active {
                HStack(spacing: 8) {
                    if let providerLabel = WalkProvider.displayName(active.provider) {
                        Text(providerLabel)
                            .font(.caption.bold())
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(.tint.opacity(0.16), in: Capsule())
                    }
                    Text(active.project ?? active.title)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                    if queuedCount > 0 {
                        Spacer()
                        Text("+\(queuedCount) queued")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            }

            if !quickDraft.isEmpty {
                Text(quickDraft)
                    .font(.callout)
                    .padding(10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(.secondary.opacity(0.12), in: RoundedRectangle(cornerRadius: 12))
            }

            if let speakerError {
                Text(speakerError)
                    .font(.footnote)
                    .foregroundStyle(.orange)
            } else if !quickStatus.isEmpty {
                Text(quickStatus)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }

            if let active {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 10) {
                        dockButtons(active: active, useGlassButtons: useGlassButtons)
                    }
                    VStack(alignment: .leading, spacing: 8) {
                        HStack(spacing: 10) {
                            primaryButtons(active: active, useGlassButtons: useGlassButtons)
                        }
                        HStack(spacing: 10) {
                            secondaryButtons(active: active, useGlassButtons: useGlassButtons)
                        }
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func dockButtons(active: Answer, useGlassButtons: Bool) -> some View {
        primaryButtons(active: active, useGlassButtons: useGlassButtons)
        secondaryButtons(active: active, useGlassButtons: useGlassButtons)
        Spacer(minLength: 4)
        NavigationLink("Thread", value: active)
            .font(.footnote.bold())
            .frame(minWidth: 44, minHeight: 44)
    }

    @ViewBuilder
    private func primaryButtons(active: Answer, useGlassButtons: Bool) -> some View {
        if #available(iOS 26, *), useGlassButtons {
            Button(isListening ? "Stop mic" : "Reply",
                   systemImage: isListening ? "stop.circle.fill" : "mic.fill",
                   action: onToggleMic)
                .buttonStyle(.glassProminent)
                .frame(minWidth: 44, minHeight: 44)
                .disabled(isSending)

            Button(playButtonTitle, systemImage: playButtonIcon, action: onTogglePlay)
                .buttonStyle(.glass)
                .frame(minWidth: 44, minHeight: 44)
                .disabled(isListening)
        } else {
            Button(isListening ? "Stop mic" : "Reply",
                   systemImage: isListening ? "stop.circle.fill" : "mic.fill",
                   action: onToggleMic)
                .buttonStyle(.borderedProminent)
                .frame(minWidth: 44, minHeight: 44)
                .disabled(isSending)

            Button(playButtonTitle, systemImage: playButtonIcon, action: onTogglePlay)
                .buttonStyle(.bordered)
                .frame(minWidth: 44, minHeight: 44)
                .disabled(isListening)
        }
    }

    @ViewBuilder
    private func secondaryButtons(active: Answer, useGlassButtons: Bool) -> some View {
        if isPlaying || isPaused {
            Button("Skip back 10 seconds", systemImage: "gobackward.10", action: onSkipBackward)
                .labelStyle(.iconOnly)
                .buttonStyle(.bordered)
                .frame(minWidth: 44, minHeight: 44)
                .accessibilityLabel("Skip back 10 seconds")

            Button("Playback speed \(rateLabel)", action: onCycleRate)
                .font(.footnote.monospacedDigit().bold())
                .buttonStyle(.bordered)
                .frame(minWidth: 44, minHeight: 44)
                .accessibilityLabel("Playback speed \(rateLabel)")
        }

        if queuedCount > 0 {
            Button("Next", systemImage: "forward.fill", action: onNext)
                .buttonStyle(.bordered)
                .frame(minWidth: 44, minHeight: 44)
        }
    }
}
