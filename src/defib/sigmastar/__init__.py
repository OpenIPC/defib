"""SigmaStar recovery through the console pins, used as I2C.

The SoC has I2C slaves on the pads of its console UART: TX is SDA, RX is SCL.
Nothing has to be switched on. One slave (0x49) bridges to the SPI flash, the
other (0x59) reads and writes SoC registers. They are hardware: they answer with
any flash contents, a blank boot area included, and with Linux running.

``ch347`` is the USB-to-I2C programmer, ``bridge`` the two slaves, ``nor`` the
flash chip behind them, ``recovery`` the operations in a safe order.

The one trick is keeping the camera's own CPU away from the flash. The bridge
stays on across a SoC reset, and while it is on the boot ROM cannot read the
flash, so a reset with the bridge on parks the CPU: no U-Boot, no Linux, no
second master writing its settings. Turning the bridge off and resetting once
more starts the camera.

Provenance: the pin function is in the SSC333 product brief, the CH347 stream
commands in WCH's documentation. The slaves' commands were known from public
notes and tools (linux-chenxing, MicroSNANDer, flashrom) and measured on an
Anjoy MC-J10 (SSC335); no code was copied. The reset behaviour is our own
measurement on that board.
"""
