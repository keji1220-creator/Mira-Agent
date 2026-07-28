import SwiftUI
import AppKit

/// Visual rendering of the desktop pet — a chubby ragdoll cat.
///
/// Drawn entirely from SwiftUI primitives (Circle, Ellipse, Path,
/// gradients) — no asset files. The shape is recognisably ragdoll:
///   - round, fluffy body with off-white "mitted" fur
///   - color-point markings on ears / face mask / paws / tail tip
///     (seal-point-ish brown, shifted by mood for mood feedback)
///   - big blue eyes (the breed's hallmark) that change shape per mood
///   - triangle ears with pink inner-ear
///   - chubby tail that flicks via bouncePhase
///
/// Mood is communicated TWO ways simultaneously so the user can read it
/// at a glance:
///   1. Body posture / expression (ears down, eyes squinting, tail flick)
///   2. The accent palette (color of the points, glow ring, etc.)
///
/// The caption bubble is rendered as a SIDE bubble (left or right of the
/// cat depending on screen edge) with a classic chat-bubble tail
/// pointing back at the cat — so it reads as "the cat is saying this".
struct PetView: View {
    @ObservedObject var controller: PetController
    let onClick: () -> Void
    let onContextMenu: () -> Void

    @State private var breathPhase: Double = 0
    @State private var bouncePhase: Double = 0
    @State private var hovering: Bool = false

    var body: some View {
        // Layout: cat in the middle of the panel, optional bubble to the
        // side (left or right). PetController picks the side based on
        // available room near the screen edge and exposes it via
        // `controller.bubbleSide` (defaults to .right for left-of-screen
        // placements, .left for right-of-screen).
        ZStack(alignment: .center) {
            // The cat sits on the bottom of the panel; bubble floats up next to it
            HStack(alignment: .center, spacing: 6) {
                if controller.bubbleSide == .left, !controller.caption.isEmpty {
                    CaptionBubble(text: controller.caption,
                                  mood: controller.mood,
                                  pointing: .right)
                        .transition(.opacity.combined(with: .scale(scale: 0.9, anchor: .trailing)))
                }
                CatBody(mood: controller.mood,
                        breathPhase: breathPhase,
                        bouncePhase: bouncePhase,
                        hovering: hovering)
                    .frame(width: 84, height: 92)
                    .scaleEffect(hovering ? 1.04 : 1.0)
                    .animation(.easeOut(duration: 0.18), value: hovering)
                    .onTapGesture { onClick() }
                    .onHover { hovering = $0 }
                    .gesture(
                        LongPressGesture(minimumDuration: 0.25)
                            .onEnded { _ in onContextMenu() }
                    )

                if controller.bubbleSide == .right, !controller.caption.isEmpty {
                    CaptionBubble(text: controller.caption,
                                  mood: controller.mood,
                                  pointing: .left)
                        .transition(.opacity.combined(with: .scale(scale: 0.9, anchor: .leading)))
                }
            }
        }
        .frame(width: 240, height: 100, alignment: .center)
        .background(Color.clear)
        .onAppear {
            // Slow breathing — gentle 0..1..0 over ~3.2s
            withAnimation(.easeInOut(duration: 1.6).repeatForever(autoreverses: true)) {
                breathPhase = 1
            }
        }
        .onChange(of: controller.mood.equatableTag) { _ in
            // Bounce on mood transitions — the cat's tail flicks + body
            // does a tiny squash-stretch when state flips.
            withAnimation(.spring(response: 0.32, dampingFraction: 0.55)) {
                bouncePhase += 1
            }
        }
        .animation(.easeInOut(duration: 0.18), value: controller.caption)
    }
}

// MARK: - Cat body

private struct CatBody: View {
    let mood: PetController.Mood
    let breathPhase: Double
    let bouncePhase: Double
    let hovering: Bool

    var body: some View {
        ZStack {
            // Soft drop shadow (under the cat's belly)
            Ellipse()
                .fill(Color.black.opacity(0.16))
                .frame(width: 56, height: 8)
                .blur(radius: 4)
                .offset(y: 42)

            // Listening glow ring — pulses outward when actively
            // hearing the user
            if case .listening = mood {
                Circle()
                    .stroke(palette.glow, lineWidth: 3)
                    .frame(width: 70 + CGFloat(breathPhase) * 14,
                           height: 70 + CGFloat(breathPhase) * 14)
                    .opacity(0.7 - breathPhase * 0.45)
                    .offset(y: 6)
            }

            // Tail — drawn first so it appears behind the body
            tail
                .offset(x: 28, y: 20)

            // The chubby body (fat round teardrop) — base of the cat
            chubbyBody
                .offset(y: 12)

            // Front paws — peeking out from under the body
            HStack(spacing: 10) {
                paw
                paw
            }
            .offset(y: 36)

            // Head — slightly squashed circle on top
            head
                .offset(y: -14)
        }
    }

    // MARK: pieces

    /// The chubby body — rounded teardrop with a soft gradient. Breathes
    /// gently via breathPhase. The "mitted" pattern (white belly, slightly
    /// darker top) is what makes it read as ragdoll vs. generic blob.
    private var chubbyBody: some View {
        ZStack {
            // Main body — fluffy off-white teardrop
            Ellipse()
                .fill(
                    LinearGradient(
                        colors: [palette.furHi, palette.furLo],
                        startPoint: .top, endPoint: .bottom))
                .frame(width: 60, height: 56)
                .overlay(
                    Ellipse().stroke(palette.outline.opacity(0.32), lineWidth: 0.6))
                .scaleEffect(x: 1.0,
                             y: 1.0 + CGFloat(breathPhase) * 0.05,
                             anchor: .bottom)

            // Lighter belly highlight — the "mitted" effect
            Ellipse()
                .fill(palette.bellyHi)
                .frame(width: 36, height: 30)
                .offset(y: 8)
                .blur(radius: 1.5)
                .opacity(0.75)
        }
    }

    /// The cat's head — pumpkin-round with ears + face features.
    private var head: some View {
        ZStack {
            // Ears (drawn behind head circle)
            ears

            // Head circle — slightly wider than tall (chubby cheeks!)
            Ellipse()
                .fill(
                    LinearGradient(
                        colors: [palette.furHi, palette.furLo.opacity(0.95)],
                        startPoint: .top, endPoint: .bottom))
                .frame(width: 50, height: 44)
                .overlay(
                    Ellipse().stroke(palette.outline.opacity(0.32), lineWidth: 0.6))

            // Color-point face mask — the slightly darker patch around
            // eyes/nose that ragdolls famously have. Sits ON the head.
            faceMask

            // Eyes
            HStack(spacing: 12) {
                Eye(open: eyesOpen, color: palette.eye)
                Eye(open: eyesOpen, color: palette.eye)
            }
            .offset(y: -2)

            // Nose — a tiny pink triangle
            nose
                .offset(y: 6)

            // Mouth — varies by mood
            mouth
                .offset(y: 12)

            // Whiskers — three thin lines on each side
            whiskers
                .offset(y: 8)

            // Tool indicator — small gear by the ear
            if case .toolUsing = mood {
                ZStack {
                    Circle()
                        .fill(.white.opacity(0.9))
                        .frame(width: 18, height: 18)
                    Image(systemName: "gear")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(palette.accent)
                        .rotationEffect(.degrees(breathPhase * 360))
                }
                .offset(x: 22, y: -18)
            }

            // Sparkles when happy
            if case .happy = mood {
                Text("✦")
                    .font(.system(size: 11, weight: .bold))
                    .foregroundStyle(palette.accent)
                    .offset(x: -26, y: -22)
                Text("✦")
                    .font(.system(size: 8, weight: .bold))
                    .foregroundStyle(palette.accent.opacity(0.7))
                    .offset(x: 24, y: -18)
            }
        }
    }

    /// Triangle ears with pink inner-ear, peeking from behind the head.
    /// Color-pointed: the outer ear is the darker accent color, classic
    /// ragdoll.
    private var ears: some View {
        ZStack {
            // Left ear
            EarShape()
                .fill(palette.point)
                .frame(width: 16, height: 18)
                .overlay(
                    EarShape()
                        .fill(palette.innerEar)
                        .frame(width: 9, height: 11)
                        .offset(y: 2))
                .rotationEffect(.degrees(earTilt))
                .offset(x: -16, y: -22)

            // Right ear (mirrored)
            EarShape()
                .fill(palette.point)
                .frame(width: 16, height: 18)
                .overlay(
                    EarShape()
                        .fill(palette.innerEar)
                        .frame(width: 9, height: 11)
                        .offset(y: 2))
                .rotationEffect(.degrees(-earTilt))
                .offset(x: 16, y: -22)
        }
    }

    /// Ears tilt slightly forward when listening, droop a bit when
    /// thinking. Idle is upright.
    private var earTilt: Double {
        switch mood {
        case .listening: return -8   // perked forward, eager
        case .thinking, .toolUsing: return 6  // droopy
        case .happy: return -4
        case .speaking: return -2
        case .idle: return 0
        }
    }

    /// The color-point face mask — a softly-rendered patch in the same
    /// dark accent color as the ears/paws/tail-tip.
    private var faceMask: some View {
        Ellipse()
            .fill(palette.point.opacity(0.45))
            .frame(width: 36, height: 22)
            .offset(y: 0)
            .blur(radius: 3)
            .blendMode(.multiply)
            .opacity(0.85)
    }

    private var nose: some View {
        Path { p in
            p.move(to: CGPoint(x: 4, y: 0))
            p.addLine(to: CGPoint(x: 0, y: 4))
            p.addLine(to: CGPoint(x: 8, y: 4))
            p.closeSubpath()
        }
        .fill(palette.nose)
        .frame(width: 8, height: 4)
    }

    private var mouth: some View {
        switch mood {
        case .speaking:
            // Animated mouth — varies with bouncePhase to feel like talking
            return AnyView(
                Capsule()
                    .fill(palette.outline)
                    .frame(width: 9, height: 3 + CGFloat(abs(sin(bouncePhase * 5))) * 3.5)
            )
        case .happy:
            // Smile :)
            return AnyView(
                Path { p in
                    p.move(to: CGPoint(x: 0, y: 0))
                    p.addQuadCurve(to: CGPoint(x: 14, y: 0),
                                   control: CGPoint(x: 7, y: 5))
                }
                .stroke(palette.outline, lineWidth: 1.2)
                .frame(width: 14, height: 5)
            )
        case .listening:
            // Tiny "o" — attentive
            return AnyView(
                Circle()
                    .fill(palette.outline)
                    .frame(width: 4, height: 4)
            )
        case .thinking:
            return AnyView(
                Capsule()
                    .fill(palette.outline)
                    .frame(width: 8, height: 2)
            )
        case .toolUsing:
            return AnyView(
                Capsule()
                    .fill(palette.outline)
                    .frame(width: 8, height: 2)
            )
        case .idle:
            // Sleepy / content — small W shape (catlike resting mouth)
            return AnyView(
                Path { p in
                    p.move(to: CGPoint(x: 0, y: 0))
                    p.addQuadCurve(to: CGPoint(x: 5, y: 2),
                                   control: CGPoint(x: 2.5, y: 3))
                    p.addQuadCurve(to: CGPoint(x: 10, y: 0),
                                   control: CGPoint(x: 7.5, y: 3))
                }
                .stroke(palette.outline.opacity(0.85), lineWidth: 1)
                .frame(width: 10, height: 3)
            )
        }
    }

    private var whiskers: some View {
        ZStack {
            // Left side — three lines fanning out
            ForEach(0..<3) { i in
                Capsule()
                    .fill(palette.outline.opacity(0.45))
                    .frame(width: 12, height: 0.8)
                    .rotationEffect(.degrees(Double(i - 1) * 12))
                    .offset(x: -16, y: 0)
            }
            // Right side
            ForEach(0..<3) { i in
                Capsule()
                    .fill(palette.outline.opacity(0.45))
                    .frame(width: 12, height: 0.8)
                    .rotationEffect(.degrees(-Double(i - 1) * 12))
                    .offset(x: 16, y: 0)
            }
        }
    }

    /// One front paw — a chubby color-point oval poking out from under
    /// the body.
    private var paw: some View {
        Ellipse()
            .fill(palette.point)
            .frame(width: 14, height: 10)
            .overlay(
                Ellipse().stroke(palette.outline.opacity(0.35), lineWidth: 0.5))
    }

    /// Tail — a chubby curve wrapped to the side. Tip is darker (color-
    /// point). Tail flicks via bouncePhase on mood transitions.
    private var tail: some View {
        ZStack {
            Path { p in
                // Anchor at base, curve up + back over
                p.move(to: CGPoint(x: 0, y: 24))
                p.addCurve(
                    to: CGPoint(x: 18, y: 0),
                    control1: CGPoint(x: 8, y: 18),
                    control2: CGPoint(x: 18, y: 12))
            }
            .stroke(palette.furLo, style: StrokeStyle(lineWidth: 12, lineCap: .round))

            // Color-point tail tip
            Circle()
                .fill(palette.point)
                .frame(width: 10, height: 10)
                .offset(x: 18, y: 0)
        }
        .frame(width: 28, height: 28)
        .rotationEffect(.degrees(sin(bouncePhase * 2.5) * 12))
    }

    // MARK: per-mood expression knobs

    /// 0 = closed, 1 = wide. Cats blink/squint a lot — it's the easiest
    /// signal for "what state am I in".
    private var eyesOpen: CGFloat {
        switch mood {
        case .listening: return 0.6   // alert, pupils up
        case .thinking: return 0.7
        case .speaking: return 0.85
        case .toolUsing: return 0.9
        case .happy: return 0.15      // squinting smile (closed-eye happy)
        case .idle: return 0.95
        }
    }

    // MARK: palette
    //
    // Ragdoll palette logic: the body fur stays mostly off-white in all
    // moods (otherwise it stops looking like a ragdoll). What changes is
    // the COLOR-POINT accent — ears, paws, tail tip, face mask. The
    // glow/accent for indicators follows the same accent.

    private struct Palette {
        let furHi: Color           // top of body (slightly darker cream)
        let furLo: Color           // bottom of body (cream)
        let bellyHi: Color         // lighter belly highlight
        let point: Color           // color-point markings (ears/paws/tail/face)
        let innerEar: Color        // pink inner ear (stays pink)
        let outline: Color         // soft pen-stroke / mouth / whiskers
        let nose: Color            // pink nose triangle
        let eye: Color             // big iris color (always blue-ish for ragdoll)
        let accent: Color          // gear / sparkle / status dot
        let glow: Color            // listening ring
    }

    /// Cream fur stays constant; only point + accent shift with mood.
    private var palette: Palette {
        let creamHi = Color(.sRGB, red: 0.97, green: 0.93, blue: 0.86, opacity: 1)
        let creamLo = Color(.sRGB, red: 0.92, green: 0.86, blue: 0.76, opacity: 1)
        let belly = Color(.sRGB, red: 0.99, green: 0.97, blue: 0.92, opacity: 1)
        let pink = Color(.sRGB, red: 0.95, green: 0.72, blue: 0.78, opacity: 1)
        let nose = Color(.sRGB, red: 0.86, green: 0.55, blue: 0.62, opacity: 1)
        let darkLine = Color(.sRGB, red: 0.30, green: 0.22, blue: 0.18, opacity: 1)

        switch mood {
        case .idle:
            // Classic seal-point: warm taupe-brown points. Calm royal-blue eyes.
            return Palette(
                furHi: creamHi, furLo: creamLo, bellyHi: belly,
                point: Color(.sRGB, red: 0.46, green: 0.34, blue: 0.28, opacity: 1),
                innerEar: pink, outline: darkLine, nose: nose,
                eye:    Color(.sRGB, red: 0.34, green: 0.55, blue: 0.78, opacity: 1),
                accent: Color(.sRGB, red: 0.46, green: 0.34, blue: 0.28, opacity: 1),
                glow:   Color(.sRGB, red: 0.55, green: 0.64, blue: 0.49, opacity: 1)
            )
        case .listening:
            // Shifts the points to coral-red — clear "I'm hearing you"
            return Palette(
                furHi: creamHi, furLo: creamLo, bellyHi: belly,
                point: Color(.sRGB, red: 0.86, green: 0.42, blue: 0.36, opacity: 1),
                innerEar: pink, outline: darkLine, nose: nose,
                eye:    Color(.sRGB, red: 0.30, green: 0.50, blue: 0.78, opacity: 1),
                accent: Color(.sRGB, red: 0.86, green: 0.42, blue: 0.36, opacity: 1),
                glow:   Color(.sRGB, red: 0.98, green: 0.55, blue: 0.45, opacity: 1)
            )
        case .thinking:
            // Dusty-blue points — quiet concentration
            return Palette(
                furHi: creamHi, furLo: creamLo, bellyHi: belly,
                point: Color(.sRGB, red: 0.45, green: 0.55, blue: 0.78, opacity: 1),
                innerEar: pink, outline: darkLine, nose: nose,
                eye:    Color(.sRGB, red: 0.30, green: 0.50, blue: 0.78, opacity: 1),
                accent: Color(.sRGB, red: 0.45, green: 0.55, blue: 0.78, opacity: 1),
                glow:   Color(.sRGB, red: 0.65, green: 0.75, blue: 0.92, opacity: 1)
            )
        case .speaking:
            // Lavender points — talking
            return Palette(
                furHi: creamHi, furLo: creamLo, bellyHi: belly,
                point: Color(.sRGB, red: 0.62, green: 0.52, blue: 0.84, opacity: 1),
                innerEar: pink, outline: darkLine, nose: nose,
                eye:    Color(.sRGB, red: 0.32, green: 0.52, blue: 0.78, opacity: 1),
                accent: Color(.sRGB, red: 0.62, green: 0.52, blue: 0.84, opacity: 1),
                glow:   Color(.sRGB, red: 0.78, green: 0.68, blue: 0.94, opacity: 1)
            )
        case .toolUsing:
            // Amber points — work in progress
            return Palette(
                furHi: creamHi, furLo: creamLo, bellyHi: belly,
                point: Color(.sRGB, red: 0.85, green: 0.60, blue: 0.20, opacity: 1),
                innerEar: pink, outline: darkLine, nose: nose,
                eye:    Color(.sRGB, red: 0.34, green: 0.55, blue: 0.78, opacity: 1),
                accent: Color(.sRGB, red: 0.85, green: 0.60, blue: 0.20, opacity: 1),
                glow:   Color(.sRGB, red: 0.99, green: 0.78, blue: 0.45, opacity: 1)
            )
        case .happy:
            // Pink-rose points — celebration
            return Palette(
                furHi: creamHi, furLo: creamLo, bellyHi: belly,
                point: Color(.sRGB, red: 0.92, green: 0.45, blue: 0.62, opacity: 1),
                innerEar: pink, outline: darkLine, nose: nose,
                eye:    Color(.sRGB, red: 0.32, green: 0.52, blue: 0.78, opacity: 1),
                accent: Color(.sRGB, red: 0.92, green: 0.45, blue: 0.62, opacity: 1),
                glow:   Color(.sRGB, red: 0.99, green: 0.65, blue: 0.78, opacity: 1)
            )
        }
    }
}

// MARK: - Ear shape

/// A simple triangle-with-rounded-corners for cat ears. Drawn pointing
/// up; rotation handled by parent.
private struct EarShape: Shape {
    func path(in rect: CGRect) -> Path {
        var p = Path()
        let r: CGFloat = 1.5
        p.move(to: CGPoint(x: rect.midX, y: rect.minY))
        p.addLine(to: CGPoint(x: rect.maxX - r, y: rect.maxY - r))
        p.addQuadCurve(to: CGPoint(x: rect.maxX - r * 2, y: rect.maxY),
                       control: CGPoint(x: rect.maxX, y: rect.maxY))
        p.addLine(to: CGPoint(x: rect.minX + r * 2, y: rect.maxY))
        p.addQuadCurve(to: CGPoint(x: rect.minX + r, y: rect.maxY - r),
                       control: CGPoint(x: rect.minX, y: rect.maxY))
        p.closeSubpath()
        return p
    }
}

// MARK: - Eye

private struct Eye: View {
    /// 0 = fully closed, 1 = fully open.
    let open: CGFloat
    let color: Color

    var body: some View {
        ZStack {
            // Iris (the famous ragdoll blue)
            Capsule()
                .fill(color)
                .frame(width: 6, height: max(1.0, open * 9))
            // Pupil — vertical slit cat-style
            Capsule()
                .fill(Color.black)
                .frame(width: 2, height: max(1.0, open * 7))
            // Highlight — small white reflection (only visible when eyes are open enough)
            if open > 0.5 {
                Circle()
                    .fill(Color.white.opacity(0.9))
                    .frame(width: 1.5, height: 1.5)
                    .offset(x: -1, y: -2)
            }
        }
    }
}

// MARK: - Caption (side bubble)

/// Direction the bubble's tail points in. The cat is on the OPPOSITE
/// side of the tail. (Internal so PetController can decide which side to
/// publish based on screen-edge proximity.)
enum BubbleSide { case left, right }

private struct CaptionBubble: View {
    let text: String
    let mood: PetController.Mood
    /// Which way the bubble's tail points — toward the cat. If
    /// `pointing == .right`, the tail is on the bubble's right side and
    /// the cat is to the bubble's right.
    let pointing: BubbleSide

    var body: some View {
        Text(text)
            .font(.system(size: 11, weight: .medium))
            .foregroundStyle(.primary)
            .lineLimit(2)
            .truncationMode(.tail)
            .padding(.horizontal, 9)
            .padding(.vertical, 5)
            .background(
                BubbleShape(pointing: pointing)
                    .fill(Color(.sRGB, red: 0.99, green: 0.97, blue: 0.92, opacity: 0.97))
                    .overlay(
                        BubbleShape(pointing: pointing)
                            .stroke(Color.black.opacity(0.10), lineWidth: 0.6))
                    .shadow(color: Color.black.opacity(0.10), radius: 6, y: 2)
            )
            .frame(maxWidth: 130, alignment: pointing == .right ? .leading : .trailing)
    }
}

/// Rounded-rectangle with a small triangular "tail" sticking out to one
/// side, so the bubble reads as "the cat is saying this".
private struct BubbleShape: Shape {
    let pointing: BubbleSide

    func path(in rect: CGRect) -> Path {
        let r: CGFloat = 8                      // body corner radius
        let tailW: CGFloat = 6                  // how far the tail sticks out
        let tailH: CGFloat = 8                  // height of tail base
        var p = Path()

        // Reserve space on the pointing side for the tail
        let body: CGRect
        switch pointing {
        case .left:
            body = CGRect(x: rect.minX + tailW,
                          y: rect.minY,
                          width: rect.width - tailW,
                          height: rect.height)
        case .right:
            body = CGRect(x: rect.minX,
                          y: rect.minY,
                          width: rect.width - tailW,
                          height: rect.height)
        }

        p.addRoundedRect(in: body, cornerSize: CGSize(width: r, height: r))

        // Tail triangle
        let midY = rect.midY
        switch pointing {
        case .left:
            p.move(to: CGPoint(x: body.minX + 2, y: midY - tailH / 2))
            p.addLine(to: CGPoint(x: rect.minX, y: midY))
            p.addLine(to: CGPoint(x: body.minX + 2, y: midY + tailH / 2))
            p.closeSubpath()
        case .right:
            p.move(to: CGPoint(x: body.maxX - 2, y: midY - tailH / 2))
            p.addLine(to: CGPoint(x: rect.maxX, y: midY))
            p.addLine(to: CGPoint(x: body.maxX - 2, y: midY + tailH / 2))
            p.closeSubpath()
        }
        return p
    }
}
