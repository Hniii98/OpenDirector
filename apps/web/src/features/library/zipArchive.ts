/** Minimal ZIP reader/writer for project archives: UTF-8 names, stored or
 * deflated entries. Large .canvas packages are streamed by the Host. */

import { tNow } from "../../i18n/messages.ts";

export interface ZipEntry {
  /** Forward-slash path inside the archive. */
  path: string;
  data: Uint8Array;
  /** Deflate the bytes when that makes them smaller. Defaults to false. */
  compress?: boolean;
}

const UTF8_NAMES = 0x0800;
const STORED = 0;
const DEFLATED = 8;
/** Local header, file data and central directory offsets are 32-bit. */
const MAX_ARCHIVE_BYTES = 0xffffffff;

const crcTable = (() => {
  const table = new Uint32Array(256);
  for (let index = 0; index < 256; index++) {
    let value = index;
    for (let bit = 0; bit < 8; bit++)
      value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
    table[index] = value >>> 0;
  }
  return table;
})();

export function crc32(data: Uint8Array): number {
  let value = 0xffffffff;
  for (let index = 0; index < data.length; index++)
    value = crcTable[(value ^ data[index]!) & 0xff]! ^ (value >>> 8);
  return (value ^ 0xffffffff) >>> 0;
}

/** Raw deflate, or nothing when the platform has no CompressionStream. */
async function deflateRaw(data: Uint8Array): Promise<Uint8Array | undefined> {
  if (typeof CompressionStream === "undefined") return undefined;
  try {
    const stream = new Blob([data as BlobPart])
      .stream()
      .pipeThrough(new CompressionStream("deflate-raw"));
    return new Uint8Array(await new Response(stream).arrayBuffer());
  } catch {
    return undefined;
  }
}

function dosTimestamp(date: Date): { date: number; time: number } {
  const year = Math.max(1980, date.getFullYear());
  return {
    date: ((year - 1980) << 9) | ((date.getMonth() + 1) << 5) | date.getDate(),
    time:
      (date.getHours() << 11) |
      (date.getMinutes() << 5) |
      (date.getSeconds() >> 1),
  };
}

export async function createZip(
  entries: readonly ZipEntry[],
  now = new Date(),
): Promise<Blob> {
  const chunks: BlobPart[] = [];
  const directory: Uint8Array[] = [];
  let offset = 0;
  const stamp = dosTimestamp(now);
  for (const entry of entries) {
    const name = new TextEncoder().encode(entry.path);
    if (!entry.path || entry.path.startsWith("/") || entry.path.includes("\\"))
      throw new Error(tNow("errors.zip.path", { path: entry.path }));
    const compressed = entry.compress
      ? await deflateRaw(entry.data)
      : undefined;
    const useDeflate =
      compressed !== undefined && compressed.length < entry.data.length;
    const payload = useDeflate ? compressed! : entry.data;
    const method = useDeflate ? DEFLATED : STORED;
    const checksum = crc32(entry.data);
    const local = new Uint8Array(30 + name.length);
    const localView = new DataView(local.buffer);
    localView.setUint32(0, 0x04034b50, true);
    localView.setUint16(4, 20, true);
    localView.setUint16(6, UTF8_NAMES, true);
    localView.setUint16(8, method, true);
    localView.setUint16(10, stamp.time, true);
    localView.setUint16(12, stamp.date, true);
    localView.setUint32(14, checksum, true);
    localView.setUint32(18, payload.length, true);
    localView.setUint32(22, entry.data.length, true);
    localView.setUint16(26, name.length, true);
    localView.setUint16(28, 0, true);
    local.set(name, 30);
    const central = new Uint8Array(46 + name.length);
    const centralView = new DataView(central.buffer);
    centralView.setUint32(0, 0x02014b50, true);
    centralView.setUint16(4, 20, true);
    centralView.setUint16(6, 20, true);
    centralView.setUint16(8, UTF8_NAMES, true);
    centralView.setUint16(10, method, true);
    centralView.setUint16(12, stamp.time, true);
    centralView.setUint16(14, stamp.date, true);
    centralView.setUint32(16, checksum, true);
    centralView.setUint32(20, payload.length, true);
    centralView.setUint32(24, entry.data.length, true);
    centralView.setUint16(28, name.length, true);
    centralView.setUint32(42, offset, true);
    central.set(name, 46);
    chunks.push(local, payload as BlobPart);
    directory.push(central);
    offset += local.length + payload.length;
    if (offset > MAX_ARCHIVE_BYTES)
      throw new Error(tNow("errors.zip.exportSize"));
  }
  const directorySize = directory.reduce((size, item) => size + item.length, 0);
  const end = new Uint8Array(22);
  const endView = new DataView(end.buffer);
  endView.setUint32(0, 0x06054b50, true);
  endView.setUint16(8, entries.length, true);
  endView.setUint16(10, entries.length, true);
  endView.setUint32(12, directorySize, true);
  endView.setUint32(16, offset, true);
  return new Blob([...chunks, ...directory, end as BlobPart], {
    type: "application/zip",
  });
}

/** Raw inflate. Archives are only read in browsers that can decompress. */
async function inflateRaw(data: Uint8Array, expectedSize: number): Promise<Uint8Array> {
  if (typeof DecompressionStream === "undefined")
    throw new Error(tNow("errors.zip.unsupportedExtract"));
  try {
    const stream = new Blob([data as BlobPart])
      .stream()
      .pipeThrough(new DecompressionStream("deflate-raw"));
    const reader = stream.getReader();
    const chunks: Uint8Array[] = [];
    let length = 0;
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      length += value.length;
      if (length > expectedSize) {
        await reader.cancel();
        throw new Error(tNow("errors.zip.damaged"));
      }
      chunks.push(value);
    }
    const bytes = new Uint8Array(length);
    let offset = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, offset);
      offset += chunk.length;
    }
    return bytes;
  } catch {
    throw new Error(tNow("errors.zip.damaged"));
  }
}

const END_SIGNATURE = 0x06054b50;
const ZIP64_END_SIGNATURE = 0x06064b50;
const ZIP64_LOCATOR_SIGNATURE = 0x07064b50;
const ZIP64_EXTRA_ID = 0x0001;
const CENTRAL_SIGNATURE = 0x02014b50;
const LOCAL_SIGNATURE = 0x04034b50;

function readUint64AsSafeNumber(view: DataView, offset: number): number {
  const low = view.getUint32(offset, true);
  const high = view.getUint32(offset + 4, true);
  const value = high * 0x1_0000_0000 + low;
  if (!Number.isSafeInteger(value)) throw new Error(tNow("errors.zip.zip64"));
  return value;
}

function findEnd(view: DataView) {
  let end = -1;
  // The end record sits after the central directory; its comment is at most 64 KB.
  for (
    let index = view.byteLength - 22;
    index >= Math.max(0, view.byteLength - 65557);
    index--
  )
    if (view.getUint32(index, true) === END_SIGNATURE &&
        index + 22 + view.getUint16(index + 20, true) === view.byteLength) {
      end = index;
      break;
    }
  if (end < 0) throw new Error(tNow("errors.zip.notCanvas"));
  return end;
}

function nextEntry(view: DataView, offset: number) {
  if (offset + 46 > view.byteLength || view.getUint32(offset, true) !== CENTRAL_SIGNATURE)
    throw new Error(tNow("errors.zip.directoryDamaged"));
  const next = offset + 46 + view.getUint16(offset + 28, true) +
    view.getUint16(offset + 30, true) + view.getUint16(offset + 32, true);
  if (next > view.byteLength) throw new Error(tNow("errors.zip.directoryRange"));
  return next;
}

// Inline imports also hold decompressed bytes, base64 and the resulting document.
// Inspect the directory before any inflation, including highly compressed small ZIPs.
const INLINE_LIMIT = 64 * 1024 * 1024;
export async function needsStreamingZip(file: Blob): Promise<boolean> {
  if (file.size > INLINE_LIMIT) return true;
  const tail = new DataView(await file.slice(-65557).arrayBuffer());
  const end = findEnd(tail);
  const count = tail.getUint16(end + 10, true);
  const size = tail.getUint32(end + 12, true);
  const start = tail.getUint32(end + 16, true);
  if (count === 0xffff || size === MAX_ARCHIVE_BYTES || start === MAX_ARCHIVE_BYTES ||
      (end >= 20 && tail.getUint32(end - 20, true) === ZIP64_LOCATOR_SIGNATURE))
    return true;
  if (start + size > file.size - tail.byteLength + end)
    throw new Error(tNow("errors.zip.directoryRange"));
  const directory = new DataView(await file.slice(start, start + size).arrayBuffer());
  const decoder = new TextDecoder();
  let total = 0;
  let offset = 0;
  for (let i = 0; i < count; i++) {
    const next = nextEntry(directory, offset);
    // Checksums alone cannot validate media. Use the same Host probe before
    // switching projects for small media packages as for streaming imports.
    const nameLength = directory.getUint16(offset + 28, true);
    const name = decoder.decode(new Uint8Array(directory.buffer, offset + 46, nameLength));
    if (name.startsWith("assets/")) return true;
    const method = directory.getUint16(offset + 10, true);
    const packed = directory.getUint32(offset + 20, true);
    const plain = directory.getUint32(offset + 24, true);
    total += plain;
    if (total > INLINE_LIMIT || directory.getUint16(offset + 6, true) >= 45 ||
        packed === MAX_ARCHIVE_BYTES || directory.getUint32(offset + 42, true) === MAX_ARCHIVE_BYTES ||
        (method === DEFLATED && typeof DecompressionStream === "undefined")) return true;
    if (method === STORED && packed !== plain)
      throw new Error(tNow("errors.zip.entryDamaged"));
    offset = next;
  }
  if (offset !== size) throw new Error(tNow("errors.zip.directoryDamaged"));
  return false;
}

/** Reads every file of an archive, verifying its checksum as it goes. */
export async function readZip(
  archive: Blob | ArrayBuffer | Uint8Array,
): Promise<Map<string, Uint8Array>> {
  const bytes =
    archive instanceof Uint8Array
      ? archive
      : new Uint8Array(
          archive instanceof ArrayBuffer
            ? archive
            : await archive.arrayBuffer(),
        );
  if (bytes.length < 22) throw new Error(tNow("errors.zip.notCanvas"));
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const end = findEnd(view);
  let count = view.getUint16(end + 10, true);
  let size = view.getUint32(end + 12, true);
  let start = view.getUint32(end + 16, true);
  if (
    count === 0xffff ||
    size === MAX_ARCHIVE_BYTES ||
    start === MAX_ARCHIVE_BYTES
  ) {
    const locatorOffset = end - 20;
    if (
      locatorOffset < 0 ||
      view.getUint32(locatorOffset, true) !== ZIP64_LOCATOR_SIGNATURE
    )
      throw new Error(tNow("errors.zip.zip64"));
    const eocd64Offset = readUint64AsSafeNumber(view, locatorOffset + 8);
    if (
      eocd64Offset + 56 > locatorOffset ||
      view.getUint32(eocd64Offset, true) !== ZIP64_END_SIGNATURE
    )
      throw new Error(tNow("errors.zip.zip64"));
    count = readUint64AsSafeNumber(view, eocd64Offset + 32);
    size = readUint64AsSafeNumber(view, eocd64Offset + 40);
    start = readUint64AsSafeNumber(view, eocd64Offset + 48);
  }
  if (start + size > bytes.length) throw new Error(tNow("errors.zip.directoryRange"));
  const files = new Map<string, Uint8Array>();
  let offset = start;
  for (let index = 0; index < count; index++) {
    const next = nextEntry(view, offset);
    const flags = view.getUint16(offset + 8, true);
    const method = view.getUint16(offset + 10, true);
    const checksum = view.getUint32(offset + 16, true);
    let compressedSize = view.getUint32(offset + 20, true);
    let plainSize = view.getUint32(offset + 24, true);
    const nameLength = view.getUint16(offset + 28, true);
    const extraLength = view.getUint16(offset + 30, true);
    let local = view.getUint32(offset + 42, true);
    const name = new TextDecoder().decode(
      bytes.subarray(offset + 46, offset + 46 + nameLength),
    );
    if (files.has(name) || /[\\:\x00]/.test(name) || name.replace(/\/$/, "").split("/").some((part) => !part || part === "." || part === ".."))
      throw new Error(tNow("errors.zip.path", { path: name }));
    if (flags & 0x0001) throw new Error(tNow("errors.zip.encrypted", { name }));
    if (
      compressedSize === MAX_ARCHIVE_BYTES ||
      plainSize === MAX_ARCHIVE_BYTES ||
      local === MAX_ARCHIVE_BYTES
    ) {
      let extraCursor = offset + 46 + nameLength;
      const extraEnd = extraCursor + extraLength;
      let resolvedZip64 = false;
      while (extraCursor + 4 <= extraEnd && extraEnd <= bytes.length) {
        const headerId = view.getUint16(extraCursor, true);
        const dataSize = view.getUint16(extraCursor + 2, true);
        const fieldStart = extraCursor + 4;
        if (fieldStart + dataSize > extraEnd) break;
        if (headerId === ZIP64_EXTRA_ID) {
          let cursor = fieldStart;
          if (plainSize === MAX_ARCHIVE_BYTES) {
            if (cursor + 8 > fieldStart + dataSize) throw new Error(tNow("errors.zip.zip64"));
            plainSize = readUint64AsSafeNumber(view, cursor);
            cursor += 8;
          }
          if (compressedSize === MAX_ARCHIVE_BYTES) {
            if (cursor + 8 > fieldStart + dataSize) throw new Error(tNow("errors.zip.zip64"));
            compressedSize = readUint64AsSafeNumber(view, cursor);
            cursor += 8;
          }
          if (local === MAX_ARCHIVE_BYTES) {
            if (cursor + 8 > fieldStart + dataSize) throw new Error(tNow("errors.zip.zip64"));
            local = readUint64AsSafeNumber(view, cursor);
          }
          resolvedZip64 = true;
          break;
        }
        extraCursor = fieldStart + dataSize;
      }
      if (!resolvedZip64) throw new Error(tNow("errors.zip.zip64"));
    }
    if (
      local + 30 > bytes.length ||
      view.getUint32(local, true) !== LOCAL_SIGNATURE
    )
      throw new Error(tNow("errors.zip.entryDamaged"));
    const dataStart =
      local +
      30 +
      view.getUint16(local + 26, true) +
      view.getUint16(local + 28, true);
    if (dataStart + compressedSize > bytes.length)
      throw new Error(tNow("errors.zip.entryRange"));
    const raw = bytes.subarray(dataStart, dataStart + compressedSize);
    const data =
      method === STORED
        ? raw
        : method === DEFLATED
          ? await inflateRaw(raw, plainSize)
          : (() => {
              throw new Error(tNow("errors.zip.unsupportedMethod", { method }));
            })();
    if (data.length !== plainSize || crc32(data) !== checksum)
      throw new Error(tNow("errors.zip.checksum", { name }));
    files.set(name, data);
    offset = next;
  }
  return files;
}
