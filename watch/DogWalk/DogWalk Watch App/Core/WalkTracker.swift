import Foundation

/// One GPS reading, without CoreLocation types so this file can be tested anywhere.
struct WalkSample {
    var time: Date
    var latitude: Double
    var longitude: Double
    /// Meters; negative means the reading is invalid.
    var accuracy: Double
    /// Meters per second; negative means unknown.
    var speed: Double
}

/// Splits a walk into moving time and sniff stops.
///
/// A slow stretch counts as a stop once it lasts `stopAfter`; a stop ends after `resumeAfter` of steady movement,
/// so one jumpy GPS reading neither creates a stop nor splits one in two.
struct WalkTracker: Codable, Equatable {
    static let movingSpeed = 0.5            // m/s, about 1.1 mph
    static let stopAfter: TimeInterval = 10
    static let resumeAfter: TimeInterval = 3
    static let worstAccuracy = 50.0         // m
    static let trustSpeedFor: TimeInterval = 5

    private(set) var sniffStops = 0
    private(set) var isStopped = false
    private(set) var hasReadings = false

    private var settledMoving: TimeInterval = 0
    private var settledStopped: TimeInterval = 0
    /// Time that disagrees with the current state but isn't yet long enough to change it.
    private var pending: TimeInterval = 0
    private var hasMoved = false

    private struct Fix: Codable, Equatable {
        var time: Date
        var latitude: Double
        var longitude: Double
    }
    private var last: Fix?

    var movingTime: TimeInterval { settledMoving + (isStopped ? 0 : pending) }
    var stoppedTime: TimeInterval { settledStopped + (isStopped ? pending : 0) }

    /// Call on pause and resume so the gap isn't counted as walking or sniffing.
    mutating func breakTrack() { last = nil }

    mutating func add(_ sample: WalkSample) {
        guard sample.accuracy >= 0, sample.accuracy <= Self.worstAccuracy else { return }
        let fix = Fix(time: sample.time, latitude: sample.latitude, longitude: sample.longitude)
        guard let previous = last else {
            last = fix
            return
        }
        let elapsed = fix.time.timeIntervalSince(previous.time)
        guard elapsed > 0 else { return }   // late or repeated reading
        last = fix
        hasReadings = true

        // A speed describes the moment it was taken; across a longer gap, the ground covered says more.
        let speed = sample.speed >= 0 && elapsed <= Self.trustSpeedFor
            ? sample.speed
            : Self.meters(previous, fix) / elapsed
        record(elapsed, moving: speed >= Self.movingSpeed)
    }

    private mutating func record(_ elapsed: TimeInterval, moving: Bool) {
        if moving == !isStopped {
            // Still in the same state: the pending blip belonged to it after all.
            if isStopped { settledStopped += elapsed + pending } else { settledMoving += elapsed + pending }
            pending = 0
            if moving { hasMoved = true }
            return
        }
        pending += elapsed
        guard pending >= (moving ? Self.resumeAfter : Self.stopAfter) else { return }
        if moving {
            settledMoving += pending
            hasMoved = true
        } else {
            settledStopped += pending
            if hasMoved { sniffStops += 1 }   // standing at the front door isn't a sniff stop
        }
        pending = 0
        isStopped = !moving
    }

    private static func meters(_ a: Fix, _ b: Fix) -> Double {
        let radians = Double.pi / 180
        let north = (b.latitude - a.latitude) * radians
        let east = (b.longitude - a.longitude) * radians * cos((a.latitude + b.latitude) / 2 * radians)
        return 6_371_000 * (north * north + east * east).squareRoot()
    }
}
