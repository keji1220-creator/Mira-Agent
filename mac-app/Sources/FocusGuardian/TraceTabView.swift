import SwiftUI
import WebKit
import AppKit

// =============================================================================
// TraceTabView — embedded WKWebView for the daemon-served trace viewer.
//
// The trigger engine (agent-runtime/triggers/engine/) serves an HTTP+SSE
// trace viewer at http://localhost:9711/. The
// status-bar menu has a longstanding "Open Trace Viewer" entry that opens
// the URL in the user's external browser (Safari/Chrome). This view adds
// a first-class Tab in the main window that hosts the same UI inline, so
// the user doesn't have to leave Focus Guardian to inspect agent runs.
//
// Decisions:
//   - Reload on every appear: the trace server is restarted whenever the
//     daemon is kickstarted. We don't try to be clever about caching —
//     reload is cheap (~50ms) and avoids stale-app showing the previous
//     daemon's events.
//   - No JS injection: the page already polls SSE for live updates. We
//     don't need to bridge anything mac-app → page; the trace viewer's
//     event stream is the source of truth.
//   - Inline error page: if the daemon isn't running yet (or 9711 is
//     closed for some other reason), `webView` gets stuck on a blank
//     `WebKitErrorDomain` error. The wrapper observes the load state
//     and falls back to a SwiftUI hint with a "Retry" button.
//
// The app is unsandboxed (FocusGuardian.entitlements has app-sandbox=false),
// so `WKWebView` reaching `http://localhost:9711/` does not need NSAppTransport
// Security exceptions or `com.apple.security.network.client`. Both apply only
// inside the sandbox.
// =============================================================================

struct TraceTabView: View {
    private static let traceURL = URL(string: "http://127.0.0.1:9711/")!

    @StateObject private var state = TraceLoadState()

    var body: some View {
        ZStack {
            Theme.canvas.ignoresSafeArea()

            TraceWebView(url: Self.traceURL, state: state)
                .opacity(state.failed ? 0 : 1)

            if state.failed {
                errorOverlay
            }
        }
    }

    private var errorOverlay: some View {
        VStack(spacing: 16) {
            Image(systemName: "antenna.radiowaves.left.and.right.slash")
                .font(.system(size: 42, weight: .regular))
                .foregroundStyle(Theme.borderline)
            VStack(spacing: 6) {
                Text("无法连接 Trace Viewer")
                    .font(Theme.title())
                    .foregroundStyle(Theme.ink)
                Text(state.lastErrorMessage ?? "http://127.0.0.1:9711/ 暂时不可达，daemon 可能未就绪。")
                    .font(Theme.body())
                    .foregroundStyle(Theme.inkSecondary)
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: 480)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Button(action: { state.requestReload() }) {
                HStack(spacing: 6) {
                    Image(systemName: "arrow.clockwise")
                    Text("重试")
                }
                .font(Theme.caption())
                .foregroundStyle(Theme.ink)
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
                .background(
                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                        .fill(Theme.surfaceHover)
                        .overlay(
                            RoundedRectangle(cornerRadius: 6, style: .continuous)
                                .strokeBorder(Theme.hairline, lineWidth: 0.5)
                        )
                )
            }
            .buttonStyle(.plain)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// Observable state shared between the SwiftUI wrapper and the WKWebView
/// coordinator. SwiftUI watches `failed` / `lastErrorMessage` to flip the
/// overlay; the coordinator watches `reloadCounter` to trigger a reload.
final class TraceLoadState: ObservableObject {
    @Published var failed: Bool = false
    @Published var lastErrorMessage: String? = nil
    @Published var reloadCounter: Int = 0

    func requestReload() {
        failed = false
        lastErrorMessage = nil
        reloadCounter += 1
    }

    func report(failure error: Error) {
        let ns = error as NSError
        // WebKit reports cancelled loads as NSURLErrorCancelled — ignore those;
        // they happen during view transitions and don't mean the page failed.
        if ns.domain == NSURLErrorDomain && ns.code == NSURLErrorCancelled {
            return
        }
        failed = true
        lastErrorMessage = ns.localizedDescription
    }

    func reportSuccess() {
        failed = false
        lastErrorMessage = nil
    }
}

/// NSViewRepresentable bridge to WKWebView. Owns its WKWebView for the
/// lifetime of the SwiftUI view (recreated only if the URL changes, which
/// it never does in our usage).
struct TraceWebView: NSViewRepresentable {
    let url: URL
    @ObservedObject var state: TraceLoadState

    func makeCoordinator() -> Coordinator {
        Coordinator(state: state)
    }

    func makeNSView(context: Context) -> WKWebView {
        let cfg = WKWebViewConfiguration()
        // Allow inline media playback; trace viewer doesn't use it today
        // but is cheap to enable and matches modern WKWebView defaults.
        cfg.mediaTypesRequiringUserActionForPlayback = []
        let webView = WKWebView(frame: .zero, configuration: cfg)
        webView.navigationDelegate = context.coordinator
        webView.setValue(false, forKey: "drawsBackground") // transparent BG
        webView.allowsBackForwardNavigationGestures = false
        // Initial load.
        webView.load(URLRequest(url: url))
        context.coordinator.webView = webView
        return webView
    }

    func updateNSView(_ webView: WKWebView, context: Context) {
        // Bump on reload requests from the SwiftUI side.
        context.coordinator.handleReloadIfNeeded(url: url)
    }

    final class Coordinator: NSObject, WKNavigationDelegate {
        weak var webView: WKWebView?
        let state: TraceLoadState
        private var lastReloadCounter: Int = 0

        init(state: TraceLoadState) {
            self.state = state
        }

        func handleReloadIfNeeded(url: URL) {
            guard state.reloadCounter != lastReloadCounter else { return }
            lastReloadCounter = state.reloadCounter
            webView?.load(URLRequest(url: url))
        }

        // MARK: WKNavigationDelegate

        func webView(_ webView: WKWebView,
                     didFinish navigation: WKNavigation!) {
            DispatchQueue.main.async { self.state.reportSuccess() }
        }

        func webView(_ webView: WKWebView,
                     didFail navigation: WKNavigation!,
                     withError error: Error) {
            DispatchQueue.main.async { self.state.report(failure: error) }
        }

        func webView(_ webView: WKWebView,
                     didFailProvisionalNavigation navigation: WKNavigation!,
                     withError error: Error) {
            DispatchQueue.main.async { self.state.report(failure: error) }
        }
    }
}
