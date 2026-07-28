import Foundation
import CoreGraphics
import SQLite3

private let SQLITE_TRANSIENT = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

final class Store {
    static let shared = Store()
    private var db: OpaquePointer?
    private let queue = DispatchQueue(label: "ai.proactive.focusguardian.store", qos: .utility)

    init() {
        ConfigLoader.ensureDirs()
        let path = ConfigLoader.dbURL.path
        if sqlite3_open_v2(path, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE | SQLITE_OPEN_FULLMUTEX, nil) != SQLITE_OK {
            Log.e(Log.writer, "Failed to open db: \(String(cString: sqlite3_errmsg(db)))")
            return
        }
        exec("PRAGMA journal_mode=WAL;")
        exec("PRAGMA synchronous=NORMAL;")
        exec("PRAGMA foreign_keys=ON;")
        migrate()
    }

    deinit { sqlite3_close(db) }

    private func exec(_ sql: String, silentOnDuplicateColumn: Bool = false) {
        var err: UnsafeMutablePointer<CChar>?
        if sqlite3_exec(db, sql, nil, nil, &err) != SQLITE_OK {
            if let err {
                let msg = String(cString: err)
                if !(silentOnDuplicateColumn && msg.contains("duplicate column")) {
                    Log.e(Log.writer, "SQL error: \(msg)")
                }
                sqlite3_free(err)
            }
        }
    }
    /// Convenience for idempotent ALTER TABLE ... ADD COLUMN migrations:
    /// suppresses the expected "duplicate column" error on subsequent boots.
    private func addColumn(_ sql: String) { exec(sql, silentOnDuplicateColumn: true) }

    private func migrate() {
        exec("""
        CREATE TABLE IF NOT EXISTS captures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            app_name TEXT NOT NULL,
            bundle_id TEXT,
            window_title TEXT,
            event_type TEXT,
            focused_role TEXT,
            focused_value TEXT,
            url TEXT,
            content_hash TEXT NOT NULL,
            json_path TEXT,
            screenshot_path TEXT,
            ocr_text TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_captures_ts ON captures(ts);
        CREATE INDEX IF NOT EXISTS idx_captures_hash ON captures(content_hash);

        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            start_ts TEXT NOT NULL,
            end_ts TEXT,
            primary_app TEXT,
            cut_reason TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            flush_end TEXT,
            classified_end TEXT,
            goal TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions(status);

        CREATE TABLE IF NOT EXISTS timeline_blocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            window_start TEXT NOT NULL,
            window_end TEXT NOT NULL,
            session_id INTEGER,
            content TEXT NOT NULL,
            apps TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(session_id) REFERENCES sessions(id)
        );
        CREATE INDEX IF NOT EXISTS idx_blocks_session ON timeline_blocks(session_id);
        CREATE INDEX IF NOT EXISTS idx_blocks_window ON timeline_blocks(window_start);

        CREATE TABLE IF NOT EXISTS memory_files (
            path TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            description TEXT,
            entry_count INTEGER DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """)

        // Best-effort additive migrations (idempotent)
        addColumn("ALTER TABLE captures ADD COLUMN screenshot_path TEXT;")
        addColumn("ALTER TABLE captures ADD COLUMN ocr_text TEXT;")
        // Rich AX columns
        addColumn("ALTER TABLE captures ADD COLUMN focused_subrole TEXT;")
        addColumn("ALTER TABLE captures ADD COLUMN char_count INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN cursor_line INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN selected_text TEXT;")
        addColumn("ALTER TABLE captures ADD COLUMN selection_loc INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN selection_len INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN document_path TEXT;")
        addColumn("ALTER TABLE captures ADD COLUMN web_text TEXT;")
        addColumn("ALTER TABLE captures ADD COLUMN window_x REAL;")
        addColumn("ALTER TABLE captures ADD COLUMN window_y REAL;")
        addColumn("ALTER TABLE captures ADD COLUMN window_w REAL;")
        addColumn("ALTER TABLE captures ADD COLUMN window_h REAL;")
        addColumn("ALTER TABLE captures ADD COLUMN is_minimized INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN is_fullscreen INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN is_frontmost INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN is_hidden INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN app_window_titles TEXT;")
        // Round 2 of the AX-extreme push: structural + semantic + activity rates
        addColumn("ALTER TABLE captures ADD COLUMN placeholder_text TEXT;")
        addColumn("ALTER TABLE captures ADD COLUMN help_text TEXT;")
        addColumn("ALTER TABLE captures ADD COLUMN window_structure TEXT;")
        addColumn("ALTER TABLE captures ADD COLUMN visible_loc INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN visible_len INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN typing_rate INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN selection_rate INTEGER;")
        addColumn("ALTER TABLE captures ADD COLUMN focus_switch_rate INTEGER;")
    }

    // MARK: - Captures

    func insertCapture(_ c: CaptureRecord) -> Int64 {
        return queue.sync {
            let sql = """
            INSERT INTO captures (
                ts, app_name, bundle_id, window_title, event_type,
                focused_role, focused_value, url, content_hash, json_path,
                screenshot_path, ocr_text,
                focused_subrole, char_count, cursor_line,
                selected_text, selection_loc, selection_len,
                document_path, web_text,
                window_x, window_y, window_w, window_h,
                is_minimized, is_fullscreen, is_frontmost, is_hidden,
                app_window_titles,
                placeholder_text, help_text, window_structure,
                visible_loc, visible_len,
                typing_rate, selection_rate, focus_switch_rate
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return -1 }
            defer { sqlite3_finalize(stmt) }
            sqlite3_bind_text(stmt, 1, c.timestamp, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 2, c.appName, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 3, c.bundleId ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 4, c.windowTitle, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 5, c.eventType, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 6, c.focusedRole ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 7, c.focusedValue ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 8, c.url ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 9, c.contentHash, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 10, c.jsonPath ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 11, c.screenshotPath ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 12, c.ocrText ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 13, c.focusedSubrole ?? "", -1, SQLITE_TRANSIENT)
            // CRITICAL: clamping ints — same trap risk as visibleLoc/Len
            // below. WebKit-rendered Safari pages report enormous AX
            // text ranges; charCount of a long page can exceed Int32.max.
            if let n = c.charCount { sqlite3_bind_int(stmt, 14, Int32(clamping: n)) } else { sqlite3_bind_null(stmt, 14) }
            if let n = c.cursorLine { sqlite3_bind_int(stmt, 15, Int32(clamping: n)) } else { sqlite3_bind_null(stmt, 15) }
            sqlite3_bind_text(stmt, 16, c.selectedText ?? "", -1, SQLITE_TRANSIENT)
            if let n = c.selectionLoc { sqlite3_bind_int(stmt, 17, Int32(clamping: n)) } else { sqlite3_bind_null(stmt, 17) }
            if let n = c.selectionLen { sqlite3_bind_int(stmt, 18, Int32(clamping: n)) } else { sqlite3_bind_null(stmt, 18) }
            sqlite3_bind_text(stmt, 19, c.documentPath ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 20, c.webText ?? "", -1, SQLITE_TRANSIENT)
            if let r = c.windowFrame {
                sqlite3_bind_double(stmt, 21, Double(r.origin.x))
                sqlite3_bind_double(stmt, 22, Double(r.origin.y))
                sqlite3_bind_double(stmt, 23, Double(r.size.width))
                sqlite3_bind_double(stmt, 24, Double(r.size.height))
            } else {
                sqlite3_bind_null(stmt, 21); sqlite3_bind_null(stmt, 22)
                sqlite3_bind_null(stmt, 23); sqlite3_bind_null(stmt, 24)
            }
            if let b = c.isMinimized { sqlite3_bind_int(stmt, 25, b ? 1 : 0) } else { sqlite3_bind_null(stmt, 25) }
            if let b = c.isFullscreen { sqlite3_bind_int(stmt, 26, b ? 1 : 0) } else { sqlite3_bind_null(stmt, 26) }
            if let b = c.isFrontmost { sqlite3_bind_int(stmt, 27, b ? 1 : 0) } else { sqlite3_bind_null(stmt, 27) }
            if let b = c.isHidden { sqlite3_bind_int(stmt, 28, b ? 1 : 0) } else { sqlite3_bind_null(stmt, 28) }
            let titles = (c.appWindowTitles ?? []).joined(separator: " | ")
            sqlite3_bind_text(stmt, 29, titles, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 30, c.placeholderText ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 31, c.helpText ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 32, c.windowStructure ?? "", -1, SQLITE_TRANSIENT)
            // CRITICAL: use Int32(clamping:) instead of Int32(_:) — the
            // latter traps with "Not enough bits to represent the passed
            // value" (SIGTRAP) when n > Int32.max. WebKit's AX tree on
            // some Safari pages reports visibleLoc/visibleLen in the
            // hundreds of millions (whole-page DOM as a single text
            // run), and typingRate/selectionRate were also vulnerable.
            // Clamp all integer fields before binding.
            if let n = c.visibleLoc { sqlite3_bind_int(stmt, 33, Int32(clamping: n)) } else { sqlite3_bind_null(stmt, 33) }
            if let n = c.visibleLen { sqlite3_bind_int(stmt, 34, Int32(clamping: n)) } else { sqlite3_bind_null(stmt, 34) }
            if let n = c.typingRatePerMin { sqlite3_bind_int(stmt, 35, Int32(clamping: n)) } else { sqlite3_bind_null(stmt, 35) }
            if let n = c.selectionRatePerMin { sqlite3_bind_int(stmt, 36, Int32(clamping: n)) } else { sqlite3_bind_null(stmt, 36) }
            if let n = c.focusSwitchRatePerMin { sqlite3_bind_int(stmt, 37, Int32(clamping: n)) } else { sqlite3_bind_null(stmt, 37) }
            sqlite3_step(stmt)
            return sqlite3_last_insert_rowid(db)
        }
    }

    func updateCaptureScreenshot(id: Int64, screenshotPath: String, ocrText: String) {
        queue.sync {
            let sql = "UPDATE captures SET screenshot_path = ?, ocr_text = ? WHERE id = ?"
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return }
            defer { sqlite3_finalize(stmt) }
            sqlite3_bind_text(stmt, 1, screenshotPath, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 2, ocrText, -1, SQLITE_TRANSIENT)
            sqlite3_bind_int64(stmt, 3, id)
            sqlite3_step(stmt)
        }
    }

    /// All capture columns in canonical order. Keep callers + readRow in sync.
    private static let captureSelectColumns = """
    ts, app_name, bundle_id, window_title, event_type,
    focused_role, focused_value, url, content_hash,
    screenshot_path, ocr_text,
    focused_subrole, char_count, cursor_line,
    selected_text, selection_loc, selection_len,
    document_path, web_text,
    window_x, window_y, window_w, window_h,
    is_minimized, is_fullscreen, is_frontmost, is_hidden,
    app_window_titles,
    placeholder_text, help_text, window_structure,
    visible_loc, visible_len,
    typing_rate, selection_rate, focus_switch_rate
    """

    private func readCapture(stmt: OpaquePointer?) -> CaptureRecord {
        func textOrNil(_ idx: Int32) -> String? {
            guard sqlite3_column_type(stmt, idx) != SQLITE_NULL else { return nil }
            guard let p = sqlite3_column_text(stmt, idx) else { return nil }
            let s = String(cString: p)
            return s.isEmpty ? nil : s
        }
        func intOrNil(_ idx: Int32) -> Int? {
            guard sqlite3_column_type(stmt, idx) != SQLITE_NULL else { return nil }
            return Int(sqlite3_column_int(stmt, idx))
        }
        func boolOrNil(_ idx: Int32) -> Bool? {
            guard sqlite3_column_type(stmt, idx) != SQLITE_NULL else { return nil }
            return sqlite3_column_int(stmt, idx) != 0
        }
        func doubleOrNil(_ idx: Int32) -> Double? {
            guard sqlite3_column_type(stmt, idx) != SQLITE_NULL else { return nil }
            return sqlite3_column_double(stmt, idx)
        }

        var rec = CaptureRecord(
            timestamp: String(cString: sqlite3_column_text(stmt, 0)),
            appName: String(cString: sqlite3_column_text(stmt, 1)),
            bundleId: textOrNil(2),
            windowTitle: textOrNil(3) ?? "",
            eventType: textOrNil(4) ?? "",
            focusedRole: textOrNil(5),
            focusedValue: textOrNil(6),
            url: textOrNil(7),
            contentHash: textOrNil(8) ?? "",
            jsonPath: nil,
            screenshotPath: textOrNil(9),
            ocrText: textOrNil(10)
        )
        rec.focusedSubrole = textOrNil(11)
        rec.charCount = intOrNil(12)
        rec.cursorLine = intOrNil(13)
        rec.selectedText = textOrNil(14)
        rec.selectionLoc = intOrNil(15)
        rec.selectionLen = intOrNil(16)
        rec.documentPath = textOrNil(17)
        rec.webText = textOrNil(18)
        if let x = doubleOrNil(19), let y = doubleOrNil(20),
           let w = doubleOrNil(21), let h = doubleOrNil(22) {
            rec.windowFrame = CGRect(x: x, y: y, width: w, height: h)
        }
        rec.isMinimized = boolOrNil(23)
        rec.isFullscreen = boolOrNil(24)
        rec.isFrontmost = boolOrNil(25)
        rec.isHidden = boolOrNil(26)
        if let t = textOrNil(27) {
            rec.appWindowTitles = t.split(separator: "|").map { $0.trimmingCharacters(in: .whitespaces) }
        }
        rec.placeholderText = textOrNil(28)
        rec.helpText = textOrNil(29)
        rec.windowStructure = textOrNil(30)
        rec.visibleLoc = intOrNil(31)
        rec.visibleLen = intOrNil(32)
        rec.typingRatePerMin = intOrNil(33)
        rec.selectionRatePerMin = intOrNil(34)
        rec.focusSwitchRatePerMin = intOrNil(35)
        return rec
    }

    func recentCaptures(limit: Int = 50) -> [CaptureRecord] {
        return queue.sync {
            var out: [CaptureRecord] = []
            let sql = "SELECT \(Self.captureSelectColumns) FROM captures ORDER BY id DESC LIMIT ?"
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return [] }
            defer { sqlite3_finalize(stmt) }
            sqlite3_bind_int(stmt, 1, Int32(limit))
            while sqlite3_step(stmt) == SQLITE_ROW {
                out.append(readCapture(stmt: stmt))
            }
            return out
        }
    }

    func capturesBetween(start: String, end: String) -> [CaptureRecord] {
        return queue.sync {
            var out: [CaptureRecord] = []
            let sql = "SELECT \(Self.captureSelectColumns) FROM captures WHERE ts >= ? AND ts < ? ORDER BY ts ASC"
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return [] }
            defer { sqlite3_finalize(stmt) }
            sqlite3_bind_text(stmt, 1, start, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 2, end, -1, SQLITE_TRANSIENT)
            while sqlite3_step(stmt) == SQLITE_ROW {
                out.append(readCapture(stmt: stmt))
            }
            return out
        }
    }

    // MARK: - Sessions

    func openSession(startTs: String, goal: String?) -> Int64 {
        return queue.sync {
            let sql = "INSERT INTO sessions (start_ts, status, goal) VALUES (?, 'active', ?)"
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return -1 }
            defer { sqlite3_finalize(stmt) }
            sqlite3_bind_text(stmt, 1, startTs, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 2, goal ?? "", -1, SQLITE_TRANSIENT)
            sqlite3_step(stmt)
            return sqlite3_last_insert_rowid(db)
        }
    }

    func closeSession(id: Int64, endTs: String, primaryApp: String, cutReason: String) {
        queue.sync {
            let sql = "UPDATE sessions SET end_ts = ?, primary_app = ?, cut_reason = ?, status = 'ended' WHERE id = ?"
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return }
            defer { sqlite3_finalize(stmt) }
            sqlite3_bind_text(stmt, 1, endTs, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 2, primaryApp, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 3, cutReason, -1, SQLITE_TRANSIENT)
            sqlite3_bind_int64(stmt, 4, id)
            sqlite3_step(stmt)
        }
    }

    func currentActiveSession() -> SessionRecord? {
        return queue.sync {
            let sql = "SELECT id, start_ts, end_ts, primary_app, cut_reason, status, goal FROM sessions WHERE status = 'active' ORDER BY id DESC LIMIT 1"
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return nil }
            defer { sqlite3_finalize(stmt) }
            if sqlite3_step(stmt) == SQLITE_ROW {
                return SessionRecord(
                    id: sqlite3_column_int64(stmt, 0),
                    startTs: String(cString: sqlite3_column_text(stmt, 1)),
                    endTs: sqlite3_column_text(stmt, 2).map { String(cString: $0) },
                    primaryApp: sqlite3_column_text(stmt, 3).map { String(cString: $0) },
                    cutReason: sqlite3_column_text(stmt, 4).map { String(cString: $0) },
                    status: String(cString: sqlite3_column_text(stmt, 5)),
                    goal: sqlite3_column_text(stmt, 6).map { String(cString: $0) }
                )
            }
            return nil
        }
    }

    /// Find the session that was running at a given moment.
    /// Returns the session whose [start_ts, end_ts) span contains `ts`. If the
    /// session is still active (end_ts is NULL), accepts any ts >= start_ts.
    /// Used by Compressor to attribute timeline blocks to the correct session
    /// even after that session has ended (LLM calls take 1-3s, the window can
    /// close mid-call).
    func sessionContaining(timestamp ts: String) -> SessionRecord? {
        return queue.sync {
            let sql = """
            SELECT id, start_ts, end_ts, primary_app, cut_reason, status, goal
            FROM sessions
            WHERE start_ts <= ?
              AND (end_ts IS NULL OR end_ts = '' OR end_ts > ?)
            ORDER BY id DESC LIMIT 1
            """
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return nil }
            defer { sqlite3_finalize(stmt) }
            sqlite3_bind_text(stmt, 1, ts, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 2, ts, -1, SQLITE_TRANSIENT)
            if sqlite3_step(stmt) == SQLITE_ROW {
                return SessionRecord(
                    id: sqlite3_column_int64(stmt, 0),
                    startTs: String(cString: sqlite3_column_text(stmt, 1)),
                    endTs: sqlite3_column_text(stmt, 2).map { String(cString: $0) },
                    primaryApp: sqlite3_column_text(stmt, 3).map { String(cString: $0) },
                    cutReason: sqlite3_column_text(stmt, 4).map { String(cString: $0) },
                    status: String(cString: sqlite3_column_text(stmt, 5)),
                    goal: sqlite3_column_text(stmt, 6).map { String(cString: $0) }
                )
            }
            return nil
        }
    }

    // MARK: - Timeline blocks

    func insertTimelineBlock(_ b: TimelineBlock) {
        queue.sync {
            let sql = "INSERT INTO timeline_blocks (window_start, window_end, session_id, content, apps) VALUES (?, ?, ?, ?, ?)"
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return }
            defer { sqlite3_finalize(stmt) }
            sqlite3_bind_text(stmt, 1, b.windowStart, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 2, b.windowEnd, -1, SQLITE_TRANSIENT)
            if let sid = b.sessionId { sqlite3_bind_int64(stmt, 3, sid) } else { sqlite3_bind_null(stmt, 3) }
            sqlite3_bind_text(stmt, 4, b.content, -1, SQLITE_TRANSIENT)
            sqlite3_bind_text(stmt, 5, b.apps, -1, SQLITE_TRANSIENT)
            sqlite3_step(stmt)
        }
    }

    func recentTimelineBlocks(limit: Int = 30) -> [TimelineBlock] {
        return queue.sync {
            var out: [TimelineBlock] = []
            let sql = "SELECT id, window_start, window_end, session_id, content, apps FROM timeline_blocks ORDER BY id DESC LIMIT ?"
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else { return [] }
            defer { sqlite3_finalize(stmt) }
            sqlite3_bind_int(stmt, 1, Int32(limit))
            while sqlite3_step(stmt) == SQLITE_ROW {
                out.append(TimelineBlock(
                    id: sqlite3_column_int64(stmt, 0),
                    windowStart: String(cString: sqlite3_column_text(stmt, 1)),
                    windowEnd: String(cString: sqlite3_column_text(stmt, 2)),
                    sessionId: sqlite3_column_type(stmt, 3) == SQLITE_NULL ? nil : sqlite3_column_int64(stmt, 3),
                    content: String(cString: sqlite3_column_text(stmt, 4)),
                    apps: String(cString: sqlite3_column_text(stmt, 5))
                ))
            }
            return out
        }
    }

}

// MARK: - Records

struct CaptureRecord {
    let timestamp: String
    let appName: String
    let bundleId: String?
    let windowTitle: String
    let eventType: String
    let focusedRole: String?
    let focusedValue: String?
    let url: String?
    let contentHash: String
    let jsonPath: String?
    var screenshotPath: String?
    var ocrText: String?

    // Rich AX columns — all optional. When the screenshot tick inserts a
    // synthetic capture, only ocrText/screenshotPath/window-fields are set.
    var focusedSubrole: String? = nil
    var charCount: Int? = nil
    var cursorLine: Int? = nil
    var selectedText: String? = nil
    var selectionLoc: Int? = nil
    var selectionLen: Int? = nil
    var documentPath: String? = nil
    var webText: String? = nil
    var windowFrame: CGRect? = nil
    var isMinimized: Bool? = nil
    var isFullscreen: Bool? = nil
    var isFrontmost: Bool? = nil
    var isHidden: Bool? = nil
    var appWindowTitles: [String]? = nil

    // Round 2
    var placeholderText: String? = nil
    var helpText: String? = nil
    var windowStructure: String? = nil
    var visibleLoc: Int? = nil
    var visibleLen: Int? = nil
    var typingRatePerMin: Int? = nil
    var selectionRatePerMin: Int? = nil
    var focusSwitchRatePerMin: Int? = nil
}

struct SessionRecord {
    let id: Int64
    let startTs: String
    let endTs: String?
    let primaryApp: String?
    let cutReason: String?
    let status: String
    let goal: String?
}

struct TimelineBlock {
    let id: Int64
    let windowStart: String
    let windowEnd: String
    let sessionId: Int64?
    let content: String
    let apps: String
}

enum ISO8601 {
    static let formatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        f.timeZone = TimeZone.current
        return f
    }()

    static func now() -> String {
        return formatter.string(from: Date())
    }

    static func from(_ date: Date) -> String {
        return formatter.string(from: date)
    }

    static func parse(_ s: String) -> Date? {
        return formatter.date(from: s)
    }
}
