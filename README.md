# <img src="docs/logo.png" height="44" align="absmiddle" alt=""> C3CAST

### The 5 EUR DATV modulator

**Plug. Flash. Play.** A small web console for DVB-S2 amateur TV from a low-cost ESP32-C3 board. **Windows 10/11.**

**New in 1.1.1:** a sharper picture with H.265 on NVIDIA graphics cards, and **Test my computer** for OBS now also raises the video bitrate when there is room.

**Since 1.1.0:** **OBS** as a fourth source, **Test my computer** (finds the biggest picture size your PC can encode live), a live **Zoom** for the USB camera, your own **music for still pictures**, a **Local** mode for practising at home, and a **Help** page with the board pinout.

Since 1.0.0 you can also watch up to two signals with the integrated receivers (RTL-SDR, MiniTiouner or PicoTuner).

The board costs about 5 EUR. To get on the air via QO-100 you also need RF output filtering, an amplifier and a 2.4 GHz dish: see [Please read before transmitting](#please-read-before-transmitting).

<p align="center">
  <a href="https://youtu.be/eaLuslmMdow">
    <img src="https://i.ytimg.com/vi/eaLuslmMdow/hqdefault.jpg" alt="C3CAST demo video" width="640">
  </a>
  <br>
  <b>&#9654; Press to play the demo video</b>
</p>

<h1 align="center"><a href="https://github.com/HB9IIU/C3CAST/releases/latest">&#11015; Download C3CAST for Windows</a></h1>
<p align="center">Windows 10/11 &nbsp;·&nbsp; no installation &nbsp;·&nbsp; unzip and double-click</p>

C3CAST is a simple helper around the excellent **[ESP32-DATV](https://github.com/SP8ESA/ESP32-DATV)** firmware by
**Kacper SP8ESA**. His firmware does the real work: it turns the ESP32-C3's own Wi-Fi radio into a DVB-S / DVB-S2
transmitter on 13 cm. Please read his project for how it works, its measurements and its limits; this page does not repeat them.

# 🔌 PLUG &nbsp;·&nbsp; ⚡ FLASH &nbsp;·&nbsp; ▶ PLAY

C3CAST only wraps it for a **Seeed Studio XIAO ESP32-C3** so that a ham can get on the air without a toolchain:

1. **Plug** the XIAO into a USB port (the native USB port, no extra adapter).
2. **Flash** it from the page: one button, two clicks, about 30 seconds. A brand-new blank board works too.
3. **Play**: pick a picture, the SBB clock card, a USB camera or OBS, choose symbol rate and FEC, press **Start**.

by HB9IIU

<p align="center">
  <img src="docs/screenshot.png" alt="C3CAST 1.0.0 with the live QO-100 spectrum, transmit controls, two received DATV pictures, magic eyes and CPU-load meter" width="1100">
  <br><em>C3CAST 1.0.0 with two live receivers.</em>
</p>

## The board

<img src="docs/board-pic.png" alt="Seeed Studio XIAO ESP32-C3" width="200" align="right">

The whole modulator is one **[Seeed Studio XIAO ESP32-C3](https://www.seeedstudio.com/Seeed-XIAO-ESP32C3-p-5431.html)**, a
thumb-sized board that costs about 5 EUR / USD (Seeed lists it at $4.90; shop and shipping change that).

- **Chip:** ESP32-C3, RISC-V at 160 MHz, 4 MB flash, 320 KB RAM, 2.4 GHz Wi-Fi and Bluetooth LE.
- **USB-C:** the chip's *native* USB. It is the only cable you need: the PC sends the symbols over it and C3CAST flashes through it.
- **U.FL connector** (bottom centre): the RF output. Use a small antenna, or a dummy load / attenuator for bench tests.
- **B / R buttons:** boot and reset. Flashing resets the board over USB by itself; if a board is ever not found, hold **B** while
  plugging it in to force download mode.
- **Pin D10:** the PTT output of C3CAST (high while transmitting). D9 is the boot button: do not pull it low at power-up. The **Help** page of the app shows the pinout.

The RF is produced by the chip's own Wi-Fi radio, driven by SP8ESA's firmware; there is no other RF hardware on the board. C3CAST is
built and tested on this XIAO. SP8ESA's own project uses an ESP32-C3 SuperMini.

## What you get

- **Flash button**: installs the firmware (SP8ESA's, with the PTT pin moved to D10) over the same USB cable. It only flashes the
  board you pick and confirm. No Arduino IDE, no PlatformIO needed to use it.
- **Four sources**:
  - **Picture**: a PNG or JPG. A small picture is never enlarged; it sits on a 16:9 screen with black bars. It can carry **music**: three soundtracks are included, and you can copy your own MP3, WAV, M4A, OGG or FLAC files into the `sounds` folder and they play in random order (or choose the test melody, or no sound).
  - **SBB clock**: a live station-clock test card with test tones.
  - **USB camera**: callsign, UTC time and a scrolling text on the picture, a live **Zoom** (1 to 4 times, also on air), and an audio-delay slider for lip sync.
  - **OBS**: stream from OBS Studio to C3CAST over SRT (Settings, Stream, Custom, server `srt://127.0.0.1:9001`); the picture and sound go on air, and OBS may stay on before and after. The **i** button next to OBS explains the steps.
- **Frequency**: click a free slot on the **live QO-100 wideband spectrum** (the BATC feed) or just type it
  (2300 to 2450 MHz, always possible, also offline and for bench tests). The page shows the downlink slot and whether it *looks* free on the live spectrum. That is only a hint: always listen first.
- **Link settings**: DVB-S2 QPSK, symbol rates 125 / 250 / 333 / 500 / 1000 kS/s, FEC 1/2, 2/3, 3/4 or 4/5, output level with limits you set yourself ([what that means](#output-level)).
- **Video settings are automatic**: picture size, bitrate and audio follow the symbol rate (AAC-LC audio, the same strategy as QOCAST), from two size tables (one for the camera and OBS, one for pictures and the clock) that are the same for H.264, H.265, H.266 and AV1. H.264 and H.265 use the NVIDIA GPU encoder when there is one, otherwise software encoding; H.266 and AV1 always use software encoding. You never set video parameters yourself.
- **Test my computer**: for the camera, OBS and the SBB clock, one button finds the biggest picture size *your* computer can encode live for the codec, symbol rate and FEC you selected. It runs the real encoder for about 10 seconds per size, starting with the biggest, and nothing goes on air. For OBS it then raises the video bitrate in small steps while enough of the channel stays free. The result is remembered and used from then on; a **Size table** link shows all sizes.
- **Satellite and Local mode**: Local is for practising at home, your receiver hears your own transmitter directly and the spectrum shows a simulated signal of yours. Switch back to Satellite to receive other stations.
- **Remembers your settings**: source, symbol rate, FEC, codec, output level, picture and camera are saved when you press **Start** and are back the next time you open the app.
- **Help page**: the **Help** button at the top explains the sources, the codecs, the computer test and the modes, and shows the board pinout.
- **PTT output on D10**: high while RF is on, low otherwise; to key a relay or an amplifier through its own driver.
- **Finds the board by itself** (and remembers it), shows UTC, runs offline (no internet needed), one Start/Stop button.

## Quick start (Windows)

No installation, no Python, no drivers to set up:

1. Download the portable package **C3CAST-Portable-x64** (the `.zip` on the [Releases page](https://github.com/HB9IIU/C3CAST/releases/latest)) and unzip it anywhere.
2. Double-click **C3CAST.exe**. A small window opens (close it to quit) and your browser shows the page.
3. Plug in the XIAO. If the page does not say *board connected*, press **Flash**.
4. **Set up once** on the **Setup** page: callsign and locator.
5. **Choose a source**: a picture, the SBB clock card, a USB camera or OBS (press the **i** next to OBS for its setup).
6. **Choose frequency, symbol rate and FEC.** Click a slot on the spectrum or type the frequency. Start at a low output level.
7. Press **Start**, then check your spectrum and the picture on a receiver. **Stop** ends the transmission, **END** closes the app.

Start on a dummy load or an attenuator first.

Your own pictures go in the `pictures` folder and your own music (MP3, WAV, M4A, OGG or FLAC) in the `sounds` folder next to the exe (three soundtracks are already there); press **Reload** afterwards.
Your settings are saved in `config.json` there, and callsign, locator and clock lead time are on the **Setup** page. The **Help** button explains the rest.

## Please read before transmitting

- **Licensed radio amateurs only.** You are responsible for the frequency, power and bandwidth you use.
- **For on-air operation, use suitable RF output filtering and verify the transmitted spectrum**, as recommended by SP8ESA.
  See the [upstream project for measurements](https://github.com/SP8ESA/ESP32-DATV#spectra). Start bench tests with a dummy load or attenuator.
- C3CAST is made for experiments, not for calibrated power: see *Output level* below.

### Output level

The Level slider runs from your **lowest** configured level up to your **highest** level. Press **Start** to transmit and **Stop** to end transmission.
You set both with the **Limits** button next to the Level slider: drag two handles on one track (1 to 480; the default is 15 to 100). This is a digital amplitude setting,
**not calibrated power**: start low and check your own spectrum before raising it. C3CAST **remembers the level you last transmitted with** and starts at that level the next time, so check it before you press **Start**. A fresh
install starts at your lowest level. Transmission always requires pressing Start.

**Very low levels** (below about 15) show a spike in the middle of the signal, the board's own carrier leakage. For less power,
keep the level at 15 or more and use an attenuator after the board. **High levels** (above about 250) distort the signal.
HB9IIU measured one board: the output follows the setting closely up to about 100, compresses above about 250 (which usually means
more distortion), and is unreliable below about 15.

<p align="center"><img src="docs/output_level.png" alt="Output level versus measured output" width="720"></p>

The plot shows the firmware's whole range (1 to 480), which the measurements covered. The instrument and its settings were not recorded, so treat the numbers as indicative. The full table is in
[docs/BUILD_AND_TEST_NOTES.md](docs/BUILD_AND_TEST_NOTES.md).

## Video codecs

Choose **H.264, H.265, H.266 or AV1** under the symbol rate. The picture sizes are the same for all of them, and the note under the codec buttons says
whether the GPU or the processor encodes. The camera and OBS are often sent smaller than pictures and the clock (at 500 kS/s: 1280x720), because
that looks cleaner for moving pictures.

- **H.264 and H.265** use the NVIDIA GPU encoder when there is one, otherwise software encoding. H.265 is the usual choice. With H.265 on a recent NVIDIA card C3CAST always encodes for the best picture,
  which makes the delay about one second longer.
- **H.266 (VVC) and AV1** are experimental. They use the processor, need a second or two before the first picture, and the larger picture sizes may not keep up
  in real time on every computer: press **Test my computer** to find out. A first [benchmark on an i5-11600K](docs/H266_BENCHMARK_2026-10-29.md) found the
  higher-resolution H.266 profiles too slow.
- Audio stays AAC-LC, and the transport stream and radio settings stay the same.

C3CAST's integrated receivers support H.264, H.265, H.266 and AV1. The receiving station must support the selected format.
Developer tests are in [docs/H266_TESTING.md](docs/H266_TESTING.md).

## Bench test

No spectrum analyser? HB9IIU's **[Pocket QO-100 Spectrum Viewer](https://github.com/HB9IIU/ESP32-CYD-pocket-qo-100-spectrum-viewer)** shows
C3CAST's signal as a TX slot: a receive-only *"is it transmitting?"* indicator, not a measurement. Never connect the transmitter output
directly to it.

## Status

Version **1.1.1** is the latest package. Version 1.0.0 was the first stable version: the portable build passed automated
checks and the user confirmed it working with real receivers, as the screenshot above shows (two MiniTiouners receiving simultaneously).
The firmware comes from the SP8ESA project, so its limits apply: see his page for compatibility details.

### What's new in 1.1.1

- Sharper picture with H.265 on NVIDIA graphics cards, with new picture sizes for camera and OBS
- Test my computer for OBS now also raises the video bitrate when there is room
- The spectrum shows strong signals in full
- MiniTiouner Pro 2: the second receiver opens more reliably (thank you, Freddy, for testing!)
- FEC 3/5 has been removed from the transmit settings (receiving it still works)

**Please note:** with H.265 on NVIDIA the delay is about one second longer than before.

### What's new in 1.1.0

- **OBS as a source** - stream from OBS Studio over SRT, with a live preview in the page.
- **Test my computer** - for the camera, OBS and the SBB clock: finds the biggest picture size your computer can encode live, remembers it, and shows the size table.
- **USB camera** - live **Zoom**, an audio-delay slider (-3000 to +3000 ms) in place of the old automatic detection, and the text "Transmitted with C3CAST Version x.y.z".
- **Still pictures** - never enlarged, always on a 16:9 screen, and **your own music** from the `sounds` folder in random order.
- **Codecs** - H.264, H.265, H.266 and AV1 with one size table; the extra warnings and confirmation popups are gone.
- **Local mode** - practise at home; the receivers hear your own transmitter.
- **LNB offset** - each receiver has an LNB offset field (default 9750 MHz) and a **Measure LNB** button that finds the exact offset of your LNB on the QO-100 beacon.
- **Remembered settings** - source, symbol rate, FEC, codec, level, picture and camera; the level no longer drops back to the minimum.
- **Plain-language messages** - a message box, two live graphs and an event list while on air; the receiver panel shows one receiver when only one tuner is found.
- **Help page** - with the pinout of the XIAO ESP32-C3 and the PTT output on D10.

The full history is in the [changelog](docs/CHANGELOG.md).

## Notes

- **ffmpeg** (H.264, H.265, H.266, AV1 and AAC) is included in the portable package. When building from source, put one in `tools/ffmpeg/bin/`;
  it is not part of this repository.
- **Camera** support uses Windows DirectShow; other systems are not supported yet.
- **Firmware source** is in `src/` (PlatformIO, ESP-IDF 6.1). To rebuild it: `pio run`, then `python tools/export_firmware.py`
  to refresh what the Flash button writes.
- More details in the [changelog](docs/CHANGELOG.md), the [build and test notes](docs/BUILD_AND_TEST_NOTES.md) and [how it works](docs/HOW_IT_WORKS.md).

## Credits and licence

- **ESP32-DATV firmware: Kacper SP8ESA** (<https://github.com/SP8ESA/ESP32-DATV>). All the clever part is his work.
- **BATC**: the live QO-100 wideband spectrum feed (`eshail.batc.org.uk`), shown read-only. It needs an internet connection.

**Licence: PolyForm Noncommercial 1.0.0, the same as the firmware** (see [LICENSE](LICENSE) and the firmware's [LICENSE.upstream](LICENSE.upstream)). Free for noncommercial use, which the licence
explicitly says includes hobby projects and amateur pursuits. Anyone you pass a copy to must get the licence text and the
*Required Notice* lines at the top of `LICENSE` (HB9IIU for C3CAST, SP8ESA for the firmware). No commercial use.

Third-party parts keep their own licences: the Varela Round font (SIL OFL, in `webapp/fonts/`), esptool and the other Python
packages (installed by pip, not in this repository), and **ffmpeg** (a GPL build, shipped in the portable package but not in this repository; its licence text and notices are included there).

73 de HB9IIU
