import Foundation
import Compression
import zlib

/// Minimal gzip compress / decompress for the SAUC binary protocol.
///
/// Volcengine docs say the compression bit refers to "gzip"; in practice
/// SAUC also accepts raw zlib payloads, but we use real gzip (with the
/// 10-byte header + CRC32 + ISIZE trailer) to be safe. We use `zlib`'s
/// `deflateInit2` with `windowBits=15+16` (= 31), which is the documented
/// way to ask zlib to write a gzip wrapper.
enum GzipCompressor {

    static func compress(_ src: Data) -> Data? {
        if src.isEmpty {
            // Empty gzip stream — produce the 20-byte canonical empty
            // gzip blob. This matters because SAUC sends a final
            // zero-length audio packet that's still expected to be a
            // valid gzip frame.
            return Data([
                0x1f, 0x8b, 0x08, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03,
                0x03, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00
            ])
        }
        var stream = z_stream()
        stream.next_in = UnsafeMutablePointer(mutating: (src as NSData).bytes.assumingMemoryBound(to: Bytef.self))
        stream.avail_in = uInt(src.count)

        var status = deflateInit2_(&stream,
                                   Z_DEFAULT_COMPRESSION,
                                   Z_DEFLATED,
                                   31,                   // 15 + 16 → gzip wrapper
                                   8,                    // memLevel default
                                   Z_DEFAULT_STRATEGY,
                                   ZLIB_VERSION,
                                   Int32(MemoryLayout<z_stream>.size))
        guard status == Z_OK else { return nil }
        defer { deflateEnd(&stream) }

        var output = Data()
        let bufferSize = 16 * 1024
        var buffer = Data(count: bufferSize)
        repeat {
            buffer.withUnsafeMutableBytes { rawBuf in
                stream.next_out = rawBuf.bindMemory(to: Bytef.self).baseAddress!
                stream.avail_out = uInt(bufferSize)
                status = deflate(&stream, Z_FINISH)
            }
            let produced = bufferSize - Int(stream.avail_out)
            if produced > 0 { output.append(buffer.prefix(produced)) }
        } while status == Z_OK
        return status == Z_STREAM_END ? output : nil
    }

    static func decompress(_ src: Data) -> Data? {
        if src.isEmpty { return Data() }
        var stream = z_stream()
        stream.next_in = UnsafeMutablePointer(mutating: (src as NSData).bytes.assumingMemoryBound(to: Bytef.self))
        stream.avail_in = uInt(src.count)

        // 15 + 32 → automatic detection (zlib OR gzip)
        var status = inflateInit2_(&stream, 47,
                                   ZLIB_VERSION,
                                   Int32(MemoryLayout<z_stream>.size))
        guard status == Z_OK else { return nil }
        defer { inflateEnd(&stream) }

        var output = Data()
        let bufferSize = 16 * 1024
        var buffer = Data(count: bufferSize)
        repeat {
            buffer.withUnsafeMutableBytes { rawBuf in
                stream.next_out = rawBuf.bindMemory(to: Bytef.self).baseAddress!
                stream.avail_out = uInt(bufferSize)
                status = inflate(&stream, Z_NO_FLUSH)
            }
            let produced = bufferSize - Int(stream.avail_out)
            if produced > 0 { output.append(buffer.prefix(produced)) }
        } while status == Z_OK
        return (status == Z_STREAM_END || status == Z_BUF_ERROR) ? output : nil
    }
}
