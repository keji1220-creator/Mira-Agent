// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "FocusGuardian",
    platforms: [.macOS(.v14)],
    dependencies: [],
    targets: [
        .executableTarget(
            name: "FocusGuardian",
            dependencies: [],
            path: "Sources/FocusGuardian"
        ),
        // Plain-Swift assertion runner for connector base
        // classes (BaseEmitter + MacAppReverseRPCToolBase). Symlinks:
        //
        //     Tests/ConnectorsBaseChecks/BaseEmitter.swift
        //         -> ../../Sources/FocusGuardian/Connectors/_Base/BaseEmitter.swift
        //     Tests/ConnectorsBaseChecks/MacAppReverseRPCToolBase.swift
        //         -> ../../Sources/FocusGuardian/Connectors/_Base/MacAppReverseRPCToolBase.swift
        //
        // HermesBackendEmitterTransport.swift is NOT symlinked because it
        // depends on HermesBackend (FocusGuardian-target-only). Run with
        // `swift run ConnectorsBaseChecks`.
        .executableTarget(
            name: "ConnectorsBaseChecks",
            dependencies: [],
            path: "Tests/ConnectorsBaseChecks"
        ),
        // Assertions for the combined Reminders + Calendar connector.
        //
        // Same pattern as ConnectorsBaseChecks: plain executable target,
        // symlinks production sources in (BaseEmitter / MacAppReverseRPCToolBase
        // / MacosPimEmitter / MacosPimToolDispatcher / MacosPimToolRouter)
        // so the test target compiles against the SAME bytes the main app
        // does — zero drift.
        //
        // Scope: tests the parts that don't require TCC-gated EventKit IO
        // (supportedMethods whitelist, parseISODate helper, router routing,
        // emitter init shape). The actual fetchReminders / save paths are
        // covered by the documented manual smoke checks.
        //
        // Run with:
        //
        //     swift run MacosPimChecks
        //
        // Exits 0 on all-pass, non-zero on any failure.
        .executableTarget(
            name: "MacosPimChecks",
            dependencies: [],
            path: "Tests/MacosPimChecks"
        ),
        // ScreenCaptureHealthChecks — Plain-Swift assertions for the status
        // file that mac-app writes when ScreenCaptureKit/TCC blocks capture.
        // This keeps `/api/connectors` grounded in the app-side capture truth
        // instead of guessing from stale PNG mtimes alone.
        .executableTarget(
            name: "ScreenCaptureHealthChecks",
            dependencies: [],
            path: "Tests/ScreenCaptureHealthChecks"
        ),
        // MarkdownRenderChecks — Plain-Swift assertions for the lightweight
        // chat markdown parser/renderer model used by HermesChatPaneView.
        //
        // Run with:
        //
        //     swift run MarkdownRenderChecks
        .executableTarget(
            name: "MarkdownRenderChecks",
            dependencies: [],
            path: "Tests/MarkdownRenderChecks"
        )
    ]
)
