import Foundation

enum WalkFormat {
    static func duration(_ seconds: TimeInterval) -> String {
        let s = max(0, Int(seconds))
        return s >= 3600
            ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
            : String(format: "%d:%02d", s / 60, s % 60)
    }

    static func distance(_ meters: Double, miles: Bool) -> String {
        String(format: "%.2f %@", meters / unit(miles), miles ? "mi" : "km")
    }

    /// Pace over moving time only. Blank until there is enough distance for it to mean something.
    static func pace(meters: Double, movingTime: TimeInterval, miles: Bool) -> String {
        guard meters >= 50, movingTime >= 30 else { return "--" }
        let seconds = movingTime / (meters / unit(miles))
        guard seconds < 6000 else { return "--" }
        return duration(seconds) + (miles ? " /mi" : " /km")
    }

    private static func unit(_ miles: Bool) -> Double { miles ? 1609.344 : 1000 }
}
