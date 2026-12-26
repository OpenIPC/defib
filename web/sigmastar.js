/**
 * SigmaStar flash access over the console pins, with a CH347T through WebUSB.
 *
 * The browser's version of src/defib/sigmastar/: the same slaves, the same
 * order of writes. The console pads are I2C slaves too (camera TX = SDA, RX =
 * SCL): 0x49 is a bridge to the SPI flash, 0x59 reaches the SoC's registers.
 *
 * Everything here takes a USBDevice, so the tests run it in Node on a fake one.
 */
const SigmaStar = (() => {
  const SOCS = new Set(['ssc333', 'ssc335', 'ssc337']);
  const USB_FILTERS = [{ vendorId: 0x1a86, productId: 0x55db }];

  const INTERFACE = 2;
  const ENDPOINT = 6;
  // Data bytes in one I2C transaction, the address not counted.
  const MAX_TRANSFER = 60;
  // Long on purpose: another device resetting on the same hub stalls transfers
  // for seconds, and an unplugged programmer fails at once anyway.
  const TIMEOUT_MS = 15000;
  // Reads kept waiting on the endpoint, so that a reply never waits for one.
  const READS_POSTED = 8;
  const SPEED_400K = 2;

  const FLASH_SLAVE = 0x49;
  const REGISTER_SLAVE = 0x59;
  // Nobody lives here. A camera without power holds SDA low, which reads as an
  // ACK from every address.
  const UNUSED_ADDRESS = 0x20;
  const SPI_WRITE = 0x10, SPI_READ = 0x11, SPI_END = 0x12, FLASH_EXIT = 0x24;
  const REGISTER_SETUP = [0x81, 0x83, 0x84, 0x53, 0x7f, 0x35, 0x71];
  const REGISTER_LEAVE = [0x34, 0x45];
  const CONSOLE_RX_ENABLE = [0x0e, 0x13]; // 0x1F001C24 bits 15:8
  const CONSOLE_RX_BIT = 0x08;
  const RESET = [0x0e, 0x5c]; // 0x1F001CB8
  const RESET_KEY = 0x79;

  const BLOCK = 0x10000;
  const PAGE = 0x100;
  const READ_SIZE = 0x2000;
  const MAX_FLASH_SIZE = 0x1000000;
  const BOOT_SIZE = 0x40000;
  const FIRMWARE_AT = 0x50000;
  const BUSY = 0x01, WRITE_ENABLED = 0x02;
  // BP0..BP3. Bit 6 is left alone: on Macronix it is quad enable.
  const PROTECTED = 0x3c;

  const ATTACH_PROBES = 25;
  const PARK_ATTEMPTS = 3;

  const NOT_FOUND = 'The camera does not answer on its console pins. Check, in this order: ' +
    'the camera has power; TX and RX (swap them: camera TX is SDA, camera RX is SCL); ' +
    'GND is connected; no UART adapter is still on the same pins.';
  const SDA_LOW = 'Every I2C address answers, so something holds SDA low: the camera has ' +
    'no power, or its TX is not the wire on SDA.';

  /** The programmer, the bridge or the flash behind it failed. */
  class SigmaStarError extends Error {}
  /** USB-level failure: the programmer is no longer usable. */
  class UsbError extends SigmaStarError {}
  /** The slave did not acknowledge. */
  class Nack extends SigmaStarError {}

  const sleep = ms => new Promise(done => setTimeout(done, ms));
  const hex = n => '0x' + n.toString(16);
  const ascii = text => Array.from(text, c => c.charCodeAt(0));
  const latin1 = bytes => new TextDecoder('latin1').decode(bytes);

  // -- CH347T ---------------------------------------------------------------

  /** START, address, data, STOP. Every byte sent is answered by its ACK. */
  function writePacket(address, data) {
    if (data.length > MAX_TRANSFER) throw new RangeError(`I2C write of ${data.length} bytes`);
    return Uint8Array.of(0xaa, 0x74, 0x80 | (data.length + 1), address << 1, ...data, 0x75, 0);
  }

  /** START, address, `length` bytes (the last one NACKed), STOP. */
  function readPacket(address, length) {
    if (!(length >= 1 && length <= MAX_TRANSFER)) throw new RangeError(`I2C read of ${length} bytes`);
    const more = length > 1 ? [0xc0 | (length - 1)] : [];
    return Uint8Array.of(0xaa, 0x74, 0x81, address << 1 | 1, ...more, 0xc0, 0x75, 0);
  }

  class Ch347 {
    constructor(device, { timeoutMs = TIMEOUT_MS, drainMs = 50 } = {}) {
      this.device = device;
      this.timeoutMs = timeoutMs;
      this.drainMs = drainMs;
      this.posted = [];
      this.lost = false;
    }

    async open() {
      try {
        await this.device.open();
        if (!this.device.configuration) await this.device.selectConfiguration(1);
        await this.device.claimInterface(INTERFACE);
        // Drop replies a closed tab left behind. A WebUSB read cannot be
        // cancelled: the one that finds nothing stays posted for later.
        while (await this._read(this.drainMs)) { /* stale */ }
        await this.device.transferOut(ENDPOINT, Uint8Array.of(0xaa, 0x60 | SPEED_400K, 0));
      } catch (e) {
        await this.close();
        throw new UsbError(`Cannot open the CH347T: ${e.message} Close other programs and tabs ` +
          'that use it. Linux needs a udev rule for 1a86:55db; Windows needs the WinUSB ' +
          'driver on interface 2.');
      }
    }

    async close() {
      this.lost = true;
      try { await this.device.close(); } catch { /* unplugged */ }
    }

    /** One reply packet, or null after `ms`. */
    async _read(ms) {
      while (this.posted.length < READS_POSTED) {
        const read = this.device.transferIn(ENDPOINT, 512);
        read.catch(() => {}); // closing rejects those still posted
        this.posted.push(read);
      }
      let timer;
      const late = new Promise(done => { timer = setTimeout(done, ms, null); });
      try {
        const got = await Promise.race([this.posted[0], late]);
        if (!got) return null;
        this.posted.shift();
        if (got.status !== 'ok') throw new Error(`USB read: ${got.status}.`);
        return new Uint8Array(got.data.buffer, got.data.byteOffset, got.data.byteLength);
      } finally {
        clearTimeout(timer);
      }
    }

    /**
     * Run I2C transactions, `[address, bytes to write | count to read]`, and
     * return the bytes read. They are queued together, so the ones after a
     * refused one still run; the result is thrown away as a whole.
     */
    async run(transactions) {
      if (this.lost) throw new UsbError('The connection to the CH347T was lost. Connect it again.');
      const sizes = transactions.map(([, what]) => 1 + (what.length ?? what));
      const reply = new Uint8Array(sizes.reduce((a, b) => a + b, 0));
      // A late reply would be taken for the next one's: stay unusable until
      // this one is complete.
      this.lost = true;
      try {
        const sent = transactions.map(([address, what]) => this.device.transferOut(ENDPOINT,
          typeof what === 'number' ? readPacket(address, what) : writePacket(address, what)));
        const allSent = Promise.all(sent);
        allSent.catch(() => {}); // awaited below, after the replies
        for (let at = 0; at < reply.length;) {
          const part = await this._read(this.timeoutMs);
          if (!part) throw new Error('No answer from the CH347T.');
          if (!part.length || at + part.length > reply.length) throw new Error('Unexpected USB reply.');
          reply.set(part, at);
          at += part.length;
        }
        await allSent;
      } catch (e) {
        throw new UsbError(`USB transfer failed: ${e.message}`);
      }
      this.lost = false;

      const out = [];
      let at = 0;
      transactions.forEach(([address, what], i) => {
        const part = reply.subarray(at, at += sizes[i]);
        // After a refused address the CH347T stops clocking and fills the rest
        // with FF, which looks like erased flash: only the ACK tells.
        const acks = typeof what === 'number' ? part.subarray(0, 1) : part;
        if (acks.some(ack => ack !== 1)) throw new Nack(`I2C slave ${hex(address)} refused a transfer.`);
        if (typeof what === 'number') out.push(part.subarray(1));
      });
      return out.length === 1 ? out[0] : concat(out);
    }
  }

  function concat(parts) {
    const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
    let at = 0;
    for (const part of parts) { out.set(part, at); at += part.length; }
    return out;
  }

  // -- The two slaves -------------------------------------------------------

  class Bridge {
    constructor(bus) { this.bus = bus; }

    async answers(address) {
      try { await this.bus.run([[address, []]]); } catch (e) {
        if (e instanceof Nack) return false;
        throw e;
      }
      return true;
    }

    /** The flash slave answers, and the bus is not just held low. */
    async present() {
      return await this.answers(FLASH_SLAVE) && !await this.answers(UNUSED_ADDRESS);
    }

    async _registers(action) {
      const send = bytes => this.bus.run([[REGISTER_SLAVE, bytes]]);
      const quietly = async bytes => {
        try { await send(bytes); } catch (e) { if (!(e instanceof SigmaStarError)) throw e; }
      };
      await quietly(ascii('SERDB')); // refused when a cut run left it open
      try {
        for (const value of REGISTER_SETUP) await send([value]);
        return await action(send);
      } finally {
        // The last one is always refused: the slave has gone.
        for (const value of REGISTER_LEAVE) await quietly([value]);
      }
    }

    readRegister(where) {
      return this._registers(async send => {
        await send([0x10, 0, 0, ...where]);
        return (await this.bus.run([[REGISTER_SLAVE, 1]]))[0];
      });
    }

    writeRegister(where, value) {
      return this._registers(send => send([0x10, 0, 0, ...where, value]));
    }

    async consoleRx() {
      return Boolean(await this.readRegister(CONSOLE_RX_ENABLE) & CONSOLE_RX_BIT);
    }

    /** Stop the console from taking I2C traffic for keypresses. Until reset. */
    async disableConsoleRx() {
      const value = await this.readRegister(CONSOLE_RX_ENABLE);
      await this.writeRegister(CONSOLE_RX_ENABLE, value & ~CONSOLE_RX_BIT);
      if (await this.consoleRx()) {
        throw new SigmaStarError('The console receiver stays on: register writes do not work.');
      }
    }

    /** Reset the SoC. It is gone before it can acknowledge the last byte. */
    async reset() {
      try { await this.writeRegister(RESET, RESET_KEY); } catch (e) {
        if (!(e instanceof Nack)) throw e;
      }
    }

    /** Turn the flash bridge on. False when it was on already. */
    async start() {
      let fresh = true;
      try { await this.bus.run([[FLASH_SLAVE, ascii('MSTAR')]]); } catch (e) {
        if (!(e instanceof Nack)) throw e;
        fresh = false;
      }
      await this.bus.run([[FLASH_SLAVE, [SPI_END]]]);
      return fresh;
    }

    /** Give the flash back to the SoC. */
    async stop() {
      await this.bus.run([[FLASH_SLAVE, [SPI_END]]]);
      await this.bus.run([[FLASH_SLAVE, [FLASH_EXIT]]]);
    }

    /** One SPI command: chip select stays low from the first byte to the last. */
    async spi(out, readLength = 0) {
      const steps = [];
      for (let at = 0; at < out.length; at += MAX_TRANSFER - 1) {
        steps.push([FLASH_SLAVE, [SPI_WRITE, ...out.slice(at, at + MAX_TRANSFER - 1)]]);
      }
      // Once per command: a second one swallows a byte of data.
      if (readLength) steps.push([FLASH_SLAVE, [SPI_READ]]);
      for (let left = readLength; left > 0; left -= MAX_TRANSFER) {
        steps.push([FLASH_SLAVE, Math.min(MAX_TRANSFER, left)]);
      }
      steps.push([FLASH_SLAVE, [SPI_END]]);
      try {
        return await this.bus.run(steps);
      } catch (e) {
        // The first error is the one to report.
        try { await this.bus.run([[FLASH_SLAVE, [SPI_END]]]); } catch { /* reported */ }
        throw e;
      }
    }
  }

  // -- SPI NOR --------------------------------------------------------------

  /** Chip size from the first 256 bytes of SFDP, or null without a table. */
  function sfdpSize(read) {
    if (latin1(read.subarray(0, 4)) !== 'SFDP' || read[8] !== 0) return null;
    const table = read[12] | read[13] << 8 | read[14] << 16;
    if (table + 8 > read.length) return null;
    const density = new DataView(read.buffer, read.byteOffset).getUint32(table + 4, true);
    return density & 0x80000000 ? null : (density + 1) / 8;
  }

  const addressed = (op, at) => [op, at >> 16 & 0xff, at >> 8 & 0xff, at & 0xff];

  class Nor {
    constructor(bridge) { this.spi = bridge.spi.bind(bridge); }

    /** The JEDEC id, when it is the same every time. */
    async readId() {
      await this.spi([0x9f], 3); // the first after the bridge starts was wrong once
      const ids = new Set();
      let id;
      for (let i = 0; i < 5; i++) {
        id = await this.spi([0x9f], 3);
        ids.add(Array.from(id, b => b.toString(16).padStart(2, '0')).join(''));
      }
      const seen = [...ids].join(', ');
      if (ids.size > 1) {
        throw new SigmaStarError(`The flash id changes between reads (${seen}): shorten the wires.`);
      }
      if (new Set(id).size === 1) {
        throw new SigmaStarError(`The bridge answers but no SPI NOR does (id ${seen}). ` +
          'SPI NAND is not supported.');
      }
      return { id, name: seen };
    }

    /** From SFDP and the id's capacity byte, which must agree. */
    async size({ id, name }) {
      const table = sfdpSize(await this.spi([0x5a, 0, 0, 0, 0], 256));
      const coded = id[2] >= 0x10 && id[2] <= 0x1f ? 2 ** id[2] : null;
      if (table && coded && table !== coded) {
        throw new SigmaStarError(`Flash ${name}: its id says ${coded} bytes and its SFDP table ${table}.`);
      }
      const size = table || coded;
      if (!size) throw new SigmaStarError(`Flash ${name} does not tell its size.`);
      if (size > MAX_FLASH_SIZE) throw new SigmaStarError(`Flash ${name} is over 16 MB: not supported.`);
      return size;
    }

    async status() { return (await this.spi([0x05], 1))[0]; }

    async _wait(ms, what) {
      const deadline = Date.now() + ms;
      while (await this.status() & BUSY) {
        if (Date.now() > deadline) throw new SigmaStarError(`${what} did not finish.`);
      }
    }

    async _writeEnable() {
      await this.spi([0x06]);
      if (!(await this.status() & WRITE_ENABLED)) {
        throw new SigmaStarError('The flash does not accept write enable.');
      }
    }

    /** Clear block protection. */
    async unprotect() {
      const status = await this.status();
      if (!(status & PROTECTED)) return;
      await this._writeEnable();
      await this.spi([0x01, status & ~(PROTECTED | BUSY | WRITE_ENABLED)]);
      await this._wait(2000, 'Clearing the write protection');
      if (await this.status() & PROTECTED) {
        throw new SigmaStarError('The flash stays write-protected: its WP# pin may be held low.');
      }
    }

    read(at, length) { return this.spi(addressed(0x03, at), length); }

    async erase(at) {
      await this._writeEnable();
      await this.spi(addressed(0xd8, at));
      await this._wait(5000, `Erasing ${hex(at)}`);
    }

    /** Program whole pages; blank ones are skipped. */
    async program(at, data) {
      for (let offset = 0; offset < data.length; offset += PAGE) {
        const page = data.subarray(offset, offset + PAGE);
        if (page.every(b => b === 0xff)) continue;
        await this._writeEnable();
        await this.spi([...addressed(0x02, at + offset), ...page]);
        await this._wait(1000, `Programming ${hex(at + offset)}`);
      }
    }
  }

  // -- Images ---------------------------------------------------------------

  const hasIpl = image => latin1(image.subarray(4, 8)) === 'IPL_';

  function isUimage(image, at) {
    return image[at] === 0x27 && image[at + 1] === 0x05 && image[at + 2] === 0x19 && image[at + 3] === 0x56;
  }

  /** The die the U-Boot in a boot area is built for, e.g. `I6B0`, or null. */
  function dieTag(image) {
    for (let at = image.indexOf(0x27); at >= 0; at = image.indexOf(0x27, at + 1)) {
      if (!isUimage(image, at)) continue;
      const match = /^MVX\d##([A-Z0-9#]{4})/.exec(latin1(image.subarray(at + 32, at + 64)));
      if (match) return match[1].replace(/#+$/, '');
    }
    return null;
  }

  function stockEthaddr(flash) {
    const match = /\0ethaddr=((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})\0/.exec(
      latin1(flash.subarray(0, FIRMWARE_AT)));
    return match ? match[1] : null;
  }

  /**
   * Check an image against `flash`, the backup of the chip it is going to.
   * A file of the chip's size is a whole-chip dump, a small one is a U-Boot.
   * Returns {kind, data, notes}; `data` is written from offset 0.
   */
  function planWrite(image, flash) {
    const whole = image.length === flash.length;
    if (!whole && image.length > BOOT_SIZE) {
      throw new SigmaStarError(`The image is ${image.length} bytes. It must be a U-Boot of up to ` +
        `${BOOT_SIZE} bytes, or a whole-chip dump of exactly ${flash.length}.`);
    }
    if (!hasIpl(image)) {
      throw new SigmaStarError('The image has no SigmaStar IPL at its start: it cannot boot this camera.');
    }
    const built = dieTag(image);
    if (!built && !whole) throw new SigmaStarError('The U-Boot image does not name its die.');
    const present = dieTag(flash.subarray(0, FIRMWARE_AT));
    if (built && present && built !== present) {
      throw new SigmaStarError(`The image is built for ${built} and this camera is ${present}.`);
    }
    const notes = [];
    if (!built || !present) notes.push('Could not check that the image fits this die: check the chip model yourself.');
    if (whole) return { kind: 'dump', data: image, notes };

    if (!isUimage(flash, FIRMWARE_AT)) {
      notes.push('This flash does not hold OpenIPC: the camera will start U-Boot, but not its ' +
        'present firmware. Install OpenIPC from U-Boot afterwards, or with "defib install".');
      const ethaddr = stockEthaddr(flash);
      if (ethaddr) notes.push(`The vendor's U-Boot had ethaddr ${ethaddr}, which is overwritten. ` +
        'The camera may use another MAC address: check its label or your router.');
    }
    const data = new Uint8Array(BOOT_SIZE).fill(0xff);
    data.set(image);
    return { kind: 'uboot', data, notes };
  }

  // -- The camera -----------------------------------------------------------

  class Camera {
    constructor(device, { probeMs = 20, resetMs = 500, ...usb } = {}) {
      this.bus = new Ch347(device, usb);
      this.bridge = new Bridge(this.bus);
      this.nor = new Nor(this.bridge);
      this.probeMs = probeMs;
      this.resetMs = resetMs;
      this.parked = false;
      // Set before park() first takes the flash: from then on, also when it
      // fails, the camera may need startCamera() or a power cut to run.
      this.held = false;
      // Set before the first erase: the flash may no longer be bootable.
      this.touched = false;
      this.flashSize = 0;
    }

    close() { return this.bus.close(); }

    /**
     * Open the programmer and wait until the camera answers most probes of a
     * short window. Not all: Linux prints on the same wire, and each line it
     * prints spoils a probe or two.
     */
    async connect(timeoutMs = 10000) {
      await this.bus.open();
      const deadline = Date.now() + timeoutMs;
      while (true) {
        let hits = 0;
        for (let i = 0; i < ATTACH_PROBES; i++) {
          await sleep(this.probeMs);
          if (await this.bridge.present()) hits++;
        }
        if (hits >= ATTACH_PROBES * 0.8) return;
        if (Date.now() >= deadline) {
          throw new SigmaStarError(await this.bridge.answers(UNUSED_ADDRESS) ? SDA_LOW : NOT_FOUND);
        }
      }
    }

    async _park() {
      const { bridge } = this;
      if (!await bridge.answers(REGISTER_SLAVE)) throw new SigmaStarError('The register slave does not answer.');
      // The receiver doubles as the reset's witness: a reset turns it on.
      await bridge.disableConsoleRx();
      this.held = true;
      await bridge.start();
      await bridge.reset();
      await sleep(this.resetMs);
      if (!await bridge.consoleRx()) throw new SigmaStarError('The SoC did not reset.');
      if (await bridge.start()) throw new SigmaStarError('The flash bridge did not stay on across the reset.');
      await bridge.disableConsoleRx();
    }

    /**
     * Reset the SoC with the bridge on: the boot ROM cannot reach the flash,
     * so nothing runs. Its first messages still share the wire with the
     * console, hence the attempts.
     */
    async park() {
      for (let attempt = 1; ; attempt++) {
        try { await this._park(); break; } catch (e) {
          if (e instanceof UsbError || attempt === PARK_ATTEMPTS) throw e;
        }
      }
      this.parked = true;
    }

    async identify() {
      await this.bridge.start();
      const chip = await this.nor.readId();
      this.flashSize = await this.nor.size(chip);
      return chip.name;
    }

    /** Turn the bridge off and reset: the camera boots from its flash. */
    async startCamera() {
      await this.bridge.stop();
      await this.bridge.reset();
      this.parked = this.held = false;
    }

    async read(at, length, onProgress = () => {}) {
      const out = new Uint8Array(length);
      for (let done = 0; done < length;) {
        const size = Math.min(READ_SIZE, length - done);
        out.set(await this.nor.read(at + done, size), done);
        done += size;
        onProgress(done, length);
      }
      return out;
    }

    /** The whole chip, once two reads of block 0 agree. */
    async backup(onProgress) {
      const first = await this.read(0, BLOCK);
      const flash = await this.read(0, this.flashSize, onProgress);
      if (first.some((b, i) => b !== flash[i])) {
        throw new SigmaStarError('Two reads of block 0 differ: not a link to write flash over. Shorten the wires.');
      }
      return flash;
    }

    async _writeBlock(at, data) {
      await this.nor.erase(at);
      await this.nor.program(at, data);
      const got = await this.read(at, data.length);
      const bad = data.findIndex((b, i) => got[i] !== b);
      if (bad >= 0) throw new SigmaStarError(`The flash differs at ${hex(at + bad)} after writing.`);
    }

    /**
     * Erase, program and read back every block of `data`, from offset 0. Block
     * 0 is erased first and written last: a run cut short leaves a camera that
     * starts nothing, and the bridge answers on it as before.
     */
    async write(data, onProgress = () => {}) {
      if (!this.parked) throw new SigmaStarError("The camera's CPU is not parked: it could write the flash too.");
      if (!data.length || data.length % BLOCK || data.length > this.flashSize) {
        throw new RangeError(`write of ${data.length} bytes`);
      }
      this.touched = true;
      await this.nor.unprotect();
      await this.nor.erase(0);
      const blocks = data.length / BLOCK;
      for (let n = 1; n <= blocks; n++) {
        const at = n % blocks * BLOCK;
        await this._writeBlock(at, data.subarray(at, at + BLOCK));
        onProgress(n * BLOCK, data.length);
      }
    }
  }

  return {
    SOCS, USB_FILTERS, BLOCK, BOOT_SIZE, FIRMWARE_AT, SigmaStarError, UsbError, Nack,
    writePacket, readPacket, Ch347, Bridge, Nor, Camera,
    sfdpSize, hasIpl, dieTag, stockEthaddr, planWrite,
  };
})();

// Export for Node.js (no-op in browser)
if (typeof module !== 'undefined' && module.exports) module.exports = SigmaStar;
