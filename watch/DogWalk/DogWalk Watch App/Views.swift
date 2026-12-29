import SwiftUI

private let useMiles = Locale.current.measurementSystem != .metric

struct RootView: View {
    @EnvironmentObject private var walk: WalkManager

    var body: some View {
        Group {
            switch walk.phase {
            case .ready: StartView()
            case .starting: ProgressView("Starting…")
            case .walking, .paused: LiveView()
            case .saving: ProgressView("Saving…")
            case .done: SummaryView()
            }
        }
        .alert("Dog Walk", isPresented: Binding(
            get: { walk.problem != nil }, set: { if !$0 { walk.problem = nil } })) {
            Button("OK") {}
        } message: {
            Text(walk.problem ?? "")
        }
    }
}

struct StartView: View {
    @EnvironmentObject private var walk: WalkManager

    var body: some View {
        Button {
            Task { await walk.start() }
        } label: {
            VStack(spacing: 8) {
                Image(systemName: "pawprint.fill").font(.system(size: 44))
                Text("Start Dog Walk").font(.headline)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .buttonStyle(.borderedProminent)
        .buttonBorderShape(.roundedRectangle(radius: 28))
        .padding(.horizontal, 4)
    }
}

struct LiveView: View {
    private enum Page { case controls, metrics }
    @State private var page = Page.metrics

    var body: some View {
        TabView(selection: $page) {
            ControlsView(showMetrics: { page = .metrics }).tag(Page.controls)
            MetricsView().tag(Page.metrics)
        }
    }
}

struct MetricsView: View {
    @EnvironmentObject private var walk: WalkManager

    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text(WalkFormat.duration(walk.elapsed(at: context.date)))
                            .font(.system(.title, design: .rounded).monospacedDigit().weight(.semibold))
                            .foregroundStyle(.tint)
                        Spacer()
                        Text(status).font(.caption).foregroundStyle(.secondary)
                    }
                    Metric("Distance", WalkFormat.distance(walk.meters, miles: useMiles))
                    Metric("Moving pace", WalkFormat.pace(
                        meters: walk.meters, movingTime: walk.tracker.movingTime, miles: useMiles))
                    Metric("Sniff stops", walk.tracker.hasReadings ? "\(walk.tracker.sniffStops)" : "--")
                    Metric("Heart rate", walk.heartRate.map { "\(Int($0.rounded())) bpm" } ?? "--")
                    Metric("Active calories", "\(Int(walk.calories.rounded()))")
                }
                .padding(.horizontal, 4)
            }
        }
    }

    private var status: String {
        if walk.phase == .paused { return "Paused" }
        if !walk.tracker.hasReadings { return "Finding GPS" }
        return walk.tracker.isStopped ? "Sniffing" : "Walking"
    }
}

struct ControlsView: View {
    @EnvironmentObject private var walk: WalkManager
    @State private var confirmingEnd = false
    var showMetrics: () -> Void

    var body: some View {
        VStack(spacing: 10) {
            Button {
                if walk.phase == .paused { walk.resume() } else { walk.pause() }
                showMetrics()
            } label: {
                Label(walk.phase == .paused ? "Resume" : "Pause",
                      systemImage: walk.phase == .paused ? "play.fill" : "pause.fill")
            }
            Button(role: .destructive) { confirmingEnd = true } label: {
                Label("End", systemImage: "xmark")
            }
        }
        .confirmationDialog("End this walk?", isPresented: $confirmingEnd) {
            Button("Save") { walk.save() }
            Button("Discard", role: .destructive) { walk.discard() }
            Button("Keep walking", role: .cancel) {}
        }
    }
}

struct SummaryView: View {
    @EnvironmentObject private var walk: WalkManager

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 6) {
                Label("Walk saved", systemImage: "pawprint.fill").font(.headline).foregroundStyle(.tint)
                if let s = walk.summary {
                    Metric("Time", WalkFormat.duration(s.time))
                    Metric("Distance", WalkFormat.distance(s.meters, miles: useMiles))
                    if s.tracker.hasReadings {
                        Metric("Moving time", WalkFormat.duration(s.tracker.movingTime))
                        Metric("Moving pace", WalkFormat.pace(
                            meters: s.meters, movingTime: s.tracker.movingTime, miles: useMiles))
                        Metric("Sniff stops", "\(s.tracker.sniffStops)")
                        Metric("Sniffing time", WalkFormat.duration(s.tracker.stoppedTime))
                    }
                    if let bpm = s.averageHeartRate { Metric("Average heart rate", "\(Int(bpm.rounded())) bpm") }
                    Metric("Active calories", "\(Int(s.calories.rounded()))")
                }
                Button("Done") { walk.dismissSummary() }.padding(.top, 6)
            }
            .padding(.horizontal, 4)
        }
    }
}

private struct Metric: View {
    let name: String
    let value: String

    init(_ name: String, _ value: String) {
        self.name = name
        self.value = value
    }

    var body: some View {
        HStack(alignment: .firstTextBaseline) {
            Text(name).font(.caption).foregroundStyle(.secondary)
            Spacer()
            Text(value).font(.system(.body, design: .rounded).monospacedDigit())
        }
        .accessibilityElement(children: .combine)
    }
}
