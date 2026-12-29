// swift-tools-version:5.9
// Only for `swift test`: the walk logic builds without Xcode. The app itself is DogWalk.xcodeproj.
import PackageDescription

let package = Package(
    name: "WalkCore",
    targets: [
        .target(name: "WalkCore", path: "DogWalk Watch App/Core"),
        .testTarget(name: "WalkCoreTests", dependencies: ["WalkCore"]),
    ]
)
