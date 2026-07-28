import SwiftUI

/// Quiet native workbench palette. The app should feel like a real macOS
/// surface: white work area, light-gray chrome, strong ink, and color only for status.
///
/// Design tokens:
///   - 3 surface tones (canvas / panel / sidebar) — never use NSColor.windowBackground
///   - 4 ink levels (ink / inkSec / inkTer / inkQuat)
///   - 1 hairline
///   - 1 monochrome accent (clicks, focus rings, links)
///   - 3 interaction surfaces (field / selectedRow / elevatedBorder)
///   - 3 verdict tints (onTrack / drift / borderline) — used ONLY as 4-6 px dots
///
/// Typography ramp is deliberately small: 3 sizes × 3 weights + mono.
enum Theme {

    // MARK: - Surfaces

    /// Main canvas.
    static let canvas = Color(.sRGB, red: 245/255, green: 245/255, blue: 245/255, opacity: 1)

    /// Detail pane background.
    static let panel = Color(.sRGB, red: 255/255, green: 255/255, blue: 255/255, opacity: 1)

    /// Sidebar / chrome.
    static let sidebar = Color(.sRGB, red: 243/255, green: 243/255, blue: 243/255, opacity: 1)

    /// Input fields and low-elevation controls.
    static let field = Color(.sRGB, red: 255/255, green: 255/255, blue: 255/255, opacity: 1)

    /// Selected navigation row.
    static let selectedRow = Color(.sRGB, red: 232/255, green: 232/255, blue: 232/255, opacity: 1)

    /// Very light raised panel tint.
    static let elevated = Color(.sRGB, red: 250/255, green: 250/255, blue: 250/255, opacity: 1)

    /// Subtle hover / pressed state on top of canvas.
    static let surfaceHover = Color(.sRGB, red: 0, green: 0, blue: 0, opacity: 0.055)
    static let surfaceActive = Color(.sRGB, red: 0, green: 0, blue: 0, opacity: 0.09)

    // MARK: - Ink

    /// Primary text.
    static let ink = Color(.sRGB, red: 28/255, green: 28/255, blue: 28/255, opacity: 1)

    /// Secondary text — body context, metadata.
    static let inkSecondary = Color(.sRGB, red: 88/255, green: 88/255, blue: 88/255, opacity: 1)

    /// Tertiary — placeholders, timestamps, low-importance.
    static let inkTertiary = Color(.sRGB, red: 148/255, green: 148/255, blue: 148/255, opacity: 1)

    /// Quaternary — disabled, lowest visual weight.
    static let inkQuat = Color(.sRGB, red: 188/255, green: 188/255, blue: 188/255, opacity: 1)

    // MARK: - Lines

    /// Hairline divider.
    static let hairline = Color(.sRGB, red: 226/255, green: 226/255, blue: 226/255, opacity: 1)

    /// Stronger separator — group boundaries.
    static let separator = Color(.sRGB, red: 214/255, green: 214/255, blue: 214/255, opacity: 1)

    /// Raised control border.
    static let elevatedBorder = Color(.sRGB, red: 216/255, green: 216/255, blue: 216/255, opacity: 1)

    // MARK: - Accent

    /// Monochrome action color.
    static let accent = Color(.sRGB, red: 18/255, green: 18/255, blue: 18/255, opacity: 1)
    static let accentSoft = Color(.sRGB, red: 0, green: 0, blue: 0, opacity: 0.08)

    // MARK: - Verdict (used as 5-6 px dots only)

    static let onTrack = Color(.sRGB, red: 63/255, green: 106/255, blue: 90/255, opacity: 1)
    static let drift = Color(.sRGB, red: 184/255, green: 90/255, blue: 77/255, opacity: 1)
    static let borderline = Color(.sRGB, red: 212/255, green: 162/255, blue: 76/255, opacity: 1)

    /// REC indicator dot.
    static let recDot = Color(.sRGB, red: 196/255, green: 70/255, blue: 60/255, opacity: 1)

    // MARK: - Compatibility (kept for existing call sites)

    static let surface = panel
    static let surfaceStroke = hairline
    static let pill = surfaceHover

    // MARK: - Shape

    static let radiusRow: CGFloat = 7
    static let radiusPanel: CGFloat = 11
    static let radiusComposer: CGFloat = 14

    // MARK: - Typography (3 sizes × 3 weights + mono)

    /// Large display — page titles, hero text. Used sparingly.
    static func display() -> Font { .system(size: 22, weight: .semibold) }

    /// Serif hero — used for the Mira wordmark and blank-chat opening line.
    static func serifDisplay(_ size: CGFloat = 30) -> Font {
        .system(size: size, weight: .regular, design: .serif)
    }

    /// Smaller serif title for product chrome.
    static func serifTitle(_ size: CGFloat = 18) -> Font {
        .system(size: size, weight: .regular, design: .serif)
    }

    /// Section title.
    static func title() -> Font { .system(size: 15, weight: .semibold) }

    /// Section title (alias kept for old call sites).
    static func sectionTitle() -> Font { .system(size: 15, weight: .semibold) }

    /// Body — 13pt, the workhorse.
    static func body() -> Font { .system(size: 13, weight: .regular) }

    /// Body emphasis — 13pt medium for inline labels.
    static func bodyEmphasis() -> Font { .system(size: 13, weight: .medium) }

    /// Row text in lists.
    static func row() -> Font { .system(size: 13, weight: .regular) }

    /// Caption — secondary text under main content.
    static func caption() -> Font { .system(size: 12, weight: .regular) }

    /// Tiny — timestamps, counts, the smallest readable size.
    static func tiny() -> Font { .system(size: 11, weight: .regular) }

    /// Mono for timestamps / IDs / numbers.
    static func mono(_ size: CGFloat = 11) -> Font {
        .system(size: size, weight: .regular, design: .monospaced)
    }
}

// MARK: - Reusable view helpers

extension View {
    /// Section label — small caps, tracked, secondary ink.
    func sectionLabel() -> some View {
        self
            .font(.system(size: 10, weight: .medium))
            .foregroundStyle(Theme.inkTertiary)
            .textCase(.uppercase)
            .tracking(0.8)
    }

    /// Hairline divider.
    func hairlineDivider() -> some View {
        Rectangle()
            .fill(Theme.hairline)
            .frame(height: 0.5)
    }
}
