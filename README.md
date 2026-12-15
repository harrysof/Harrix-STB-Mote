# Harrix STB-Mote

Android remote for G-MScreen-compatible HiSilicon set-top boxes, plus the
protocol notes and reference clients reconstructed while building it.

Download the APK from [Releases](https://github.com/harrysof/Harrix-STB-Mote/releases/latest).

Source artifact: `G-MScreen_1.0.22176+[May+7+2026]_APKPure.xapk`
(`mktvsmart.screen`, arm64-v8a, signed by *mktech*). The original XAPK is not
included in this repository.

| Path | What |
|---|---|
| `docs/g-mscreen-protocol.md` | Protocol notes — **start at §0.5**, the discovery + login the app really uses |
| `Harrix-STB-Mote-v1.0.apk` | Android release build (sideload; no Termux needed) |
| `reference/stb_device.py` | Discovery + control login + command client (verified against real hardware) |
| `reference/remote_gui.py` | **GUI remote** — easiest way to test the protocol from a PC |
| `reference/gmscreen.py` | Secondary HiSilicon layer: UPnP session, VIME, mirror start |
| `reference/scan.py` | LAN scanner (includes the 25860/20001 probes) |

## GUI remote

```bash
python reference/remote_gui.py
python reference/remote_gui.py --ip 192.168.100.6
```

It listens for the UDP 25860 broadcast on startup, auto-connects when it finds
exactly one box, and shows the decoded device record. If discovery is blocked
you can type an IP and press **Connect**. Buttons, keyboard arrows/Enter and
hold-to-repeat all send request-1040 key frames on the live control socket.

![GUI remote](docs/remote-gui.png)

- **Keyboard:** arrows, Enter (OK), Backspace (Back), digits, `+`/`-` volume,
  PageUp/PageDown channel, `H` home, `M` mute, `N` menu.
- **Console** (bottom right, once connected) sends an arbitrary request id and
  body, then prints any reply as hex/text. Use it to probe the unknown ids.
- **Windows firewall:** the first scan may prompt for Python. Allow it on
  private networks or Scan will find nothing; connecting by IP still works
  because that is outbound TCP.

### Run on Android (Termux)

Plain Termux has no display server, so Tkinter needs **Termux:X11**. The app
itself runs unchanged.

```bash
pkg update
pkg install x11-repo
pkg update
pkg install python python-tkinter termux-x11-nightly
```

Install the **Termux:X11** APK (separate from the package):
<https://github.com/termux/termux-x11/releases/tag/nightly> →
`termux-x11-default-release.apk`.

Start the display and the remote:

```bash
termux-wake-lock
termux-x11 :0 &
export DISPLAY=:0
am start --user 0 -n com.termux.x11/com.termux.x11.MainActivity

cd ~/gmscreen
python remote_gui.py --ip 192.168.100.6
```

Get the two files onto the phone either over USB (copy to `Download`, then
`termux-setup-storage` and `cp`), or straight from the PC:

```bash
# on the PC, inside reference/
python -m http.server 8000

# in Termux - use the PC's LAN address (ipconfig)
pkg install curl
PC=192.168.100.21
mkdir -p ~/gmscreen && cd ~/gmscreen
curl -O "http://$PC:8000/remote_gui.py"
curl -O "http://$PC:8000/stb_device.py"
```

Notes:

- `--ip` skips UDP discovery, which is the reliable choice on Android. If you
  want **Scan**, force-stop G-MScreen first (it can hold UDP 25860) and keep
  the screen on.
- The window is 520×600. If it is too small, raise the display scale in
  Termux:X11 preferences or rotate to landscape.
- Without a window manager the window is undecorated. `pkg install openbox`,
  then run `openbox &` after setting `DISPLAY` if you want decorations/focus.
- Phone and STB must be on the same subnet; guest Wi-Fi / AP isolation blocks
  both discovery and TCP.

## Android app (APK)

The latest APK is published on the
[Releases](https://github.com/harrysof/Harrix-STB-Mote/releases/latest) page
(`Harrix-STB-Mote-v1.0.apk`). It is a self-contained build of the remote (with
the format/reply/keepalive fixes). No Termux, Python, or X11 needed on the
phone.

![Android remote](docs/android-remote.png)

*Phone UI, shown in the connected/demo state.*

- Android 6.0+ (minSdk 23), targetSdk 36, package `com.harris.stbremote`,
  debug-key signed (sideload only).
- Same feature set: UDP scan, manual IP, full keypad + D-pad, hold-to-repeat,
  request-1040 keys, and the console for probing request ids.
- Starts with `192.168.100.6` prefilled and remembers the last successful IP.

Install:

1. Download `Harrix-STB-Mote-v1.0.apk` from Releases, copy it to the phone and
   tap it. Allow "install unknown apps" for the browser/file manager when
   prompted.
2. Or from the PC: `adb install -r Harrix-STB-Mote-v1.0.apk`.
3. If Scan says UDP 25860 is busy, force-stop G-MScreen first. Connecting by
   IP still works either way.

Rebuild:

```powershell
$env:JAVA_HOME="C:\Program Files\Android\Android Studio\jbr"
$env:ANDROID_HOME="$env:LOCALAPPDATA\Android\Sdk"
cd android
.\gradlew.bat assembleRelease
# app/build/outputs/apk/release/app-release.apk
```

The wire protocol is pure Java in
`android/app/src/main/java/com/harris/stbremote/StbProtocol.java`, shared with
the desktop checker in `android/tools/` (`ProtoCheck.java`, `mock_stb.py`).

## The two protocols

The app ships two independent stacks. The first is the main one.

1. **Discovery + control** — UDP broadcast **25860** carrying a 108-byte device
   record (reverse the bytes, XOR `0x5B`), then TCP **20001**:
   `HANDSHAKE_MOBILE`, a framed `<Command request="998">` carrying
   `<data>`/`<uuid>`, 108-byte record back. The socket stays open and all keys
   and commands ride it.
   - **Body format is negotiated by the login record**: flags byte 84 bit 6
     (`send_data_type`) selects **0 = XML** or **1 = compact JSON** for every
     request after login (login 998 itself is always XML). JSON must have no
     spaces and every value is a string, e.g. key Up is
     `{"request":"1040","array":[{"KeyValue":"1"}]}`.
   - **Replies** come back as 16-byte LE frames `GCDH` + length + type + status
     followed by a zlib body if length > 0 (handled by a background reader).
   - **Keepalive** is request `26` every ~10 s; the box drops idle clients.
   - Login is refused if the record's `connected_full` bit is set (another
     client already holds the slot).
2. **HiSilicon "MultiScreen"** — SSDP on 1900 (reply port 8009), UPnP SOAP,
   UDP input packets, VIME over HTTP, mirroring over RTP. Only used by the
   mirror page and the virtual keyboard.

### What was wrong with the old clients

The old Python and Android clients always sent XML for request `1040` (keys)
and every other command. They ignored the login flag that tells the client to
switch to compact JSON, so on a JSON-mode receiver the login succeeded and
returned the device record, but every later command was silently ignored or
answered with status `2` (format error). They also never read the `GCDH` reply
frames, never sent keepalive request `26`, and the Java client wrote the frame
prefix and payload as two separate TCP writes with `TCP_NODELAY`. Both clients
now negotiate the format, drain replies, send keepalive, check
`connected_full`, and write each request in a single write.

`HANDSHAKE_MOBILE_LIST` also returns the 108-byte record, but the box **closes
the connection** afterwards. It is only a port probe, not a control session.

## Verified live

```
$ python reference/stb_device.py discover
  192.168.100.6    GN-MAMO 090110362354 @ 192.168.100.6 (platform=96 sw=344 sat=1 sat2ip=0)
```

Full decoded record:

```
sn 090110362354  model GN-MAMO  ip 192.168.100.6
cpu_chip_id 5093ee197904a879  flash_id 0000000000000000
platform_id 96  sw_version 344  customer_id 64  model_id 7
sw_sub_version 17799  client_type 1  connected_full 0
sat 1  sat2ip 0  sat_finder 1  dlna 0  ott 0  like_platform_id 14
```

`client_type` / `connected_full` are live session flags: the broadcast and the
998 login reply can report different values for them.

Control login, observed on the same box:

```
HANDSHAKE_MOBILE                       -> 16-byte echo
<Command request="998">
  <data>MODEL</data><uuid>…</uuid>
</Command>                             -> 108-byte record, socket stays open
```

## Status of each piece

| Piece | Confidence | Notes |
|---|---|---|
| UDP 25860 discovery + record layout | **verified** | decoded from live broadcast |
| TCP 20001 control login (998) | **verified** | socket remains open for commands |
| XML/JSON format from flags bit 6 | **verified in app** | GN-MAMO record flags need to be read; `stb_device.py info` prints `use_json` |
| `GCDH` replies + keepalive 26 | **verified in app** | reader thread `i1.a`; replies: zlib body, status codes |
| `HANDSHAKE_MOBILE_LIST` | **verified** | returns the record, then closes; probe only |
| `Start%07dEnd` + `<Command request>` framing | **verified** | matches `a2.c`; commands survive on the socket |
| Key map for request 1040 | **verified** | full standard + platform-30 tables in §0.5 |
| Request-id catalogue (channels, EPG, PVR…) | **unknown** | large; extract from `XmlParser` |
| SSDP/UPnP session (`Hello`/`Ping`) | observed | secondary subsystem, not needed to log in |
| UDP key/mouse/touch packets | observed | mirror page only; little-endian |
| VIME | observed | reply 4386 layout partly inferred |
| Mirror RTP payload | **unknown** | needs `libmirror50_jni.so` RE or a capture |
| Live TV channel list | **unknown** | schema lives in `libdvbtoip.so` |

## Try it

```bash
python reference/stb_device.py discover
python reference/stb_device.py --ip 192.168.100.6 info
python reference/stb_device.py --ip 192.168.100.6 key 7      # Back

python reference/remote_gui.py
```

## Where the evidence came from

- `AndroidManifest.xml` decoded with `aapt2`
- DEX class/string tables (own parser, 33,733 classes)
- Java decompiled with jadx 1.5.7
- Live traffic against `GN-MAMO 090110362354`
- `GsRemoteControlFragment` key maps (`class a` / `class b`) for request 1040
- ELF symbols/strings in `libdvbtoip.so`, `libmirror*_jni.so`, `libairmouse_jni.so`
