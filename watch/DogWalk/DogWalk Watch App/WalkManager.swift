import CoreLocation
import HealthKit

/// Runs one dog walk and saves it to Health.
///
/// The walk is saved as "Other", never as a walking workout: Apple's cardio fitness estimate and walking pace trends
/// draw on walking, running and hiking workouts, and stop-and-sniff walks would pull both down.
@MainActor
final class WalkManager: NSObject, ObservableObject {
    enum Phase { case ready, starting, walking, paused, saving, done }

    struct Summary {
        var time: TimeInterval
        var meters: Double
        var calories: Double
        var averageHeartRate: Double?
        var tracker: WalkTracker
    }

    @Published private(set) var phase = Phase.ready
    @Published private(set) var tracker = WalkTracker()
    @Published private(set) var meters = 0.0
    @Published private(set) var calories = 0.0
    @Published private(set) var heartRate: Double?
    @Published private(set) var summary: Summary?
    @Published var problem: String?

    private let store = HKHealthStore()
    private let location = CLLocationManager()
    private var session: HKWorkoutSession?
    private var builder: HKLiveWorkoutBuilder?
    private var lastBackup = Date.distantPast

    private static let backupKey = "walkInProgress"
    private static let distanceType = HKQuantityType(.distanceWalkingRunning)
    private static let energyType = HKQuantityType(.activeEnergyBurned)
    private static let heartType = HKQuantityType(.heartRate)
    private static let perMinute = HKUnit.count().unitDivided(by: .minute())

    override init() {
        super.init()
        location.delegate = self
        location.desiredAccuracy = kCLLocationAccuracyBest
        location.activityType = .fitness
    }

    func elapsed(at date: Date) -> TimeInterval { builder?.elapsedTime(at: date) ?? 0 }

    // MARK: Controls

    func start() async {
        guard phase == .ready else { return }
        phase = .starting
        guard HKHealthStore.isHealthDataAvailable() else {
            return fail("Health isn't available on this watch.")
        }
        do {
            try await store.requestAuthorization(
                toShare: [HKQuantityType.workoutType(), HKSeriesType.workoutRoute(), Self.distanceType, Self.energyType],
                read: [Self.distanceType, Self.energyType, Self.heartType])
            guard store.authorizationStatus(for: HKQuantityType.workoutType()) == .sharingAuthorized else {
                return fail("Allow Dog Walk to save workouts: Settings → Health → Apps on the watch.")
            }

            let configuration = HKWorkoutConfiguration()
            configuration.activityType = .other
            configuration.locationType = .outdoor
            let session = try HKWorkoutSession(healthStore: store, configuration: configuration)
            tracker = WalkTracker()
            meters = 0
            calories = 0
            heartRate = nil
            attach(session, configuration: configuration)

            let now = Date()
            session.startActivity(with: now)
            try await builder?.beginCollection(at: now)
            phase = .walking
            startLocation()
        } catch {
            session?.end()
            detach()
            fail("Couldn't start: \(error.localizedDescription)")
        }
    }

    func pause() { session?.pause() }
    func resume() { session?.resume() }

    func save() {
        guard phase == .walking || phase == .paused else { return }
        phase = .saving
        location.stopUpdatingLocation()
        // Saving continues in the session delegate once the sensors have stopped.
        session?.stopActivity(with: Date())
    }

    func discard() {
        guard phase == .walking || phase == .paused else { return }
        location.stopUpdatingLocation()
        let (oldSession, oldBuilder) = (session, builder)
        detach()
        oldBuilder?.discardWorkout()
        oldSession?.end()
        phase = .ready
    }

    func dismissSummary() {
        summary = nil
        phase = .ready
    }

    /// watchOS relaunches the app if it crashes mid-walk; pick the same walk back up.
    func recover() async {
        do {
            guard phase == .ready, let session = try await store.recoverActiveWorkoutSession() else { return }
            attach(session, configuration: session.workoutConfiguration)
            if let data = UserDefaults.standard.data(forKey: Self.backupKey),
               var saved = try? JSONDecoder().decode(WalkTracker.self, from: data) {
                saved.breakTrack()
                tracker = saved
            }
            refreshTotals()
            phase = session.state == .paused ? .paused : .walking
            startLocation()
        } catch {
            problem = "Couldn't pick up the last walk: \(error.localizedDescription)"
        }
    }

    // MARK: Session plumbing

    private func attach(_ session: HKWorkoutSession, configuration: HKWorkoutConfiguration) {
        let builder = session.associatedWorkoutBuilder()
        let source = HKLiveWorkoutDataSource(healthStore: store, workoutConfiguration: configuration)
        // "Other" doesn't collect distance unless asked.
        source.enableCollection(for: Self.distanceType, predicate: nil)
        builder.dataSource = source
        session.delegate = self
        builder.delegate = self
        self.session = session
        self.builder = builder
    }

    private func detach() {
        location.stopUpdatingLocation()
        session?.delegate = nil
        builder?.delegate = nil
        session = nil
        builder = nil
        UserDefaults.standard.removeObject(forKey: Self.backupKey)
    }

    private func fail(_ message: String) {
        problem = message
        phase = .ready
    }

    private func startLocation() {
        if location.authorizationStatus == .notDetermined {
            location.requestWhenInUseAuthorization()   // updates start from the delegate once answered
        } else {
            location.startUpdatingLocation()
        }
    }

    private func finish(at end: Date) async {
        guard let session, let builder else { return }
        phase = .saving
        location.stopUpdatingLocation()
        do {
            try await builder.endCollection(at: end)
            refreshTotals()
            var metadata: [String: Any] = [
                HKMetadataKeyWorkoutBrandName: "Dog Walk",
                HKMetadataKeyIndoorWorkout: false,
            ]
            if tracker.hasReadings {
                metadata["DogWalkSniffStops"] = tracker.sniffStops
                metadata["DogWalkMovingSeconds"] = tracker.movingTime.rounded()
                metadata["DogWalkStoppedSeconds"] = tracker.stoppedTime.rounded()
            }
            try await builder.addMetadata(metadata)
            try await builder.finishWorkout()
            summary = Summary(
                time: builder.elapsedTime, meters: meters, calories: calories,
                averageHeartRate: builder.statistics(for: Self.heartType)?
                    .averageQuantity()?.doubleValue(for: Self.perMinute),
                tracker: tracker)
            phase = .done
        } catch {
            fail("The walk wasn't saved: \(error.localizedDescription)")
        }
        detach()
        session.end()
    }

    private func refreshTotals() {
        guard let builder else { return }
        meters = builder.statistics(for: Self.distanceType)?.sumQuantity()?.doubleValue(for: .meter()) ?? meters
        calories = builder.statistics(for: Self.energyType)?.sumQuantity()?.doubleValue(for: .kilocalorie()) ?? calories
        heartRate = builder.statistics(for: Self.heartType)?
            .mostRecentQuantity()?.doubleValue(for: Self.perMinute) ?? heartRate
    }

    private func sessionChanged(to state: HKWorkoutSessionState, at date: Date) async {
        guard session != nil else { return }
        switch state {
        case .running:
            tracker.breakTrack()
            if phase == .paused { phase = .walking }
        case .paused:
            tracker.breakTrack()
            if phase == .walking { phase = .paused }
        case .stopped:
            await finish(at: date)
        case .ended where phase != .saving:
            await finish(at: date)   // ended by the system, such as another workout starting
        default:
            break
        }
    }

    private func add(_ locations: [CLLocation]) async {
        guard phase == .walking else { return }
        for place in locations {
            tracker.add(WalkSample(
                time: place.timestamp, latitude: place.coordinate.latitude, longitude: place.coordinate.longitude,
                accuracy: place.horizontalAccuracy, speed: place.speed))
        }
        if Date().timeIntervalSince(lastBackup) > 10 {
            lastBackup = Date()
            UserDefaults.standard.set(try? JSONEncoder().encode(tracker), forKey: Self.backupKey)
        }
        let good = locations.filter { (0...WalkTracker.worstAccuracy).contains($0.horizontalAccuracy) }
        guard !good.isEmpty else { return }
        // Created on first use, since finishing an empty route is an error; it is finished together with the workout.
        let route = builder?.seriesBuilder(for: HKSeriesType.workoutRoute()) as? HKWorkoutRouteBuilder
        // Without permission to save routes this fails; the walk itself still saves.
        try? await route?.insertRouteData(good)
    }
}

extension WalkManager: HKWorkoutSessionDelegate {
    nonisolated func workoutSession(_ workoutSession: HKWorkoutSession, didChangeTo toState: HKWorkoutSessionState,
                                    from fromState: HKWorkoutSessionState, date: Date) {
        Task { @MainActor in await self.sessionChanged(to: toState, at: date) }
    }

    nonisolated func workoutSession(_ workoutSession: HKWorkoutSession, didFailWithError error: Error) {
        Task { @MainActor in
            guard self.session != nil, self.phase != .saving else { return }
            await self.finish(at: Date())   // keep what was recorded so far
        }
    }
}

extension WalkManager: HKLiveWorkoutBuilderDelegate {
    nonisolated func workoutBuilder(_ workoutBuilder: HKLiveWorkoutBuilder,
                                    didCollectDataOf collectedTypes: Set<HKSampleType>) {
        Task { @MainActor in self.refreshTotals() }
    }

    nonisolated func workoutBuilderDidCollectEvent(_ workoutBuilder: HKLiveWorkoutBuilder) {}
}

extension WalkManager: CLLocationManagerDelegate {
    nonisolated func locationManager(_ manager: CLLocationManager, didUpdateLocations locations: [CLLocation]) {
        Task { @MainActor in await self.add(locations) }
    }

    nonisolated func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        Task { @MainActor in
            if self.phase == .walking { self.location.startUpdatingLocation() }
        }
    }

    // Losing GPS for a while is normal; stops just aren't counted meanwhile.
    nonisolated func locationManager(_ manager: CLLocationManager, didFailWithError error: Error) {}
}
