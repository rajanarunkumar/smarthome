import XCTest
@testable import WalkCore

final class WalkTrackerTests: XCTestCase {
    private var tracker = WalkTracker()
    private var clock = Date(timeIntervalSince1970: 0)
    private var latitude = 33.0

    override func setUp() {
        tracker = WalkTracker()
        clock = Date(timeIntervalSince1970: 0)
        latitude = 33.0
        send(speed: 0)   // first fix only sets the starting point
    }

    private func send(speed: Double, after seconds: Double = 0, reportSpeed: Bool = true, accuracy: Double = 5) {
        clock += seconds
        latitude += speed * seconds / 6_371_000 * 180 / .pi
        tracker.add(WalkSample(time: clock, latitude: latitude, longitude: -96, accuracy: accuracy,
                               speed: reportSpeed ? speed : -1))
    }

    private func go(_ speed: Double, for seconds: Int, reportSpeed: Bool = true) {
        for _ in 0..<seconds { send(speed: speed, after: 1, reportSpeed: reportSpeed) }
    }

    func testSteadyWalkHasNoStops() {
        go(1.3, for: 600)
        XCTAssertEqual(tracker.sniffStops, 0)
        XCTAssertEqual(tracker.movingTime, 600, accuracy: 0.01)
        XCTAssertEqual(tracker.stoppedTime, 0)
    }

    func testCountsStopsAndSplitsTime() {
        for _ in 0..<3 { go(1.3, for: 60); go(0, for: 30) }
        XCTAssertEqual(tracker.sniffStops, 3)
        XCTAssertEqual(tracker.movingTime, 180, accuracy: 0.01)
        XCTAssertEqual(tracker.stoppedTime, 90, accuracy: 0.01)
        XCTAssertTrue(tracker.isStopped)
    }

    func testShortHesitationIsStillWalking() {
        go(1.3, for: 30); go(0, for: 8); go(1.3, for: 30)
        XCTAssertEqual(tracker.sniffStops, 0)
        XCTAssertEqual(tracker.movingTime, 68, accuracy: 0.01)
    }

    func testGPSJumpDoesNotSplitAStop() {
        go(1.3, for: 30); go(0, for: 20); go(1.5, for: 1); go(0, for: 20)
        XCTAssertEqual(tracker.sniffStops, 1)
        XCTAssertEqual(tracker.stoppedTime, 41, accuracy: 0.01)
    }

    func testStandingBeforeSettingOffIsNotASniffStop() {
        go(0, for: 60); go(1.3, for: 30)
        XCTAssertEqual(tracker.sniffStops, 0)
        XCTAssertEqual(tracker.stoppedTime, 60, accuracy: 0.01)
    }

    func testPauseIsNotCounted() {
        go(1.3, for: 30)
        tracker.breakTrack()
        send(speed: 0, after: 600)
        go(1.3, for: 30)
        XCTAssertEqual(tracker.movingTime, 60, accuracy: 0.01)
        XCTAssertEqual(tracker.stoppedTime, 0)
    }

    func testUnknownSpeedUsesDistance() {
        go(1.3, for: 60, reportSpeed: false); go(0, for: 30, reportSpeed: false)
        XCTAssertEqual(tracker.sniffStops, 1)
        XCTAssertEqual(tracker.movingTime, 60, accuracy: 0.01)
    }

    func testLongGapUsesDistanceNotTheMomentarySpeed() {
        go(1.3, for: 30)
        clock += 60
        latitude += 78.0 / 6_371_000 * 180 / .pi   // walked 78 m unseen, standing when GPS returned
        tracker.add(WalkSample(time: clock, latitude: latitude, longitude: -96, accuracy: 5, speed: 0))
        XCTAssertEqual(tracker.movingTime, 90, accuracy: 0.01)
    }

    func testBadAndOutOfOrderReadingsAreIgnored() {
        go(1.3, for: 30)
        let before = tracker
        tracker.add(WalkSample(time: clock + 1, latitude: 40, longitude: -96, accuracy: 200, speed: 0))
        tracker.add(WalkSample(time: clock + 1, latitude: 40, longitude: -96, accuracy: -1, speed: 0))
        tracker.add(WalkSample(time: clock - 5, latitude: latitude, longitude: -96, accuracy: 5, speed: 0))
        XCTAssertEqual(tracker, before)
    }

    func testSurvivesSavingAndLoading() throws {
        go(1.3, for: 30); go(0, for: 15)
        let copy = try JSONDecoder().decode(WalkTracker.self, from: JSONEncoder().encode(tracker))
        XCTAssertEqual(copy, tracker)
    }

    func testFormats() {
        XCTAssertEqual(WalkFormat.duration(59.9), "0:59")
        XCTAssertEqual(WalkFormat.duration(3725), "1:02:05")
        XCTAssertEqual(WalkFormat.distance(1609.344, miles: true), "1.00 mi")
        XCTAssertEqual(WalkFormat.pace(meters: 1609.344, movingTime: 1200, miles: true), "20:00 /mi")
        XCTAssertEqual(WalkFormat.pace(meters: 2000, movingTime: 1500, miles: false), "12:30 /km")
        XCTAssertEqual(WalkFormat.pace(meters: 10, movingTime: 60, miles: true), "--")
    }
}
