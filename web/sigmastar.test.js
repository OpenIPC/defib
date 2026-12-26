/**
 * SigmaStar in the browser: USB queueing, the bridge, write order, image checks.
 *
 * FakeCamera is a USBDevice. Behind it sit the two I2C slaves, the reset and a
 * NOR chip, with the quirks measured on an Anjoy MC-J10 (SSC335): the same fake
 * as in tests/test_sigmastar.py.
 *
 * Run: node --test web/sigmastar.test.js
 */

const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const S = require('./sigmastar.js');

const MIB = 0x100000;
const { BLOCK } = S;
const FAST = { probeMs: 0, resetMs: 0, drainMs: 1, timeoutMs: 100 };

const bytes = (...parts) => Uint8Array.from(Buffer.concat(parts.map(p =>
  typeof p === 'string' ? Buffer.from(p, 'latin1') : Buffer.from(p))));
const filled = (n, value) => new Uint8Array(n).fill(value);
const padded = (data, n, value) => { const out = filled(n, value); out.set(data); return out; };
const u32 = (n, big) => { const b = Buffer.alloc(4); big ? b.writeUInt32BE(n) : b.writeUInt32LE(n); return b; };
// Not deepEqual: on a mismatch it would print whole flash images.
const same = (a, b, what = 'bytes differ') => assert.ok(Buffer.compare(Buffer.from(a), Buffer.from(b)) === 0, what);

function sfdp(size) {
  return padded(bytes(padded(bytes('SFDP', [0, 1, 0, 0xff, 0, 0, 1, 9, 0x30, 0, 0, 0xff]), 0x30, 0xff),
    [0xe5, 0x20, 0xf1, 0xff], u32(size * 8 - 1)), 256, 0xff);
}

class FakeCamera {
  constructor(flash = new Uint8Array(0), size = MIB) {
    Object.assign(this, {
      flash: padded(flash, size, 0xff),
      jedec: [0x20, 0x70, Math.log2(size)], ids: [[0x20, 0x76, 0xfe]], sfdp: sfdp(size),
      sr: 0x80, stickyProtection: false,
      wired: true, powered: true, registerSlave: true, resetWorks: true, holdWorks: true,
      consoleRx: 8, bridgeOn: false, serdb: false, register: '',
      spiIn: [], spiAt: -1, cpu: 'linux', log: [], failAfter: null, unplugged: false,
      configuration: {}, claimed: null, opened: false, speed: 0, replies: [], readers: [],
      mute: false, spoil: () => false, spiData: null,
    });
  }

  // -- USBDevice
  async open() { if (this.unplugged) throw new Error('No device.'); this.opened = true; }
  async claimInterface(n) { this.claimed = n; }
  async close() {
    this.opened = false;
    this.readers.splice(0).forEach(([, fail]) => fail(new Error('closed')));
  }
  transferIn(endpoint, length) {
    assert.equal(endpoint, 6);
    assert.equal(length, 512);
    if (!this.opened) return Promise.reject(new Error('The device must be opened first.'));
    return new Promise((ok, fail) => { this.readers.push([ok, fail]); this._deliver(); });
  }
  _deliver() {
    while (this.readers.length && this.replies.length) {
      this.readers.shift()[0]({ status: 'ok', data: new DataView(Uint8Array.from(this.replies.shift()).buffer) });
    }
  }
  async transferOut(endpoint, packet) {
    assert.equal(endpoint, 6);
    assert.ok(this.opened && this.claimed === 2 && packet[0] === 0xaa && packet.at(-1) === 0);
    if (this.unplugged) { await this.close(); throw new Error('The device was disconnected.'); }
    if (packet.length === 3) { this.speed = packet[1]; return; }
    assert.ok(packet[1] === 0x74 && packet.at(-2) === 0x75 && (packet[2] & 0xc0) === 0x80);
    const count = packet[2] & 0x3f, address = packet[3] >> 1;
    let reply;
    if (packet[3] & 1) {
      const length = packet.length === 8 ? 1 + (packet[4] & 0x3f) : 1;
      const got = this._i2cRead(address, length);
      reply = got ? [1, ...got] : [0, ...filled(length, 0xff)];
    } else {
      assert.equal(packet.length, 5 + count);
      const data = [...packet.slice(4, 3 + count)];
      reply = this.spoil(address, data) ? filled(count, 0) : this._i2cWrite(address, data);
    }
    if (!this.mute) this.replies.push(reply);
    this._deliver();
  }

  // -- I2C
  _i2cWrite(address, data) {
    const refused = filled(data.length + 1, 0), accepted = filled(data.length + 1, 1);
    if (!this.powered) return accepted; // SDA held low by the dead chip
    if (!this.wired) return refused;
    if (address === 0x59 && this.registerSlave) return this._registers(data, accepted, refused);
    if (address !== 0x49) return refused;
    if (Buffer.from(data).toString() === 'MSTAR') {
      if (this.bridgeOn) return refused;
      this.bridgeOn = true;
      return accepted;
    }
    if (!data.length) return accepted;
    if (!this.bridgeOn) return refused;
    if (data[0] === 0x10) this.spiIn.push(...data.slice(1));
    else if (data[0] === 0x11) this.spiAt++; // from -1; a repeat loses a byte
    else if (data[0] === 0x12) this._spiDone();
    else if (data[0] === 0x24) this.bridgeOn = false;
    else assert.fail(`bridge command ${data}`);
    return accepted;
  }

  _i2cRead(address, length) {
    if (this.wired && address === 0x59 && this.serdb) return [this.register === '14,19' ? this.consoleRx : 0];
    if (!this.wired || address !== 0x49 || this.spiAt < 0) return null;
    const out = this._spiData(this.spiAt, length);
    this.spiAt += length;
    return out;
  }

  _registers(data, accepted, refused) {
    if (Buffer.from(data).toString() === 'SERDB') { this.serdb = true; return accepted; }
    if (!data.length) return accepted;
    if (!this.serdb) return refused;
    if (data[0] === 0x45 && data.length === 1) { this.serdb = false; return refused; }
    if (data[0] === 0x10) {
      this.register = `${data[3]},${data[4]}`;
      if (data.length === 6 && this.register === '14,19') this.consoleRx = data[5];
      if (data.length === 6 && this.register === '14,92' && data[5] === 0x79) {
        if (this.resetWorks) this._reset();
        accepted[accepted.length - 1] = 0;
      }
    }
    return accepted;
  }

  _reset() {
    this.serdb = false;
    this.consoleRx = 8;
    if (!this.holdWorks) this.bridgeOn = false;
    // The boot ROM reads the flash, and cannot while the bridge has it.
    this.cpu = S.hasIpl(this.flash) && !this.bridgeOn ? 'linux' : 'idle';
  }

  // -- SPI
  _spiData(at, length) {
    if (this.spiData) { const out = this.spiData(at, length); if (out) return out; }
    const [op, a, b, c] = this.spiIn;
    if (op === 0x03) { const from = (a << 16 | b << 8 | c) + at; return this.flash.slice(from, from + length); }
    const source = { 0x9f: this.ids[0] || this.jedec, 0x05: [this.sr], 0x5a: this.sfdp }[op];
    assert.ok(source, `read after ${this.spiIn}`);
    return padded(source.slice(at, at + length), length, 0xff);
  }

  _spiDone() {
    const command = this.spiIn, reading = this.spiAt >= 0;
    this.spiIn = [];
    this.spiAt = -1;
    if (!command.length) return;
    const [op, a, b, c] = command, at = a << 16 | b << 8 | c;
    if (op === 0x9f) this.ids.shift();
    if (reading) return;
    if (op === 0x06) { this.sr |= 2; return; }
    assert.ok(this.sr & 2, 'write without write enable');
    this.sr &= ~2;
    if (op === 0x01) { if (!this.stickyProtection) this.sr = a; return; }
    if (this.failAfter !== null && --this.failAfter < 0) { this.unplugged = true; return; }
    this.log.push([op, at]);
    if (this.sr & 0x3c) return;
    if (op === 0xd8) this.flash.fill(0xff, at, at + BLOCK);
    else if (op === 0x02) {
      assert.ok(command.length <= 260 && at % 256 === 0);
      command.slice(4).forEach((value, i) => { this.flash[at + i] &= value; });
    } else assert.fail(`SPI ${command}`);
  }

  erased() { return this.log.filter(([op]) => op === 0xd8).map(([, at]) => at); }
}

const uimage = (name, length) => bytes(padded(bytes([0x27, 5, 0x19, 0x56], filled(8, 0), u32(length, true)), 32, 0),
  padded(bytes(name), 32, 0), filled(length, 0x6b));
const uboot = (die = 'I6B0') => bytes(padded(bytes([2, 0, 0, 0xea], 'IPL_', filled(5000, 0x69)), 0x20000, 0xff),
  uimage(`MVX4##${die}openIPC#CM_UBT1501#XVM`, 9000));
function stockFlash(die = 'I6B0') {
  const flash = filled(MIB, 0xaa);
  flash.fill(0xff, 0, 0x40000);
  flash.set(uboot(die));
  flash.set(bytes([1, 2, 3, 4], 'bootdelay=0\0ethaddr=00:11:22:33:44:55\0\0'), 0x3f000);
  flash.set(uimage(`MVX4##${die}g#######KL_LX409`, 0x30000), 0x40000);
  return flash;
}
function openipcFlash() {
  const flash = filled(MIB, 0x77);
  flash.fill(0xff, 0, 0x40000);
  flash.set(uboot());
  flash.set(uimage('Linux', 70000), 0x50000);
  return flash;
}

async function ready(fake) {
  const camera = new S.Camera(fake, FAST);
  await camera.connect(0);
  await camera.park();
  await camera.identify();
  return camera;
}
async function bus(fake) {
  const usb = new S.Ch347(fake, FAST);
  await usb.open();
  return usb;
}

describe('CH347T over WebUSB', () => {
  it('builds the same packets as the CLI', () => {
    const text = p => Buffer.from(p).toString('hex');
    assert.equal(text(S.writePacket(0x49, [0x12])), 'aa748292127500');
    assert.equal(text(S.readPacket(0x49, 1)), 'aa748193c07500');
    assert.equal(text(S.readPacket(0x59, 33)), 'aa7481b3e0c07500');
    assert.throws(() => S.writePacket(0x49, filled(61, 0)), RangeError);
    assert.throws(() => S.readPacket(0x49, 61), RangeError);
    assert.throws(() => S.readPacket(0x49, 0), RangeError);
  });

  it('claims the vendor interface and asks for 400 kHz', async () => {
    const fake = new FakeCamera();
    await bus(fake);
    assert.equal(fake.claimed, 2);
    assert.equal(fake.speed, 0x62);
  });

  it('drops what a closed tab left in the endpoint', async () => {
    const fake = new FakeCamera(openipcFlash());
    fake.replies = [[1, 9, 9], [0], [1, 1]];
    assert.equal(await (await ready(fake)).identify(), '207014');
  });

  it('does not take the FF after a refused address for data', async () => {
    const fake = new FakeCamera();
    const usb = await bus(fake);
    fake.wired = false;
    await assert.rejects(usb.run([[0x49, 8]]), S.Nack);
  });

  it('refuses the whole queue when one transaction in it is refused', async () => {
    const fake = new FakeCamera(openipcFlash());
    const bridge = new S.Bridge(await bus(fake));
    await bridge.start();
    let n = 0;
    fake.spoil = (address, data) => data[0] === 0x10 && n++ === 1;
    await assert.rejects(bridge.spi([3, 0, 0, 0, ...filled(100, 0)], 8), S.Nack);
    assert.ok(!fake.spiIn.length && fake.spiAt === -1, 'chip select is released');
  });

  it('ends the session after a lost reply', async () => {
    const fake = new FakeCamera();
    const usb = await bus(fake);
    fake.mute = true;
    await assert.rejects(usb.run([[0x49, []]]), /No answer/);
    fake.mute = false;
    await assert.rejects(usb.run([[0x49, []]]), /Connect it again/);
  });

  it('explains an adapter that cannot be opened', async () => {
    const fake = new FakeCamera();
    fake.unplugged = true;
    await assert.rejects(bus(fake), /WinUSB/);
  });
});

describe('Flash chip', () => {
  const nor = async fake => {
    const bridge = new S.Bridge(await bus(fake));
    assert.equal(await bridge.start(), true);
    return new S.Nor(bridge);
  };

  it('reads across I2C transactions without losing a byte', async () => {
    const data = Uint8Array.from({ length: 4096 }, (_, i) => i * 7);
    const chip = await nor(new FakeCamera(data));
    same(await chip.read(16, 200), data.slice(16, 216));
  });

  it('ignores the first id and refuses an unstable one', async () => {
    assert.equal((await (await nor(new FakeCamera())).readId()).name, '207014');
    const fake = new FakeCamera();
    fake.ids = [[1, 2, 3], [1, 2, 3], [1, 2, 3]];
    await assert.rejects((await nor(fake)).readId(), /changes between reads/);
    const none = new FakeCamera();
    none.jedec = [255, 255, 255];
    none.ids = [];
    await assert.rejects((await nor(none)).readId(), /no SPI NOR/);
  });

  for (const [table, code, want] of [
    [MIB, 20, MIB], [null, 23, 8 * MIB], [16 * MIB, 0x77, 16 * MIB],
    [MIB, 23, /SFDP table/], [null, 0x77, /does not tell/], [32 * MIB, 25, /over 16 MB/],
  ]) {
    it(`size: SFDP ${table}, id byte ${code}`, async () => {
      const fake = new FakeCamera();
      fake.sfdp = table ? sfdp(table) : filled(256, 0xff);
      const size = (await nor(fake)).size({ id: [0x20, 0x70, code], name: 'x' });
      if (want instanceof RegExp) await assert.rejects(size, want);
      else assert.equal(await size, want);
    });
  }

  it('clears write protection, keeps quad enable, and says when it stays', async () => {
    const fake = new FakeCamera();
    fake.sr = 0x80 | 0x40 | 0x1c;
    await (await nor(fake)).unprotect();
    assert.equal(fake.sr, 0xc0);
    const stuck = new FakeCamera();
    Object.assign(stuck, { sr: 0x9c, stickyProtection: true });
    await assert.rejects((await nor(stuck)).unprotect(), /WP#/);
  });
});

describe('Camera', () => {
  it('tells no camera from one without power', async () => {
    const unwired = new FakeCamera();
    unwired.wired = false;
    await assert.rejects(new S.Camera(unwired, FAST).connect(0), /swap them/);
    const dead = new FakeCamera();
    dead.powered = false;
    await assert.rejects(new S.Camera(dead, FAST).connect(0), /no power/);
  });

  it('attaches and parks while Linux prints on the wire', async () => {
    const fake = new FakeCamera(openipcFlash());
    let n = 0;
    fake.spoil = () => ++n % 37 === 0 && n < 90;
    await ready(fake);
    assert.equal(fake.cpu, 'idle');
  });

  it('parks the CPU, also after a cut run, and boots it again', async () => {
    const fake = new FakeCamera(openipcFlash());
    await (await ready(fake)).close();
    const camera = await ready(fake);
    assert.ok(fake.cpu === 'idle' && fake.bridgeOn && fake.consoleRx === 0);
    await camera.startCamera();
    assert.ok(fake.cpu === 'linux' && !fake.bridgeOn && !camera.parked);
  });

  for (const [fault, match] of [
    ['resetWorks', /did not reset/], ['holdWorks', /did not stay on/], ['registerSlave', /register slave/],
  ]) {
    it(`does not call it parked without ${fault}`, async () => {
      const fake = new FakeCamera(openipcFlash());
      fake[fault] = false;
      const camera = new S.Camera(fake, FAST);
      await camera.connect(0);
      await assert.rejects(camera.park(), match);
      assert.equal(camera.parked, false);
      // Whoever may have stopped the camera has to start it again.
      assert.equal(camera.held, fault !== 'registerSlave');
      if (camera.held) await camera.startCamera();
      assert.ok(fake.cpu === 'linux' && !fake.bridgeOn && !camera.held);
    });
  }

  it('backs up the whole chip', async () => {
    const fake = new FakeCamera(stockFlash());
    const seen = [];
    same(await (await ready(fake)).backup((done, total) => seen.push([done, total])), stockFlash());
    assert.deepEqual(seen.at(-1), [MIB, MIB]);
    assert.equal(fake.log.length, 0);
  });

  it('refuses a link that reads differently', async () => {
    const fake = new FakeCamera(stockFlash());
    const camera = await ready(fake);
    let n = 0;
    fake.spiData = (at, length) => (n++ === 500 ? filled(length, 0) : null);
    await assert.rejects(camera.backup(), /differ/);
  });

  it('does not write with the CPU running', async () => {
    const fake = new FakeCamera(openipcFlash());
    const camera = new S.Camera(fake, FAST);
    await camera.connect(0);
    await camera.identify();
    await assert.rejects(camera.write(stockFlash()), /not parked/);
    assert.ok(!fake.log.length && !camera.touched);
  });

  it('erases block 0 first and writes it last', async () => {
    const fake = new FakeCamera(stockFlash());
    const camera = await ready(fake);
    await camera.write(openipcFlash());
    same(fake.flash, openipcFlash());
    assert.deepEqual(fake.log[0], [0xd8, 0]);
    assert.ok(fake.log.at(-1)[1] < BLOCK);
  });

  it('a U-Boot write leaves the rest of the flash alone', async () => {
    const fake = new FakeCamera(stockFlash());
    const { data } = S.planWrite(uboot(), stockFlash());
    await (await ready(fake)).write(data);
    same(fake.flash.slice(0x40000), stockFlash().slice(0x40000));
    same(fake.flash.slice(0, 0x40000), data);
    assert.equal(Math.max(...fake.erased()), 0x30000);
  });

  it('can be repeated after a cut anywhere', async () => {
    const data = padded(uboot(), 0x40000, 0xff);
    const whole = new FakeCamera(stockFlash());
    await (await ready(whole)).write(data);
    const total = whole.log.length;
    for (const cut of [0, 1, total >> 1, total - 1]) {
      const fake = new FakeCamera(stockFlash());
      const camera = await ready(fake);
      fake.failAfter = cut;
      await assert.rejects(camera.write(data), S.UsbError);
      assert.ok(camera.touched);
      await camera.close();
      Object.assign(fake, { unplugged: false, failAfter: null });
      await (await ready(fake)).write(data);
      same(fake.flash.slice(0, 0x40000), data, `cut at ${cut}`);
    }
  });

  it('finds a block that did not take', async () => {
    const fake = new FakeCamera(stockFlash());
    const camera = await ready(fake);
    Object.assign(fake, { sr: 0x84, stickyProtection: true });
    camera.nor.unprotect = async () => {};
    await assert.rejects(camera.write(openipcFlash()), /flash differs at/);
  });
});

describe('Images', () => {
  it('reads the die and the MAC address', () => {
    assert.equal(S.dieTag(uboot()), 'I6B0');
    assert.equal(S.dieTag(uboot('I6E#')), 'I6E');
    assert.equal(S.dieTag(filled(0x50000, 0xff)), null);
    assert.equal(S.stockEthaddr(stockFlash()), '00:11:22:33:44:55');
  });

  it('tells a U-Boot from a dump and says what follows', () => {
    const onStock = S.planWrite(uboot(), stockFlash());
    assert.equal(onStock.kind, 'uboot');
    assert.equal(onStock.data.length, 0x40000);
    assert.match(onStock.notes.join(' '), /does not hold OpenIPC.*00:11:22:33:44:55/);
    assert.deepEqual(S.planWrite(uboot(), openipcFlash()).notes, []);
    assert.equal(S.planWrite(stockFlash(), openipcFlash()).kind, 'dump');
    assert.match(S.planWrite(uboot(), filled(MIB, 0xff)).notes[0], /Could not check/);
  });

  for (const [name, image, match] of [
    ['wrong size', filled(0x90000, 0xff), /whole-chip dump of exactly 1048576/],
    ['blank dump', filled(MIB, 0xff), /no SigmaStar IPL/],
    ['another U-Boot', filled(0x30000, 0x11), /no SigmaStar IPL/],
    ['U-Boot without a name', uboot().slice(0, 0x20000), /name its die/],
    ['U-Boot for another die', uboot('I6E#'), /built for I6E and this camera is I6B0/],
    ['dump of another die', stockFlash('I6E#'), /built for I6E/],
  ]) {
    it(`refuses: ${name}`, () => assert.throws(() => S.planWrite(image, stockFlash()), match));
  }
});
