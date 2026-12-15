# G-MScreen / HiSilicon "HiMultiScreen" wire protocol

Reconstructed from `G-MScreen 1.0.22176` (`mktvsmart.screen`, XAPK, arm64).

Everything below is taken from decompiled bytecode in the APK
(`com.hisilicon.multiscreen.*`, `com.alitech.dvbtoip.*`, `mktvsmart.screen.hisientry.*`).
Each section marks how confident the claim is:

- **Observed** – directly read out of code/constants.
- **Inferred** – follows from code but not exercised here.
- **Unknown** – not provable from the APK; needs a live STB capture.

No live set-top box was used, so treat *Inferred/Unknown* items as things to
confirm with a packet capture before you rely on them.

---

## 0. The shape of the thing

The phone is the client. The STB runs four independent servers:

There are **two independent protocols** in this app, and the first one is the
main path:

| Channel | Transport | Purpose |
|---|---|---|
| **Discovery** | **UDP broadcast, port 25860** | 108-byte device records |
| **Session / control** | **TCP, port 20001** | login + framed XML commands |
| Mirror-page input | UDP, custom binary (Vinput port) | touch/mouse/key while mirroring |
| VIME | HTTP POST + custom XML | virtual keyboard |
| Mirror | RTP/UDP to the phone on 8888 | STB screen → phone |
| Live TV | RTSP 554 + HTTP 8080 | DVB-to-IP |
| App list | HTTP 8867 + custom XML | enumerate / launch apps |
| UPnP subsystem | SSDP **1900** + SOAP | start/stop the sub-services above |

**The SSDP/UPnP layer is secondary.** It is the HiSilicon "MultiScreen" SDK that
backs the mirror page and VIME. It is *not* how the app finds or logs into the
box: a real device on this network answers the 25860 broadcast and the 20001
handshake while answering **no SSDP at all**.

Sections 1–3 below describe that secondary layer. Section 0.5 is the part you
need first.

---

## 0.5 Actual discovery and login

**Observed in code and verified live against `GN-MAMO 090110362354`.**

### Discovery — UDP broadcast 25860

`mktvsmart.screen.i1.b` runs `UdpSocketReceiveBroadcastThread`: it binds UDP
**25860** and accepts only datagrams of exactly **108 bytes**. The STB
broadcasts them periodically; no query is sent, you just listen.

Each datagram is obfuscated. `i1.b.a(byte[], length)` swaps byte `i` with
`length-1-i` and XORs both with **0x5B** (91), which is exactly
`reverse(buffer)` + `xor 0x5B`. The transform is self-inverse.

After de-obfuscation the record must start with the ASCII magic
**`39WwijOog54a`** (`q.J3`).

108-byte layout (all little-endian where multi-byte):

| Off | Size | Field |
|---|---|---|
| 0 | 12 | magic `39WwijOog54a` |
| 12 | 8 | STB serial, raw |
| 20 | 32 | model name, NUL-padded (`GN-MAMO`) |
| 52 | 8 | CPU chip id |
| 60 | 8 | flash id |
| 68 | 4 | IP, **byte-reversed** (`b[71].b[70].b[69].b[68]`) |
| 72 | 1 | platform id |
| 73 | 2 | software version, big-endian |
| 75 | 1 | customer id |
| 76 | 1 | model id |
| 77 | 3 | reserved 1 |
| 80 | 4 | sub-version, LE |
| 84 | 1 | flags: bit0 connected-full, bit1 client_type, bit2 sat, bits3-4 sat2ip, bit6 data format (0 XML, 1 JSON), bit7 spectrum |
| 85 | 1 | flags: bit0 sat_finder, bit1 dlna, bit2 ott |
| 88 | 1 | like_platform_id |
| 89 | 19 | reserved 3 |

The **display serial** is not stored as text. `GsMobileLoginInfo.a()` builds it
from the first six raw serial bytes as two 24-bit big-endian numbers formatted
`%06d%06d`:

```
raw 01 5f fe 05 87 72  ->  090110 + 362354  ->  "090110362354"
```

An entry is dropped from the list if no broadcast arrives for **5 s**
(`freemarker.cache.x.f4770j = 5000`), which is why the app's list empties when
the box goes away.

### Login — TCP 20001

The control session is `mktvsmart.screen.t.c()`:

1. write ASCII `HANDSHAKE_MOBILE` (16 bytes)
2. read the box's 16-byte echo of the same string
3. wait 300 ms
4. send the framed **request 998** with the client identity:

   ```xml
   <Command request="998"><data>MODEL</data><uuid>…</uuid></Command>
   ```

   `data` is `Build.MODEL`; `uuid` is a persisted value built by
   `mktvsmart.screen.util.f.a()` as two random UUIDs joined by `-`.
5. read the 108-byte record

The socket stays open after step 5, and every later command rides it. There is
no token and no password.

`HANDSHAKE_MOBILE_LIST` is a **different** call (`t.d()`): it also returns the
108-byte record, but the box closes the connection immediately afterwards. The
app uses it only to probe candidate ports 20000–20005 when you type an IP by
hand. On this firmware only 20001 answers; port 20000 is open but never replies.
`q.V4 = 20001`, `q.I4 = 20000`.

> Correction: an earlier version of these notes said the `HANDSHAKE_MOBILE` +
> request 998 flow times out. It only timed out because the 998 body was empty.
> With `<data>` and `<uuid>` the box answers with the record and keeps the
> socket open. `HANDSHAKE_MOBILE_LIST` is the one that hangs up.

### Commands — framed XML on the same socket

`a2.c()` writes:

```
Start + %07d(len) + End + <xml>
```

e.g. `Start0000071End<?xml ...?><Command request="1040">...`. The XML root is
always:

```xml
<Command request="NNNN">...</Command>
```

Request ids are in `mktvsmart.screen.q` (1000+, 2000+ families). Confirmed:

| Id | Body | Purpose |
|---|---|---|
| 998 | `<data>MODEL</data><uuid>…</uuid>` | login (see above) |
| 1040 | `<KeyValue>N</KeyValue>` | remote-control key press |

Remote keys inside the normal remote-control UI go through **this** channel, not
the UDP Vinput packets. The UDP path is used by the mirror page.

### Format negotiation — XML or compact JSON

Request 998 (login) is **always XML**, because the body format is only known
after the 108-byte record comes back. The record's flags byte (offset 84):

- **bit 6 = 0** → every later request is XML (`XmlParser` in the app).
- **bit 6 = 1** → every later request is **compact JSON** (`JsonParser` in the
  app). Values are strings and whitespace is rejected: the app uses
  `JSONObject.toString()`, which emits no spaces.

Android `ParserFactory.setDataType(login_info.getSend_data_type())` switches
parsers immediately after login. Examples for request 1040:

```xml
<!-- XML mode -->
<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><Command request="1040"><KeyValue>5</KeyValue></Command>
```

```json
{"request":"1040","array":[{"KeyValue":"5"}]}
```

Empty requests such as keepalive 26 and mute query 19:

```xml
<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><Command request="26" />
```
```json
{"request":"26"}
```

Sending the wrong format produces status `2` (format error) or is ignored, even
though login succeeded — this is the bug the earlier clients had: they always
sent XML.

### Replies, statuses and keepalive

The receiver answers on the same socket with a **16-byte little-endian frame**
(see the reader thread `i1.a` in the APK):

| Off | Size | Field |
|---|---|---|
| 0 | 4 | ASCII `GCDH` |
| 4 | 4 | payload length, uint32 LE (0 = no body) |
| 8 | 4 | type: request id answered, or 2000–2999 notification |
| 12 | 4 | status: 0 OK, 1 failed, 2 format error, 3 out of memory, 5 timeout, 9 wrong password, 16 recording, 17 menu open |

If length > 0 the body is a zlib stream. Replies are matched by type only (no
sequence ids). Action requests like 1040 are commonly acknowledged with a
length-0 frame. Unsolicited notifications (2001 playing changed, 2002 channel
list changed, 2003 mute changed, 2004 TV/radio, 2005 timers, 2015 became master,
2019 satellite list) arrive on the same stream; the old clients never read any
of this, so errors were invisible and unread data piled up in the socket.

**Keepalive:** the receiver drops idle clients (Android keeps it alive and times
out after ~30 s of silence; PC notes say ~30–60 s). Send request `26` with an
empty body every 10 s. The APK's `SocketReceiveThread` also sends 26 after a
read timeout and again every ~12–16 s.

**Login refusal:** if the login record's bit 0 (`connected_full`) is set, the
receiver has no free client slot; the app reports `str_stb_is_full` (`-7`). The
old clients ignored this and carried on with a session the box would not use.

### Key values for request 1040

Extracted from `GsRemoteControlFragment` (`class a` / `class b`). Every platform
except **30** uses the standard column. The app repeats a held key every 300 ms
(`Timer` in `A0()`), which is also what the GUI does.

| Key | standard | platform 30 |
|---|---|---|
| up / down / left / right / OK | 1 / 2 / 3 / 4 / 5 | 24 / 25 / 22 / 23 / 27 |
| power | 42 | 44 |
| menu | 6 | 20 |
| back / exit | 7 | 21 |
| home | 82 | 82 |
| mute | 23 | 12 |
| red / green / yellow / blue | 8 / 9 / 10 / 11 | 16 / 17 / 18 / 19 |
| digits 0–9 | 12–21 | 0 = 10, 1–9 = 1–9 |
| recall | 29 | 58 |
| TV / radio | 22 | 11 |
| page up (CH+) | 37 | 34 |
| page down (CH−) | 38 | 35 |
| volume up | 35 | 56 |
| volume down | 36 | 57 |
| EPG | 32 | 29 |
| TXT | 34 | 30 |
| SUB | 31 | 28 |
| USB | 43 | 46 |
| record | 58 | 43 |
| play | 61 | 38 |
| stop | 62 | 39 |
| pause | 63 | 42 |
| previous | 64 | 40 |
| next | 65 | 41 |
| rewind | 59 | 36 |
| fast forward | 60 | 37 |

**Unknown:** the full request-id catalogue (channel list, EPG, PVR, sat finder,
timers…). `XmlParser.serialize()` / `parse()` contain the mapping; it is large
but mechanical to extract.

---

## 1. Discovery (SSDP) — secondary subsystem

> Use §0.5 for finding a box. This layer only works once you are talking to the
> HiSilicon "MultiScreen" services (mirror page, VIME, Vinput).

**Observed**

- M-SEARCH goes to the standard multicast group `239.255.255.250` on port
  **1900** (`SSDP.PORT = 1900`). What is non-standard is only the *reply* port:
  `ControlPoint.setSSDPPort(8009)` binds the search-response socket to 8009, so
  the box unicasts its reply there. `setHTTPPort(8060)` is the control point's
  own HTTP server used for event subscriptions.
- Search target:

```
ST: urn:schemas-upnp-org:device:HiMultiScreenServerDevice:1
```

- The control point is started with that same URN, so the STB answers
  `M-SEARCH` responses whose `ST`/`USN` match, plus periodic `NOTIFY`
  (`ssdp:alive` / `ssdp:byebye`).
- Devices are filtered by `device.getDeviceType().startsWith(...)`.

A plain M-SEARCH is enough:

```
M-SEARCH * HTTP/1.1
HOST: 239.255.255.250:8009
MAN: "ssdp:discover"
MX: 2
ST: urn:schemas-upnp-org:device:HiMultiScreenServerDevice:1

```

The `LOCATION` header points at the device description XML. Fetch it and read
`friendlyName`, `UDN`, and the `serviceList` (`serviceType`, `controlURL`,
`eventSubURL`, `SCPDURL`).

### Services the STB exposes

**Observed** (`UpnpMultiScreenDeviceInfo`):

| Constant | URN |
|---|---|
| `MULTISCREEN_DEVICE_TYPE` | `urn:schemas-upnp-org:device:HiMultiScreenServerDevice:1` |
| `ACCESS` | `urn:schemas-upnp-org:service:AccessControlServer:1` |
| `VINPUT` | `urn:schemas-upnp-org:service:VinputControlServer:1` |
| `VIME` | `urn:schemas-upnp-org:service:VIMEControlServer:1` |
| `MIRROR` | `urn:schemas-upnp-org:service:MirrorControlServer:1` |
| `GSENSOR` | `urn:schemas-upnp-org:service:GsensorControlServer:1` |
| `REMOTE_APP` | `urn:schemas-upnp-org:service:RemoteAppControlServer:1` |

---

## 2. Service ports: `QueryStateVariable`

The STB does **not** hardcode the service ports. It publishes them as UPnP
state variables, and the client queries them with the old UPnP 1.0
`QueryStateVariable` action.

**Observed** (`MultiScreenUpnpControlPoint.getStateVariable`,
`StateVariable.postQuerylAction`, `HiDeviceInfo.addOneUpnpService`):

```
POST <controlURL of the owning service> HTTP/1.1
SOAPACTION: "urn:schemas-upnp-org:control-1-0#QueryStateVariable"

<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"
            s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:QueryStateVariable xmlns:u="urn:schemas-upnp-org:control-1-0">
      <u:varName>HI_UPNP_VAR_VinpuServerURI</u:varName>
    </u:QueryStateVariable>
  </s:Body>
</s:Envelope>
```

The returned value is a URI string; the client only extracts the port
(`HostNetInterface.uri2port`), e.g. `VINPUT://192.168.1.20:8822` → `8822`.

Variables and the service that owns them:

| Variable | Service | Default port if absent |
|---|---|---|
| `HI_UPNP_VAR_VinpuServerURI` | VinputControlServer | 8822 |
| `HI_UPNP_VAR_GsensorServerURI` | GsensorControlServer | 11021 |
| `HI_UPNP_VAR_VIMEControlServerURI` | VIMEControlServer | 2015 |
| `HI_UPNP_VAR_VIMEDataServerURI` | VIMEControlServer | 2019 |

Other variables declared in the model that this client never queries:
`HI_UPNP_VAR_AccessRemoteList` (evented – carries reave/leave notifications),
`HI_UPNP_VAR_CLIENTID`, `HI_UPNP_VAR_MirrorParameter`,
`HI_UPNP_VAR_VIMEParameter`, `HI_UPNP_VAR_ProtocolInfo`.

> **Inferred:** always query first and fall back to the defaults. Ports are
> STB-firmware dependent; the constants in `MessageDef` are only fallbacks.

---

## 3. Session: Hello / Ping / Byebye

**Observed** (`AccessUpnpController`). All three are SOAP actions on
`AccessControlServer:1`.

`RemoteID` is the **phone's Wi-Fi MAC address** (`HiMscreenConnectService.o()` →
`WifiInfo.getMacAddress()`, fallback `08:00:27:9a:82:c2`). `RemoteIP` is the
phone's LAN IP. That pair is what the STB remembers for access control.

### Hello

Request args (all in):

| Name | Type | Value |
|---|---|---|
| `RemoteID` | string | phone MAC |
| `RemoteIP` | string | phone IP |
| `Version` | string | client version, app uses `3.0.1.0` |
| `DeviceInfo` | string | `Build.MODEL` |
| `SDKVersion` | int | `Build.VERSION.SDK_INT` |

Response args (out):

| Name | Type | Meaning |
|---|---|---|
| `CurrentRemoteID` | string | must equal the `RemoteID` you sent, otherwise access was refused |
| `SupportVideo` | string | `jpeg` or `h264` – mirror codec |
| `SupportHME` | int | non-zero → hardware mirror engine available |

`checkHello()` compares `CurrentRemoteID` with the sent id. If they differ the
client removes the device and treats it as inaccessible.

### Ping (keep-alive)

Every ~1.5 s:

| In | |
|---|---|
| `RemoteID` | string |
| `PingTime` | int – elapsed ms since the ping loop started |

| Out | |
|---|---|
| arg 0 | remote id echoed back, or one of the sentinel values below |
| arg 1 | `PingTime` echoed |

Sentinel semantics (from `accessPing`):

| Returned value | Meaning |
|---|---|
| your own RemoteID | still paired |
| `0.0.0.0` | "can access" wildcard – accepted |
| `0.0.0.1` | STB suspended |
| `REMOTE_ID_STB_MANUAL_OFF` | STB was switched off manually |
| anything else | you have been **reaved** (kicked) – someone else took control |

A missing/broken ping for ~15 consecutive failures (30 s) = network lost.

### Byebye

`RemoteID` in. Sent when the user disconnects.

**Unknown:** exact argument spelling on the wire for the *output* arguments.
The client calls `getOutputArgumentList().getArgument(0/1)` by index, so only
the order is guaranteed by this code. Read the device's SCPD
(`<service>/scpd.xml`) for the authoritative names.

---

## 4. Input channel – UDP binary packets

**Observed** (`MSGHeadObject`, `KeyboardRequest`, `MouseRequest`,
`TouchRequest`, `RemoteSensor`, `UDPClient`).

One UDP datagram per event, sent to `VinpuServerURI` (default 8822), **or** to
`GsensorServerURI` (default 11021) for sensor packets.

All multi-byte fields are **little-endian**. This is easy to get wrong: the
Java code calls `Short.reverseBytes`/`Integer.reverseBytes` on top of a
big-endian `ByteBuffer`, which nets out to little-endian on the wire.

### 4.1 Common 12-byte header

| Offset | Size | Field | Typical |
|---|---|---|---|
| 0 | 2 | `sndModule` | `1` (`MTSC_MODULE_RC_APP`) |
| 2 | 2 | `rcvModule` | `2` (`MTSC_MODULE_RC_CENTER`) |
| 4 | 2 | `msgType` | see table |
| 6 | 2 | **total length**, header included | 22 / 76 |
| 8 | 2 | reserved | `0` |
| 10 | 2 | reserved 2 | `0` |

`msgType` values (`MessageDef`):

| Value | Name |
|---|---|
| 1 | `MTSC_MSGTYPE_AcessDeviceStatus` |
| 2 | `MTSC_MSGTYPE_KEYBOARD` |
| 3 | `MTSC_MSGTYPE_MOUSE` |
| 4 | `MTSC_MSGTYPE_TOUCH` |
| 5 | `MTSC_MSGTYPE_FILE_PLAY_GET` |
| 6 | `MTSC_MSGTYPE_FILE_PLAY_RESPONSE` |
| 7 | `MTSC_MSGTYPE_FILE_PLAY_SET` |
| 8 | `MTSC_MSGTYPE_FILE_PLAY_SETRP` |
| 9 | `MTSC_MSGTYPE_SENSOR_NOTIFY` |
| 10 | `IPTV_CHANEL_GETALL` |
| 11 | `IPTV_CHANEL_UPDATE` |
| 12 | `IPTV_PLAYLIST_GETALL` |
| 13 | `IPTV_CHANLE_SWITCH` |
| 15 | `IPTV_CLOSE` |

Only 2/3/4 are used by the phone over UDP; 9 is sent on the sensor port.

### 4.2 Keyboard – 22 bytes, `msgType = 2`

```
00 01 00 02 00 | 02 00 | 16 00 | 00 00 00 00 | 07 01 | <key u32> | <state u32>
   snd  rcv     type=2   len=22    rsv        event=263
```

| Offset | Size | Field |
|---|---|---|
| 12 | 2 | event type, constant **263** |
| 14 | 4 | key code (see §4.6) |
| 18 | 4 | state: `1` = down, `0` = up |

A physical key press = two datagrams: down then up.

### 4.3 Mouse – 22 bytes, `msgType = 3`

| Offset | Size | Field |
|---|---|---|
| 12 | 2 | click/action type |
| 14 | 4 | `dx` (float truncated to int) |
| 18 | 4 | `dy` |

Action types (`RemoteMouse`):

| Value | Name |
|---|---|
| 256 | `MOUSE_ACTION_MOVE` |
| 513 | `MOUSE_RIGHT_SINGLE_CLICK` |
| 514 | `MOUSE_RIGHT_DOUBLE_CLICK` |
| 515 | `MOUSE_RIGHT_DOWN` |
| 516 | `MOUSE_RIGHT_UP` |
| 517 | `MOUSE_RIGHT_DOWN_MOVE` |
| 769 | `MOUSE_LEFT_SINGLE_CLICK` |
| 770 | `MOUSE_LEFT_DOUBLE_CLICK` |
| 771 | `MOUSE_LEFT_DOWN` |
| 772 | `MOUSE_LEFT_UP` |
| 773 | `MOUSE_LEFT_DOWN_MOVE` |
| 774 | `MOUSE_WHEEL` (uses `dx` = ±10.0) |

Quirk: `MOUSE_RIGHT_SINGLE_CLICK` (513) is **not** sent as a mouse packet. The
app translates it into a keyboard `BACK` key press (code 158) instead.

### 4.4 Touch – 76 bytes, `msgType = 4`

| Offset | Size | Field |
|---|---|---|
| 12 | 4 | finger count – the app always reports `2` |
| 16 | 12×5 | **five** slots of `x:int32, y:int32, pressed:int32` |

`pressed` is `1`/`0`. Five slots are always serialized even when only two are
in use; unused slots are zero-filled. Coordinates are in the mirror frame's
space; the app scales to **1279×719** (`MirrorPageView.B/C` divide by surface
size and multiply by `1279`/`719`), i.e. a 720p grid regardless of the actual
STB output size.

A lift is sent as the same coordinates with `pressed = 0`; the app often sends
the release packet twice.

### 4.5 Sensor (air mouse) – 18 bytes, separate format

Sent to `GsensorServerURI` (default 11021). **Not** the 12-byte header layout:

| Offset | Size | Field |
|---|---|---|
| 0 | 2 | `0` |
| 2 | 2 | sensor type (LE) |
| 4 | 2 | `0` |
| 6 | 4 | x (float32 LE) |
| 10 | 4 | y |
| 14 | 4 | z |

Sensor types: `1` accelerometer, `2` magnetic field, `3` orientation,
`4` gyroscope, `7` temperature.

### 4.6 Key codes

**Observed.** The "key code" is a **Linux input event code**
(`input-event-codes.h`), not an Android keycode. The app converts Android
keycodes to these values in `RemoteKeyboard.sendDownAndUpKeyCode`.

Frequently used:

| Code | Key | Code | Key |
|---|---|---|---|
| 2–11 | `1`…`0` | 102 | HOME |
| 14 | BACKSPACE | 103/105/106/108 | UP/LEFT/RIGHT/DOWN |
| 15 | TAB | 104 | PAGE UP (rewind) |
| 28 | ENTER | 109 | PAGE DOWN (forward) |
| 42 | LEFT SHIFT | 113 | MUTE |
| 54 | RIGHT SHIFT | 114/115 | VOL DOWN / UP |
| 57 | SPACE | 128 | STOP |
| 59/60/61/62 | RED/GREEN/YELLOW/BLUE | 139 | MENU |
| 16–25 | q w e r t y u i o p | 158 | BACK |
| 30–38 | a s d f g h j k l | 164 | PLAY/PAUSE |
| 44–50 | z x c v b n m | 168 / 159 | SCALE LEFT / RIGHT |
| 51/52/53 | `,` `.` `/` | 217 | SEARCH |
| 88 | F12 | 358 | INFO |
| | | 402 / 403 | CH+ / CH− |
| | | 479 | MORE |

Note 59–62 are vendor overrides (Linux `KEY_RED` is 398), so treat the table as
authoritative over the kernel headers. For printable characters the app wraps
shift-requiring keys with `42` down / `42` up around the press.

---

## 5. VIME – virtual keyboard / text input

VIME is a small session protocol on top of the same XML action format, carried
over **HTTP POST**. Three endpoints:

| Endpoint | Port (default) | Direction |
|---|---|---|
| `VIMEControlServerURI` | 2015 | phone → STB: enable / check / disable |
| `VIMEDataServerURI` | 2019 | phone → STB: `sendText`, `endInputFromPhone` |
| `VIME://<phoneIP>:2016` | 2016 | STB → phone: `callInputModule`, `endInputFromSTB`, disable |

The phone announces its own VIME callback address with the UPnP action
`SetVIMEParameter` on `VIMEControlServer:1`:

```
VIMEParameter = "VIME://" + <phone LAN IP> + ":2016"
```

**Observed** (`VIMEUpnpController.setVIMEParameter`, `HostNetInterface.ipAndPort2Uri`)
and `VImeClientController.startHttpServer` binds 2016.

### 5.1 Transport framing

`HiHttpClient.sendRequest` builds a deliberately minimal HTTP request:

```
POST / HTTP/1.0
CONNECTION: close
CONTENT-LENGTH: <n>

<xml body>
```

No `Host:`, no `Content-Type:`. The `Content-Length` header name is emitted
uppercase by cybergarage (`HTTP.CONTENT_LENGTH`), and the response is read
until the connection closes.

### 5.2 XML body

Serialized by `SaxXmlUtil.serialize`, parsed by `XMLHandler`. Root element is
`action`, and the argument list element is `argumentList` (cybergarage
`ArgumentList.ELEM_NAME`):

```xml
<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<action id="0x1101">
  <name>enableVirtualIME</name>
  <argumentList number="1">
    <argument number="2">
      <value name="status" type="Integer">1</value>
      <value name="other" type="String">…</value>
    </argument>
  </argumentList>
  <response responseFlag="yes" responseId="0x1102"/>
</action>
```

Details that matter:

- `id` and `responseId` are `0x` + lowercase hex of the numeric action id.
- `type` is the Java simple class name: `Integer`, `String`, `Short`, `Boolean`,
  `byte[]` … `byte[]` values are Base64.
- One `<argument>` = one logical argument carrying **N** `<value>` children.
  `argument number=` is the value count. Most actions use a single argument
  with several values.
- `responseFlag="yes"` asks for a reply; `responseId` is the id you expect back.
- Whitespace from the Java Transformer is cosmetic — the receiver uses SAX, so
  formatting is not significant.

### 5.3 Action ids

From `Action` / `MessageDef`:

| Id | Name | Notes |
|---|---|---|
| 4353 | `enableVirtualIME` | reply 4354 |
| 4369 | `disableVirtualIME` | reply 4370 |
| 4385 | `checkStatus` | reply 4386 |
| 20481 | `callInputModule` | STB → phone, reply 20482 |
| 20497 | `sendText` | reply 20498 |
| 20513 | `endInputFromPhone` | reply 20514 |
| 20529 | `endInputFromSTB` | STB → phone, reply 20530 |
| 4608–4657 | access controller notify set | SOAP/evented, not VIME |
| 12289 | `getAppList` | on 8867, reply 12290 |
| 12305 | `launchAPP` | on 8867, reply 12306 |
| 16385–16450 | speech/audio | Lex/iFlytek path |

### 5.4 State machine

**Observed** (`VImeClientController`, `VImeStatusDefine`):

Status values — client side `1..5`, server side `80..83`:

| Value | Name |
|---|---|
| 1 | `client_init` |
| 2 | `client_setup` |
| 3 | `client_ready` |
| 4 | `client_input` |
| 5 | `client_close` |
| 80 | `server_init` |
| 81 | `server_ready` |
| 82 | `server_input` |
| 83 | `server_deinit` |

Enable sequence:

1. `POST 2015` → `enableVirtualIME` (4353).
2. STB replies 4354. If that reply maps the client to `client_close` the STB
   refused; abort.
3. Phone starts its HTTP server on **2016** and begins a 1 s `checkStatus` loop.
4. `checkStatus` carries `status=<phone status index>`; reply 4386 carries the
   server status. The app reads it at `argument(0).value(1)`.
5. When the STB reports `server_input` (82) the STB will POST
   `callInputModule` (20481) to `VIME://phone:2016` with the current field's
   `inputType`, `imeOptions`, `text`, `srcStartSelection`, `srcEndSelection`.
   The phone must answer 20482 with `result=1`.
6. Text edits go back as `sendText` (20497) to port 2019 with values
   `sequence`, `srcText`, `srcStartSelection`, `srcEndSelection`.
7. End: phone sends `endInputFromPhone` (20513) with `imeOptions`, or the STB
   sends `endInputFromSTB` (20529) and the phone answers 20530.

The status polling thresholds are: 3 failed checks while in input → the phone
ends input locally; 6 failures → VIME is disabled outright.

**Unknown:** the exact shape of the 4386 reply. The app indexes
`argument(0).value(1)`, so the reply argument carries at least two values and
the status is the second. Dump one exchange to confirm the first value's
meaning (probably the echoed request status).

---

## 6. Screen mirroring

**Observed** (`MirrorUpnpController`, `MultiScreenControlService.setDefaultMirrorParameter`,
`MirrorView`, `libmirror*_jni.so` symbols/strings).

Mirroring is **RTP over UDP to the phone**, not a connection to the STB. The
native library has `HiRtpClient::connect`, `recvfrom`, `RTCP bind`, and the
literal `8888`.

### 6.1 Parameter string

UPnP `SetMirrorParameter` on `MirrorControlServer:1` with
`RemoteID` + `MirrorParameter`:

```
fps=15,resend=0,cip=<phoneIP>,cport=8888,video_play=<0|1>,source=<jpeg|h264>
```

| Field | Meaning |
|---|---|
| `fps` | target frame rate, app uses 15 |
| `resend` | retransmission on/off (0 in the app) |
| `cip` / `cport` | where the STB should send RTP: the phone |
| `video_play` | whether the phone is currently playing video |
| `source` | codec, taken from Hello's `SupportVideo` |

### 6.2 Start / stop

```
StartMirror()      on MirrorControlServer:1   (RemoteID added automatically)
StopMirror()       on MirrorControlServer:1
```

`StartMirror` is retried up to 2× in the app. On the phone side
`MirrorView.startH264Surface(surface, sdk, stbIp)` / `startMirrorSurface(...)`
select the decoder; when `SupportHME != 0` a Huawei ViE engine is used instead
(bidirectional RTP with its own local/remote ports).

### 6.3 What is still unknown

The RTP payload framing (H.264 as-is vs the `HIES` container seen in
`libmirror50_jni.so`: `HI_HIES_Init_Proto`, `HI_HIES_Connect`,
`HI_HIES_read_video_stream`, `HI_HIES_Parse_SPSPPS`), any handshake packet,
and the RTCP/NACK format. That requires disassembling
`lib/arm64-v8a/…` → `res/raw/libhisi.zip` → `libmirror50_jni.so`
(or capturing the UDP flow). For a first client, implement control + input and
treat mirroring as a later phase.

---

## 7. Live TV (DVB-to-IP)

**Observed** (`libdvbtoip.so` strings, `com.alitech.dvbtoip.DVBtoIP`,
`LivePlayActivity`, `GsPvr2SmallActivity`).

- Playback is RTSP, port 554, path built from tuner parameters:

```
rtsp://<stb>:554/?src=1&fe=1&freq=3840&pol=h&msys=dvbs2&mtype=8psk&ro=0.35&plts=on&sr=27500&fec=2&pids=0,16,17,20,257,512,8190,8191,8191,650
```

  (`rtsp://%s:554/record=%s` exists as well, used for PVR playback.)

- Channel/PVR inventory over HTTP 8080:

```
http://<stb>:8080/cgi/get_pvr_list.cgi
http://<stb>:8080/cgi/get_pvr_user_data.cgi
```

- The channel list itself is fetched by the **native** library
  (`DVBtoIP.getChannelList(...)`, `getServerList`, `updateChannelList`) via its
  own UPnP client (`UpnpOpenHttpGet`, `M-SEARCH`, `SOAP`), then handed to the
  player as an RTP port `DVBtoIP.initResourceForPlayer(rtpPort, iface, mode, flags)`.

**Unknown:** the channel-list XML schema. It lives inside
`libdvbtoip.so`; extract with Ghidra or capture one
`getChannelList` exchange.

---

## 8. App list / launch app (HTTP 8867)

**Observed** (`RemoteAppList`). Same XML action format, plain HTTP on 8867.

```
action id=12289 name=getAppList
  argument: value name="reserve" type="Integer" = 0
  responseFlag=yes responseId=12290
```

Reply 12290 carries one `<argument>` per app with four values in this order:

| Index | Value |
|---|---|
| 0 | app name (`String`) |
| 1 | package name (`String`) |
| 2 | index (`Integer`) |
| 3 | PNG icon, 40×40, quality 50 (`byte[]`, Base64) |

```
action id=12305 name=launchAPP
  argument: value name="PackageName" type="String" = <pkg>
  responseFlag=yes responseId=12306
```

There is a second, older app-list path over a raw TCP socket on 8867
(`PushMessageHead`, big-endian `int32` type, then length-prefixed UTF-8) used by
`RemoteMedia.playMedia`. It goes through `HiDeviceInfo.getService("pushserver")`,
a key this build never populates, so **that path looks dead**. Use the HTTP one.

---

## 9. Minimal client sequence

```
1  UDP listen on 25860                → 108-byte record (reverse + XOR 0x5B)
2  TCP 20001: "HANDSHAKE_MOBILE", read 16-byte echo
3  wait 300 ms, send framed <Command request="998"> with <data>/<uuid> (always XML)
4  read the 108-byte record; refuse if connected_full bit is set; keep socket open
   flags byte bit 6 → choose XML (0) or compact JSON (1) for all later requests
5  start a reader thread for 16-byte "GCDH"+len+type+status frames + zlib body
6  send request 26 keepalive every ~10 s
7  keys etc: "Start%07dEnd" + body (XML or compact JSON) on the same socket
8  (mirror) SSDP 1900, reply port 8009 → QueryStateVariable, StartVinput, …
9  (text) SOAP SetVIMEParameter + StartVIMEControlServer, HTTP 2015/2019/2016
10 (mirror video) SetMirrorParameter + StartMirror, RTP to me:8888
```

---

## 10. Capture checklist before you trust this

Run `tcpdump -i any -n 'host <stb-ip>'` (or Wireshark) on a phone that works,
then confirm:

1. The 25860 broadcast cadence and that the record matches §0.5 byte-for-byte.
2. That `HANDSHAKE_MOBILE` + request **998 with a body** is the control login on
   your firmware (it is on `GN-MAMO`) and that the socket stays open afterwards.
3. The request-id catalogue for the features you need (channel list, EPG, keys).
4. `QueryStateVariable` argument names and the URI strings, if you use the
   mirror/VIME layer.
5. The login flags bit 6 on your box (`stb_device.py info` prints `use_json`)
   and a dump of the first `GCDH` reply frame (status/type/body).
6. `Hello`/`Ping` **output** argument names and order.
7. A `sendText` / `callInputModule` exchange: the `<argument number>` values and
   the 4386 reply layout.

---

## 11. Gotchas found in the original code

Useful if your client behaves differently from G-MScreen:

- Everything in §4 is little-endian; the header is *not* big-endian.
- `msgLen` in the header is the **whole datagram**, header included.
- Touch packets always carry 5 slots (60 bytes) and a finger count of 2.
- Right-click is a keyboard BACK event, not a mouse event.
- VIME requests use HTTP/1.0 with `CONNECTION: close` and no `Host` header.
- `endInputFromPhone` and `sendText` go to the **data** port (2019), while
  `enable/check/disable` go to the **control** port (2015). Mixing them up
  silently does nothing.
- The app polls VIME status every second and gives up after 6 failures.
- After login, body format comes from flags byte 84 bit 6: 0 XML, 1 JSON.
  JSON values are strings and must be compact (no spaces); login 998 is XML.
- `GCDH` replies are 16-byte LE headers (`GCDH`, len, type, status) plus an
  optional zlib body. Read them, or status errors stay invisible.
- Send keepalive request `26` every ~10 s; the box drops idle clients.
- Write `Start%07dEnd` + payload as one TCP write; splitting prefix and payload
  with `TCP_NODELAY` can break naive receiver parsers.
