/**
 * defib protocol module — CRC-16, frame encoding, boot file parsing.
 * Shared between the web UI (index.html) and Node.js tests.
 */

// CRC-16/CCITT lookup table (polynomial 0x1021)
const CRC_TABLE = [
  0x0000,0x1021,0x2042,0x3063,0x4084,0x50a5,0x60c6,0x70e7,
  0x8108,0x9129,0xa14a,0xb16b,0xc18c,0xd1ad,0xe1ce,0xf1ef,
  0x1231,0x0210,0x3273,0x2252,0x52b5,0x4294,0x72f7,0x62d6,
  0x9339,0x8318,0xb37b,0xa35a,0xd3bd,0xc39c,0xf3ff,0xe3de,
  0x2462,0x3443,0x0420,0x1401,0x64e6,0x74c7,0x44a4,0x5485,
  0xa56a,0xb54b,0x8528,0x9509,0xe5ee,0xf5cf,0xc5ac,0xd58d,
  0x3653,0x2672,0x1611,0x0630,0x76d7,0x66f6,0x5695,0x46b4,
  0xb75b,0xa77a,0x9719,0x8738,0xf7df,0xe7fe,0xd79d,0xc7bc,
  0x48c4,0x58e5,0x6886,0x78a7,0x0840,0x1861,0x2802,0x3823,
  0xc9cc,0xd9ed,0xe98e,0xf9af,0x8948,0x9969,0xa90a,0xb92b,
  0x5af5,0x4ad4,0x7ab7,0x6a96,0x1a71,0x0a50,0x3a33,0x2a12,
  0xdbfd,0xcbdc,0xfbbf,0xeb9e,0x9b79,0x8b58,0xbb3b,0xab1a,
  0x6ca6,0x7c87,0x4ce4,0x5cc5,0x2c22,0x3c03,0x0c60,0x1c41,
  0xedae,0xfd8f,0xcdec,0xddcd,0xad2a,0xbd0b,0x8d68,0x9d49,
  0x7e97,0x6eb6,0x5ed5,0x4ef4,0x3e13,0x2e32,0x1e51,0x0e70,
  0xff9f,0xefbe,0xdfdd,0xcffc,0xbf1b,0xaf3a,0x9f59,0x8f78,
  0x9188,0x81a9,0xb1ca,0xa1eb,0xd10c,0xc12d,0xf14e,0xe16f,
  0x1080,0x00a1,0x30c2,0x20e3,0x5004,0x4025,0x7046,0x6067,
  0x83b9,0x9398,0xa3fb,0xb3da,0xc33d,0xd31c,0xe37f,0xf35e,
  0x02b1,0x1290,0x22f3,0x32d2,0x4235,0x5214,0x6277,0x7256,
  0xb5ea,0xa5cb,0x95a8,0x8589,0xf56e,0xe54f,0xd52c,0xc50d,
  0x34e2,0x24c3,0x14a0,0x0481,0x7466,0x6447,0x5424,0x4405,
  0xa7db,0xb7fa,0x8799,0x97b8,0xe75f,0xf77e,0xc71d,0xd73c,
  0x26d3,0x36f2,0x0691,0x16b0,0x6657,0x7676,0x4615,0x5634,
  0xd94c,0xc96d,0xf90e,0xe92f,0x99c8,0x89e9,0xb98a,0xa9ab,
  0x5844,0x4865,0x7806,0x6827,0x18c0,0x08e1,0x3882,0x28a3,
  0xcb7d,0xdb5c,0xeb3f,0xfb1e,0x8bf9,0x9bd8,0xabbb,0xbb9a,
  0x4a75,0x5a54,0x6a37,0x7a16,0x0af1,0x1ad0,0x2ab3,0x3a92,
  0xfd2e,0xed0f,0xdd6c,0xcd4d,0xbdaa,0xad8b,0x9de8,0x8dc9,
  0x7c26,0x6c07,0x5c64,0x4c45,0x3ca2,0x2c83,0x1ce0,0x0cc1,
  0xef1f,0xff3e,0xcf5d,0xdf7c,0xaf9b,0xbfba,0x8fd9,0x9ff8,
  0x6e17,0x7e36,0x4e55,0x5e74,0x2e93,0x3eb2,0x0ed1,0x1ef0,
];

function calcCrc(data, crc = 0) {
  for (const b of data) crc = ((crc << 8) | b) ^ CRC_TABLE[(crc >> 8) & 0xff];
  for (let i = 0; i < 2; i++) crc = ((crc << 8) | 0) ^ CRC_TABLE[(crc >> 8) & 0xff];
  return crc & 0xffff;
}

function appendCrc(data) {
  const crc = calcCrc(data);
  const out = new Uint8Array(data.length + 2);
  out.set(data);
  out[data.length] = (crc >> 8) & 0xff;
  out[data.length + 1] = crc & 0xff;
  return out;
}

function appendCrcLE(data) {
  const crc = calcCrc(data);
  const out = new Uint8Array(data.length + 2);
  out.set(data);
  out[data.length] = crc & 0xff;
  out[data.length + 1] = (crc >> 8) & 0xff;
  return out;
}

function verifyCrc(frame) {
  if (frame.length < 3) return false;
  const payload = frame.slice(0, frame.length - 2);
  const expected = (frame[frame.length - 2] << 8) | frame[frame.length - 1];
  return calcCrc(payload) === expected;
}

// Frame builders
function buildHeadFrame(length, address) {
  const f = new Uint8Array(12);
  f[0]=0xfe; f[1]=0x00; f[2]=0xff; f[3]=0x01;
  f[4]=(length>>24)&0xff; f[5]=(length>>16)&0xff; f[6]=(length>>8)&0xff; f[7]=length&0xff;
  f[8]=(address>>24)&0xff; f[9]=(address>>16)&0xff; f[10]=(address>>8)&0xff; f[11]=address&0xff;
  return appendCrc(f);
}

function buildDataFrame(seq, payload) {
  const f = new Uint8Array(3 + payload.length);
  f[0] = 0xda; f[1] = seq & 0xff; f[2] = (~seq) & 0xff;
  f.set(payload, 3);
  return appendCrc(f);
}

function buildTailFrame(seq) {
  const f = new Uint8Array(3);
  f[0] = 0xed; f[1] = seq & 0xff; f[2] = (~seq) & 0xff;
  return appendCrc(f);
}

function chunkData(data, size = 1024) {
  const chunks = [];
  for (let i = 0; i < data.length; i += size)
    chunks.push(data.slice(i, Math.min(i + size, data.length)));
  return chunks;
}

// CV6xx boot file parser
const CV6XX_GSL_LOAD_ADDR = 0x04021A00;
// The same bounds as src/defib/protocol/hisilicon_cv6xx.py, which says where
// each comes from; change them together.
const CV6XX_IMAGE_ALIGNMENT = 0x100;
const CV6XX_CODE_ALIGNMENT = 0x200;
const CV6XX_HEADER_FIELDS_SIZE = 40;
const CV6XX_DDR_FIELDS_SIZE = 308;
const CV6XX_MAX_GSL_HEADER_OFFSET = 0x10000;
const CV6XX_MAX_SECTION_GAP = 0x1000;
const CV6XX_MAX_DDR_TABLES = 8;

function cv6xxMagicOffsets(view, magic, start, end) {
  const offsets = [];
  const limit = Math.min(end, view.byteLength) - 4;
  let offset = Math.ceil(start / CV6XX_IMAGE_ALIGNMENT) * CV6XX_IMAGE_ALIGNMENT;
  for (; offset <= limit; offset += CV6XX_IMAGE_ALIGNMENT) {
    if (view.getUint32(offset, true) === magic) offsets.push(offset);
  }
  return offsets;
}

function parseCv6xxCodeImage(view, offset, magic) {
  if (offset + CV6XX_HEADER_FIELDS_SIZE > view.byteLength) return null;
  if (view.getUint32(offset, true) !== magic) return null;

  const version = view.getUint32(offset + 4, true);
  const structureLength = view.getUint32(offset + 8, true);
  const signatureLength = view.getUint32(offset + 12, true);
  const payloadLength = view.getUint32(offset + 36, true);
  if (version === 0 || structureLength < CV6XX_HEADER_FIELDS_SIZE ||
      structureLength % CV6XX_IMAGE_ALIGNMENT !== 0 || signatureLength === 0 ||
      signatureLength > structureLength || payloadLength === 0 ||
      payloadLength % CV6XX_CODE_ALIGNMENT !== 0) return null;

  const imageEnd = offset + structureLength + payloadLength;
  if (imageEnd > view.byteLength) return null;
  return { offset, end: imageEnd };
}

function parseCv6xxDdrParams(data, view, offset) {
  if (offset + CV6XX_DDR_FIELDS_SIZE > view.byteLength) return null;
  if (view.getUint32(offset, true) !== 0x4B87A52D) return null;

  const version = view.getUint32(offset + 4, true);
  const structureLength = view.getUint32(offset + 8, true);
  const signatureLength = view.getUint32(offset + 12, true);
  const paramsAreaOffset = view.getUint32(offset + 32, true);
  const tableSize = view.getUint32(offset + 36, true);
  const tableCount = view.getUint32(offset + 40, true);
  if (version === 0 || structureLength < CV6XX_DDR_FIELDS_SIZE ||
      structureLength % CV6XX_IMAGE_ALIGNMENT !== 0 || signatureLength === 0 ||
      signatureLength > structureLength ||
      paramsAreaOffset % CV6XX_IMAGE_ALIGNMENT !== 0 || tableSize === 0 ||
      tableSize % CV6XX_IMAGE_ALIGNMENT !== 0 || tableCount < 1 ||
      tableCount > CV6XX_MAX_DDR_TABLES) return null;

  const boardMapping = data.slice(offset + 300, offset + 308);
  if (![...boardMapping].some(index => index < tableCount)) return null;
  if ([...boardMapping].some(index => index !== 0xff && index >= tableCount)) return null;

  const tableOffset = offset + structureLength + paramsAreaOffset;
  const tablesEnd = tableOffset + tableSize * tableCount;
  if (tablesEnd > view.byteLength) return null;
  return { offset, structureLength, tableOffset, tablesEnd,
           tableSize, tableCount, boardMapping };
}

function parseCv6xxBoot(data) {
  const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
  const layouts = [];
  const gslScanEnd = Math.min(data.length, CV6XX_MAX_GSL_HEADER_OFFSET + 4);

  for (const gslOffset of cv6xxMagicOffsets(view, 0x4BB4D22D, 0, gslScanEnd)) {
    const gsl = parseCv6xxCodeImage(view, gslOffset, 0x4BB4D22D);
    if (!gsl) continue;

    const paramsScanEnd = Math.min(data.length, gsl.end + CV6XX_MAX_SECTION_GAP + 4);
    for (const paramsOffset of cv6xxMagicOffsets(
      view, 0x4B87A52D, gsl.end, paramsScanEnd,
    )) {
      const params = parseCv6xxDdrParams(data, view, paramsOffset);
      if (!params) continue;
      const uboot = parseCv6xxCodeImage(view, params.tablesEnd, 0x4BF01E2D);
      if (!uboot) continue;
      layouts.push({ gsl, params, uboot });
    }
  }

  if (layouts.length === 0) {
    throw new Error('No structurally valid CV6xx GSL/DDR/U-Boot layout found');
  }
  if (layouts.length > 1) {
    throw new Error('Ambiguous CV6xx boot image: multiple valid GSL layouts found');
  }

  const { gsl, params, uboot } = layouts[0];
  const mapped = params.boardMapping[0];
  const mappedIndex = mapped < params.tableCount ? mapped : 0;
  const ddrPrefixLength = params.tableOffset - gsl.end;
  const ddrTable = new Uint8Array(ddrPrefixLength + params.tableSize);
  ddrTable.set(data.slice(gsl.end, params.tableOffset));
  const selectedTable = params.tableOffset + mappedIndex * params.tableSize;
  ddrTable.set(data.slice(selectedTable, selectedTable + params.tableSize), ddrPrefixLength);

  return {
    gslData: data.slice(0, gsl.end),
    gslSize: gsl.end,
    ddrTable,
    ubootData: data.slice(uboot.offset, uboot.end),
    tableCount: params.tableCount,
    tableSize: params.tableSize,
  };
}

// V500/CV6xx SoC lists
const V500_SOCS = new Set(["gk7205v500","gk7205v510","gk7205v530","xm7205v500","xm7205v510","xm7205v530"]);
const CV6XX_SOCS = new Set(["hi3516cv608","hi3516cv610","hi3516cv613","hi3516dv500","hi3519dv500"]);

// Standard-protocol SoCs whose bootrom needs the frame-blast handshake: an
// active 0xAA+HEAD blast instead of passively waiting for the 0x20 markers,
// followed by a PRESTEP0 block sent ahead of DDRSTEP0.  The CLI drives this
// from HiSiliconStandard._send_frame_for_start(); this build implements
// neither, so standardHandshake()/standardSendFirmware() cannot bring these
// parts up.  Refuse them in the UI rather than fail silently at the wire.
//
// Derived from the chips whose *resolved* profile under
// src/defib/profiles/data carries a PRESTEP0 — resolution matters, since
// e.g. hi3516ev300.json is a one-line alias pointing at hi3516ev200.json.
// profile-parity.test.js recomputes this and fails if it drifts.
const FRAME_BLAST_SOCS = new Set([
  "hi3110ev500", "hi3110ev500-ca", "hi3231v520", "hi3231v530", "hi3251v500",
  "hi3251v510", "hi3516a", "hi3516av200", "hi3516cv300", "hi3516cv500",
  "hi3516ev200", "hi3516ev300", "hi3518ev200", "hi3519", "hi3519v101",
  "hi3520dv400", "hi3521a", "hi3521dv100", "hi3531a", "hi3531dv100",
  "hi3536", "hi3536c", "hi3536dv100", "hi3556av100", "hi3559av100",
  "hi3559av100es", "hi3559v100", "hi3559v200", "hi3712v100", "hi3716dv100",
  "hi3716dv100-ca", "hi3716dv110", "hi3716dv110h", "hi3716mv310", "hi3716mv310-ca",
  "hi3716mv320", "hi3716mv330", "hi3716mv330-ca", "hi3716mv410", "hi3716mv410-ca",
  "hi3716mv410-ca-n", "hi3716mv420-ca-n", "hi3716mv430", "hi3731v100", "hi3731v101",
  "hi3731v201", "hi3731v202", "hi3751v310", "hi3751v320", "hi3751v500-ca",
  "hi3751v510", "hi3751v530", "hi3751v551", "hi3751v553", "hi3751v600",
  "hi3751v600-ca", "hi3751v620", "hi3751v810", "hi3751v811", "hi3796mv200",
  "hi3798cv200", "hi3798mv100", "hi3798mv100-ca", "hi3798mv200", "hi3798mv300",
  "hi3798mv310",
]);

function needsFrameBlast(chip) {
  return FRAME_BLAST_SOCS.has(chip);
}

// ================================================================
// OpenIPC U-Boot asset resolution
//
// GitHub release assets cannot be fetched from a browser: the
// download URL 302s to release-assets.githubusercontent.com, which
// sends no Access-Control-Allow-Origin, so the redirect is blocked
// (issue #113). The bytes therefore have to come through a public
// CORS proxy, which is untrusted — it can return anything.
//
// api.github.com *is* CORS-enabled and publishes a SHA-256 digest
// for every asset, so we take the hash over the trusted channel and
// verify the proxied bytes against it. A proxy that substitutes,
// truncates or rate-limits is caught before anything is flashed.
// ================================================================

const FW_RELEASE_API =
  'https://api.github.com/repos/OpenIPC/firmware/releases/tags/latest';
const FW_DIRECT_BASE =
  'https://github.com/OpenIPC/firmware/releases/download/latest';

// Asset name → chip, e.g. u-boot-gk7205v300-universal.bin → gk7205v300.
// The u-boot-xmedia SoCs, and the gk7205v200 family and hi3516cv300/hi3516ev100
// from OpenIPC/u-boot, publish per flash type instead (-nor.bin, -nand.bin); a
// recovery loads U-Boot into RAM and needs no flash layout, so it takes the
// -nor one, as `defib burn` does without --nand. The -universal images still
// published for them are older builds (2016.11 on Goke, 2010.06 on cv300/ev100)
// that do not scan the flash: once their environment is wiped they fall back to
// the 8 MB slots, and they cannot boot the split NOR layout.
const FW_ASSET_RE = /^u-boot-(.+)-(universal|nor)\.bin$/;
const XMEDIA_SOCS = new Set([
  'hi3516ev200', 'hi3516ev300', 'hi3518ev300', 'hi3516dv200',
  'gk7205v500', 'gk7205v510', 'gk7205v530',
  'gk7202v300', 'gk7205v200', 'gk7205v300', 'gk7605v100',
  'hi3516cv300', 'hi3516ev100',
  // The classic HiSilicon parts, on OpenIPC/u-boot's NOR build since the
  // split NOR layout became their standard (OpenIPC/website#596).
  'hi3516av100', 'hi3516av200', 'hi3516av300',
  'hi3516cv100', 'hi3516cv200', 'hi3516cv500',
  'hi3516dv100', 'hi3516dv300',
  'hi3518cv100', 'hi3518ev100', 'hi3518ev200',
  'hi3519v101',
  // The Hi3520D DVR/NVR die, likewise (its -nor build needs OpenIPC/u-boot#226).
  'hi3520dv200',
]);

/** The published U-Boot a firmware name resolves to. */
function fwAssetName(name) {
  return XMEDIA_SOCS.has(name) ? `u-boot-${name}-nor.bin` : `u-boot-${name}-universal.bin`;
}

// Chip aliases: chips whose U-Boot binary is published under another name.
const CHIP_FW_ALIAS = {
  "hi3518ev201": "hi3518ev200",
  "gk7201v200": "gk7205v200",
  "gk7201v300": "gk7205v200",
  "gk7205v210": "gk7205v200",
};

function fwNameForChip(chip) {
  // Drop any ":variant" suffix — U-Boot binaries are per-chip, not per-board.
  const base = String(chip).split(':', 1)[0];
  return CHIP_FW_ALIAS[base] || base;
}

/**
 * Build chip → {name, url, size, sha256} from a GitHub release API response.
 * Only each chip's own U-Boot asset is considered (fwAssetName). `digest` is present on
 * modern GitHub responses as "sha256:<hex>"; it may be missing on older ones,
 * in which case sha256 is null and the caller falls back to a size check.
 */
function parseReleaseAssets(release) {
  const out = new Map();
  for (const asset of (release && release.assets) || []) {
    const m = FW_ASSET_RE.exec(asset.name || '');
    // Only the asset this chip is meant to load: a stale -universal image of
    // an xmedia SoC must not stand in for its -nor one.
    if (!m || asset.name !== fwAssetName(m[1])) continue;
    out.set(m[1], {
      name: asset.name,
      url: `${FW_DIRECT_BASE}/${asset.name}`,
      size: asset.size,
      sha256: parseDigest(asset.digest),
    });
  }
  return out;
}

/**
 * The SPL length to upload: the mini-boot's code, up to where its compressed
 * U-Boot payload starts. Bytes past that boundary land in SRAM the bootrom
 * uses for its own state, and writing them corrupts it, so a build smaller
 * than the profile's reference SPL must not be padded to it. Same search as
 * HiSiliconStandard._detect_spl_size in defib: an LZMA header (0x5D and a
 * power-of-two dictionary of 64K..16M) or a gzip one (1f 8b 08) from 0x4000,
 * rounded down to 1K, capped at sramLimit when the profile sets one. Without
 * either, the profile's length stands.
 */
function detectSplSize(firmware, profileMax, sramLimit = null) {
  const end = Math.min(firmware.length, 0x10000);
  for (let i = 0x4000; i < end; i++) {
    const b = firmware[i];
    let found = false;
    if (b === 0x5d && i + 4 < firmware.length) {
      const ds = (firmware[i + 1] | (firmware[i + 2] << 8) | (firmware[i + 3] << 16)
        | (firmware[i + 4] << 24)) >>> 0;
      found = ds >= 0x10000 && ds <= 0x1000000 && (ds & (ds - 1)) === 0;
    } else if (b === 0x1f && firmware[i + 1] === 0x8b && firmware[i + 2] === 0x08) {
      found = true;
    }
    if (found) {
      const at = i & ~0x3ff;
      return sramLimit !== null && at > sramLimit ? sramLimit : at;
    }
  }
  return profileMax;
}

// The SRAM window behind the SPL load address, where the CLI profile sets one
// (SRAMLIMIT in src/defib/profiles/data; the inline PROFILES carry none). A
// detected payload boundary past it is capped, as defib does: the -nor builds
// of hi3516cv200 and hi3518ev200 put theirs at 0x4C00 against a 0x3B00
// window. profile-parity.test.js keeps this in step with the CLI.
const SPL_SRAM_LIMIT = {
  hi3516cv200: 0x3B00,
  hi3516dv100: 0x3B00,
  hi3518ev200: 0x3B00,
  hi3518ev201: 0x3B00,
  hi3520dv200: 0x3B00,
};

/**
 * How much of a U-Boot image the Web UI sends as SPL: the payload boundary of
 * a -nor build (detectSplSize), capped at the chip's SRAM window, and the
 * profile's length for every other image.
 */
function splUploadSize(firmware, chip, profileMax) {
  if (!XMEDIA_SOCS.has(fwNameForChip(chip))) return profileMax;
  const base = String(chip).split(':', 1)[0];
  const limit = SPL_SRAM_LIMIT[base] ?? SPL_SRAM_LIMIT[fwNameForChip(chip)] ?? null;
  return detectSplSize(firmware, profileMax, limit);
}

/** "sha256:abc..." → "abc..." (lowercase hex), else null. */
function parseDigest(digest) {
  const m = /^sha256:([0-9a-f]{64})$/i.exec(String(digest || ''));
  return m ? m[1].toLowerCase() : null;
}

// OpenIPC's own Cloudflare Worker (github.com/OpenIPC/cors-proxy), shared with
// rnd-player. It fetches upstream without Origin/Referer, so GitHub's asset
// host serves it as a plain server-to-server request, and it follows the 302
// to release-assets.githubusercontent.com transparently.
//
// Two layers gate it: the request Origin must be in the worker's allowlist
// (https://openipc.github.io already is — rnd-player shares the origin), and
// non-localhost origins must present an HMAC-SHA256 signature. Localhost is
// exempt, so local development needs no key.
const PROXY_WINDOW_SECONDS = 300;

/** Signed message for the worker: `floor(t/300):url`, matching auth.ts. */
function proxySignatureMessage(targetUrl, tSeconds) {
  return `${Math.floor(tSeconds / PROXY_WINDOW_SECONDS)}:${targetUrl}`;
}

/**
 * HMAC-SHA256 as hex. The worker signs with the raw bytes of the key *string*
 * (TextEncoder over the hex characters), not the decoded hex — mirror that
 * exactly or every signature is rejected.
 */
async function hmacSha256Hex(secret, message) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    'raw', enc.encode(secret), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign'],
  );
  const sig = await crypto.subtle.sign('HMAC', key, enc.encode(message));
  return bytesToHex(new Uint8Array(sig));
}

/** Build the worker URL; omit t/sig to send unsigned (localhost only). */
function buildOpenIpcProxyUrl(base, targetUrl, tSeconds, signature) {
  const params = [`url=${encodeURIComponent(targetUrl)}`];
  if (tSeconds != null && signature) params.push(`t=${tSeconds}`, `sig=${signature}`);
  return `${String(base).replace(/\/+$/, '')}/proxy?${params.join('&')}`;
}

/**
 * Public CORS proxies, tried in order. Every one of these is an unaffiliated
 * third party, which is only acceptable because the SHA-256 check makes them
 * untrusted transport rather than a trusted source.
 *
 * Measured 2026-07-28 against u-boot-gk7205v300-universal.bin (250 KB):
 *   corsproxy.io      403 "This domain has been blocked and can't be proxied"
 *   api.allorigins.win 500/522 on binaries this size
 *   api.codetabs.com  522, api.cors.lol 429 (rate limited)
 *   proxy.corsfix.com / test.cors.workers.dev  403 (need registered origin)
 *   cors.eu.org       200, correct digest, ACAO * — the only one that worked
 */
const FW_PROXIES = [
  { name: 'cors.eu.org', build: (url) => `https://cors.eu.org/${url}` },
  {
    name: 'allorigins',
    build: (url) => `https://api.allorigins.win/raw?url=${encodeURIComponent(url)}`,
  },
  {
    name: 'codetabs',
    build: (url) => `https://api.codetabs.com/v1/proxy?quest=${encodeURIComponent(url)}`,
  },
];

/**
 * Ordered download attempts for an asset URL. Direct comes first so the tool
 * stops depending on proxies the moment GitHub restores CORS (and so it works
 * unchanged for anyone running behind their own proxy or extension). The
 * OpenIPC worker is the intended workhorse; the public proxies remain only as
 * a last resort, since they rate-limit aggressively.
 */
function fwSourceUrls(url, openIpcProxyUrl) {
  return [
    { name: 'github.com (direct)', url },
    ...(openIpcProxyUrl ? [{ name: 'OpenIPC cors-proxy', url: openIpcProxyUrl }] : []),
    ...FW_PROXIES.map((p) => ({ name: p.name, url: p.build(url) })),
  ];
}

/** Uint8Array → lowercase hex string. */
function bytesToHex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

/**
 * Check downloaded bytes against release metadata.
 * Returns {ok: true} or {ok: false, reason: string}.
 * `actualSha` is null when SubtleCrypto is unavailable (insecure context).
 */
function verifyFirmwareBytes(bytes, meta, actualSha) {
  if (!bytes || bytes.length === 0) return { ok: false, reason: 'empty response' };
  if (meta && meta.size && bytes.length !== meta.size) {
    return { ok: false, reason: `size ${bytes.length} != expected ${meta.size}` };
  }
  // An HTML error page or JSON rate-limit body that happens to match on size
  // still cannot match the digest; this catches the no-digest case.
  if (bytes[0] === 0x3c) return { ok: false, reason: 'response looks like HTML, not a binary' };
  if (meta && meta.sha256 && actualSha && actualSha !== meta.sha256) {
    return { ok: false, reason: `SHA-256 ${actualSha.slice(0, 16)}… != expected ${meta.sha256.slice(0, 16)}…` };
  }
  return { ok: true };
}

// ================================================================
// Bootrom replies to a HEAD/DATA/TAIL frame
//
// The bootrom answers a frame with one byte: 0xAA (ACK) or 0x55 (NAK,
// frame CRC failed). 0x55 is also the "U" of "U-Boot", so a camera whose
// bootrom handed over to the bootloader on the flash can look exactly like
// one NAKing every frame if only the first reply byte is read. Classify the
// whole reply window instead, as HiSiliconStandard._send_frame_with_retry()
// does on the CLI side.
// ================================================================

const FRAME_ACK = 0xaa;
const FRAME_NAK = 0x55;

/** Name of a standard bootrom frame, from its type byte. */
function frameKind(frame) {
  switch (frame[0]) {
    case 0xfe: return 'HEAD';
    case 0xda: return 'DATA';
    case 0xed: return 'TAIL';
    default: return 'frame';
  }
}

/**
 * Classify the bytes that came back after sending one frame:
 *   'ack'    — an ACK arrived (stray bytes before it are tolerated)
 *   'silent' — nothing at all
 *   'text'   — console text (letters and digits), not a bootrom reply
 *   'nak'    — the bootrom NAKed the frame: NAK bytes and nothing else but
 *              its own 0x20 markers and NULs
 *   'noise'  — anything else, including a 0x55 mixed with other bytes
 * Text wins over NAK so that "U-Boot ..." is never reported as a NAK.
 */
function classifyFrameReply(bytes) {
  const reply = Array.from(bytes);
  if (reply.length === 0) return 'silent';
  if (reply.includes(FRAME_ACK)) return 'ack';
  const alnum = reply.filter((b) =>
    (b >= 0x30 && b <= 0x39) || (b >= 0x41 && b <= 0x5a) || (b >= 0x61 && b <= 0x7a)).length;
  if (alnum >= 3) return 'text';
  const rest = reply.filter((b) => b !== 0x20 && b !== 0x00);
  if (rest.length && rest.every((b) => b === FRAME_NAK)) return 'nak';
  return 'noise';
}

// Console text says something is printing instead of the bootrom answering;
// it does not say what. The log line quotes the text.
const FRAME_TEXT_HINT =
  'The camera printed console text instead of acknowledging the frame (the log ' +
  'quotes it). Power-cycle the camera and retry recovery.';

/**
 * What a NAK means for this frame. The bootrom NAKs a frame whose CRC does
 * not match: its bytes were damaged between the adapter's TX and the
 * camera's RX. A HEAD frame carries a length, an address and a CRC and no
 * firmware data, so a different image cannot fix a NAKed header — the old
 * "check the image variant" wording sent the owner in #190 off asking for a
 * board-specific DDR config.
 */
function nakHint(frame) {
  const wiring = 'Check the adapter TX → camera RX wire, a shared GND, ' +
    'and that the adapter runs at 3.3 V.';
  if (frameKind(frame) === 'HEAD') {
    return 'The bootrom rejected a transfer header (NAK). A header carries no firmware ' +
      `data, so a different image will not help. ${wiring}`;
  }
  return `The bootrom rejected a frame (NAK): it arrived corrupted. ${wiring}`;
}

// ================================================================
// Bootrom marker detection (standard handshake)
//
// After power-on the bootrom sends a stream of 0x20 markers and nothing else.
// A console prints spaces too -- the stock Linux banner on a Hi3518EV300 has
// runs of twelve (#190) -- so a run only counts when no text (printable
// characters, CR, LF) has arrived since the line was last quiet for quietMs,
// or when it reaches longRun: the bootrom keeps streaming markers until it is
// answered, and bytes that arrive queued can hide the quiet gap before them
// but not their length. Mirrors HiSiliconStandard.handshake() on the CLI side.
// ================================================================

function createMarkerDetector({ count = 5, quietMs = 100, longRun = 32 } = {}) {
  let run = 0;
  let consoleRun = 0;
  let consoleText = false;
  let lastRx = null;
  return {
    /** Feed one received byte; true once a bootrom marker run is complete. */
    feed(byte, nowMs) {
      if (lastRx === null || nowMs - lastRx >= quietMs) consoleText = false;
      lastRx = nowMs;
      if (byte === 0x00) return false;
      if (byte === 0x20) {
        if (consoleText) return ++consoleRun >= longRun;
        run++;
        return run >= count;
      }
      run = 0;
      consoleRun = 0;
      if ((byte >= 0x21 && byte <= 0x7e) || byte === 0x0d || byte === 0x0a) consoleText = true;
      return false;
    },
    /** True while the last text has not been followed by a quiet line. */
    get inConsoleText() { return consoleText; },
  };
}

// Export for Node.js (no-op in browser)
if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    CRC_TABLE, calcCrc, appendCrc, appendCrcLE, verifyCrc,
    buildHeadFrame, buildDataFrame, buildTailFrame, chunkData,
    parseCv6xxBoot, CV6XX_GSL_LOAD_ADDR, V500_SOCS, CV6XX_SOCS,
    FRAME_BLAST_SOCS, needsFrameBlast,
    FW_RELEASE_API, FW_DIRECT_BASE, FW_ASSET_RE, FW_PROXIES,
    CHIP_FW_ALIAS, fwNameForChip, parseReleaseAssets, parseDigest,
    XMEDIA_SOCS, fwAssetName, detectSplSize, SPL_SRAM_LIMIT, splUploadSize,
    fwSourceUrls, bytesToHex, verifyFirmwareBytes,
    PROXY_WINDOW_SECONDS, proxySignatureMessage, hmacSha256Hex,
    buildOpenIpcProxyUrl,
    FRAME_ACK, FRAME_NAK, frameKind, classifyFrameReply, FRAME_TEXT_HINT, nakHint,
    createMarkerDetector,
  };
}
