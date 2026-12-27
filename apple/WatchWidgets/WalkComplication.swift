import SwiftUI
import WidgetKit

@main struct WalkWatchWidgets: WidgetBundle {
    var body: some Widget {
        WalkComplication()
    }
}

struct WalkComplicationEntry: TimelineEntry {
    let date: Date
}

struct WalkComplicationProvider: TimelineProvider {
    func placeholder(in context: Context) -> WalkComplicationEntry {
        WalkComplicationEntry(date: .now)
    }

    func getSnapshot(in context: Context, completion: @escaping (WalkComplicationEntry) -> Void) {
        completion(WalkComplicationEntry(date: .now))
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<WalkComplicationEntry>) -> Void) {
        completion(Timeline(entries: [WalkComplicationEntry(date: .now)], policy: .never))
    }
}

struct WalkComplicationView: View {
    @Environment(\.widgetFamily) private var family

    var body: some View {
        Group {
            switch family {
            case .accessoryCircular:
                ZStack {
                    AccessoryWidgetBackground()
                    Image(systemName: "waveform")
                        .font(.title3.bold())
                        .widgetAccentable()
                }
            case .accessoryCorner:
                Image(systemName: "waveform")
                    .font(.title3.bold())
                    .widgetAccentable()
                    .widgetLabel {
                        Text("Walk")
                    }
            case .accessoryRectangular:
                VStack(alignment: .leading, spacing: 2) {
                    Label("Walk", systemImage: "waveform")
                        .font(.headline)
                        .widgetAccentable()
                    Text("Tap to listen & reply")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            case .accessoryInline:
                Label("Walk", systemImage: "waveform")
            default:
                Image(systemName: "waveform")
                    .widgetAccentable()
            }
        }
        .widgetURL(URL(string: "walk://queue"))
        .containerBackground(.fill.tertiary, for: .widget)
    }
}

struct WalkComplication: Widget {
    let kind = "WalkComplication"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: WalkComplicationProvider()) { _ in
            WalkComplicationView()
        }
        .configurationDisplayName("Walk")
        .description("Launch Walk and open your agent voice queue.")
        .supportedFamilies([.accessoryCircular, .accessoryCorner, .accessoryRectangular, .accessoryInline])
    }
}
