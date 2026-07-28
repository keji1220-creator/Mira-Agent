import Foundation

// =====================================================================
// MainThreadIOGuard — runtime trip-wire for "blocking IO on main thread"
// =====================================================================
//
// Why this file exists:
//
// Blocking IO (SQLite open + query, file read, JSON parse, file append)
// on the main runloop can make scrolling, clicking, and tab switching
// sluggish or unresponsive.
//
// The systematic fix is two-layered:
//
//   1. Compile-time discipline: keep IO classes non-isolated + Sendable
//      so the type system makes it awkward (not impossible) to call
//      them from the main actor without `Task.detached` or `await`.
//
//   2. Runtime trip-wire (this file): in DEBUG builds, every IO entry
//      point calls `assertOffMain()` at its top. If main-thread IO is
//      introduced, the debug build crashes
//      LOUDLY with the call site instead of silently freezing.
//
// In RELEASE builds the function is a no-op.
//
// Usage:
//
//     func listSessions(...) throws -> ... {
//         assertOffMain()      // <-- one line, top of the function
//         ...
//     }
//
// Convention: ANY function that reads/writes files, opens SQLite, or
// runs heavy CPU work (parse, regex over large strings) MUST start with
// `assertOffMain()`. Reviewers should reject PRs that add IO without it.
// New IO classes should also be marked `@unchecked Sendable` (NOT
// `@MainActor`) so callers must explicitly bridge to main only when
// publishing results.
//
// Excluded by design (these legitimately run on main):
//   - SwiftUI body / view-builder code (no IO inside)
//   - @Published assignment (the actual mutation, not the data fetch)
//   - Trivial path resolution (URL.appendingPathComponent, no FS access)
//
// If you find yourself wanting to call `assertOffMain()` from a method
// that REALLY has to run on main (e.g. a SwiftUI `.task` block),
// restructure: do the IO inside `Task.detached`, then `await
// MainActor.run` to publish. The detached task's body is where
// `assertOffMain()` belongs.

@inline(__always)
func assertOffMain(_ context: StaticString = #function,
                   file: StaticString = #fileID,
                   line: UInt = #line) {
    #if DEBUG
    if Thread.isMainThread {
        // NSLog so it shows up in the daemon-tail log alongside other
        // FG logs (the user's primary debug surface). assertionFailure
        // also fires so the debug build provides a stack trace at the call.
        let msg = "[FG.MainThreadIO] \(context) called on main thread — "
                + "will block UI. file=\(file) line=\(line). "
                + "Wrap in Task.detached(priority: .userInitiated) { ... }."
        NSLog("%@", msg)
        assertionFailure(msg)
    }
    #endif
}

// Variant for "this is fine to call from anywhere, but flag if main
// holds it for >X ms" — used in places where the call is normally
// fast but could degrade. Currently unused; drop in if we ever want
// soft warnings.
@inline(__always)
func warnIfMainSlow(_ ms: Int = 50,
                    _ context: StaticString = #function,
                    work: () -> Void) {
    let t0 = Date()
    work()
    #if DEBUG
    let elapsedMs = Int(Date().timeIntervalSince(t0) * 1000)
    if Thread.isMainThread && elapsedMs > ms {
        NSLog("[FG.MainThreadIO] %@ took %dms on main (budget %d)",
              "\(context)", elapsedMs, ms)
    }
    #endif
}
