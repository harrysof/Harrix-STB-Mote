package com.harris.stbremote;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;
import java.util.zip.Inflater;

/**
 * Wire protocol for G-MScreen-compatible set-top boxes.
 *
 * discovery : UDP broadcast 25860, 108-byte record, reverse + XOR 0x5B
 * login     : TCP 20001, "HANDSHAKE_MOBILE", then request 998 (always XML)
 * format    : login record flags bit 6 selects the body format for all later
 *             requests: 0 = XML, 1 = compact JSON (all values strings)
 * commands  : "Start" + %07d byte length + "End" + body
 * replies   : 16-byte LE header "GCDH" + length + type + status, then a
 *             zlib-compressed body when length > 0
 * keepalive : request 26 every ~10 s; receivers drop idle clients
 *
 * This file is pure Java on purpose: the same class is used by the Android app
 * and by the desktop protocol checker in android/tools.
 */
public final class StbProtocol {

    public static final int DISCOVERY_PORT = 25860;
    public static final int LOGIN_PORT = 20001;
    public static final int RECORD_LEN = 108;
    public static final int CMD_KEEPALIVE = 26;
    public static final int CMD_LOGIN = 998;
    public static final int CMD_KEY = 1040;

    public static final String MAGIC = "39WwijOog54a";
    public static final String HANDSHAKE = "HANDSHAKE_MOBILE";
    public static final String XML_DECL =
            "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>";

    private static final int XOR_KEY = 0x5B;
    private static final byte[] GCDH = {'G', 'C', 'D', 'H'};
    private static final int GCDH_HEADER = 16;
    private static final long KEEPALIVE_MS = 10_000L;
    private static final int MAX_BODY = 8 * 1024 * 1024;

    private StbProtocol() {
    }

    public interface DiscoveryListener {
        void onDevice(Device device, String sourceIp);

        void onDone(int count);

        void onError(String message);
    }

    // ------------------------------------------------------------------ device

    public static final class Device {
        public final byte[] raw;
        public final String model;
        public final String sn;
        public final String ip;
        public final int platformId;
        public final int swVersion;
        public final int customerId;
        public final int modelId;
        public final int swSubVersion;
        public final boolean connectedFull;
        public final boolean useJson;
        public final boolean sat;
        public final boolean sat2ip;
        public final boolean satFinder;
        public final boolean dlna;
        public final boolean ott;

        public Device(byte[] wire) {
            byte[] b = deobfuscate(wire);
            if (b.length != RECORD_LEN) {
                throw new IllegalArgumentException("record length " + b.length);
            }
            if (!MAGIC.equals(new String(b, 0, 12, StandardCharsets.US_ASCII))) {
                throw new IllegalArgumentException("bad device magic");
            }
            raw = b;

            int first = ((b[12] & 255) << 16) | ((b[13] & 255) << 8) | (b[14] & 255);
            int second = ((b[15] & 255) << 16) | ((b[16] & 255) << 8) | (b[17] & 255);
            sn = String.format(Locale.US, "%06d%06d", first, second);

            int end = 20;
            while (end < 52 && b[end] != 0) {
                end++;
            }
            model = new String(b, 20, end - 20, StandardCharsets.UTF_8).trim();

            ip = (b[71] & 255) + "." + (b[70] & 255) + "."
                    + (b[69] & 255) + "." + (b[68] & 255);
            platformId = b[72] & 255;
            swVersion = ((b[73] & 255) << 8) | (b[74] & 255);
            customerId = b[75] & 255;
            modelId = b[76] & 255;
            swSubVersion = (b[80] & 255) | ((b[81] & 255) << 8)
                    | ((b[82] & 255) << 16) | ((b[83] & 255) << 24);

            int flags = b[84] & 255;
            int flags2 = b[85] & 255;
            connectedFull = (flags & 1) == 1;
            // bit 6 = data format (1 JSON), bit 7 = spectrum analyser.
            useJson = (flags & 0x40) != 0;
            sat = ((flags >> 2) & 1) == 1;
            sat2ip = ((flags >> 3) & 1) == 1;
            satFinder = (flags2 & 1) == 1;
            dlna = ((flags2 >> 1) & 1) == 1;
            ott = ((flags2 >> 2) & 1) == 1;
        }

        @Override
        public String toString() {
            return model + " " + sn + " @ " + ip + " (platform=" + platformId
                    + " sw=" + swVersion + " fmt=" + (useJson ? "json" : "xml") + ")";
        }
    }

    /** Reverse the buffer and XOR every byte with 0x5B (self-inverse). */
    public static byte[] deobfuscate(byte[] raw) {
        byte[] out = new byte[raw.length];
        for (int i = 0; i < raw.length; i++) {
            out[i] = (byte) (raw[raw.length - 1 - i] ^ XOR_KEY);
        }
        return out;
    }

    // --------------------------------------------------------------- discovery

    /** Blocking scan. Run it on a background thread. */
    public static void discover(int seconds, DiscoveryListener listener) {
        DatagramSocket socket = null;
        try {
            socket = new DatagramSocket(null);
            socket.setReuseAddress(true);
            socket.bind(new InetSocketAddress(InetAddress.getByName("0.0.0.0"),
                    DISCOVERY_PORT));
            socket.setSoTimeout(500);

            Map<String, Device> found = new LinkedHashMap<>();
            long deadline = System.currentTimeMillis() + seconds * 1000L;
            byte[] buffer = new byte[2048];

            while (System.currentTimeMillis() < deadline) {
                DatagramPacket packet = new DatagramPacket(buffer, buffer.length);
                try {
                    socket.receive(packet);
                } catch (SocketTimeoutException ignored) {
                    continue;
                }
                if (packet.getLength() != RECORD_LEN) {
                    continue;
                }
                byte[] wire = Arrays.copyOf(packet.getData(), packet.getLength());
                try {
                    Device device = new Device(wire);
                    String source = packet.getAddress().getHostAddress();
                    if (!found.containsKey(source)) {
                        found.put(source, device);
                        listener.onDevice(device, source);
                    }
                } catch (IllegalArgumentException ignored) {
                    // not a device record
                }
            }
            listener.onDone(found.size());
        } catch (Exception e) {
            listener.onError(messageOf(e));
        } finally {
            if (socket != null) {
                socket.close();
            }
        }
    }

    // ------------------------------------------------------------------- keys

    private static final Map<String, Integer> STANDARD_KEYS = map(
            "power", 42, "menu", 6, "back", 7,
            "red", 8, "green", 9, "yellow", 10, "blue", 11,
            "up", 1, "down", 2, "left", 3, "right", 4, "ok", 5,
            "home", 82, "mute", 23,
            "0", 12, "1", 13, "2", 14, "3", 15, "4", 16,
            "5", 17, "6", 18, "7", 19, "8", 20, "9", 21,
            "recall", 29, "tvradio", 22,
            "pageup", 37, "pagedown", 38,
            "volup", 35, "voldown", 36,
            "epg", 32, "txt", 34, "sub", 31, "usb", 43,
            "record", 58, "play", 61, "stop", 62, "pause", 63,
            "prev", 64, "next", 65, "rew", 59, "ff", 60
    );

    private static final Map<String, Integer> P30_KEYS = map(
            "power", 44, "menu", 20, "back", 21,
            "red", 16, "green", 17, "yellow", 18, "blue", 19,
            "up", 24, "down", 25, "left", 22, "right", 23, "ok", 27,
            "home", 82, "mute", 12,
            "0", 10, "1", 1, "2", 2, "3", 3, "4", 4,
            "5", 5, "6", 6, "7", 7, "8", 8, "9", 9,
            "recall", 58, "tvradio", 11,
            "pageup", 34, "pagedown", 35,
            "volup", 56, "voldown", 57,
            "epg", 29, "txt", 30, "sub", 28, "usb", 46,
            "record", 43, "play", 38, "stop", 39, "pause", 42,
            "prev", 40, "next", 41, "rew", 36, "ff", 37
    );

    public static Map<String, Integer> keysFor(int platformId) {
        return platformId == 30 ? P30_KEYS : STANDARD_KEYS;
    }

    private static Map<String, Integer> map(Object... pairs) {
        Map<String, Integer> out = new LinkedHashMap<>();
        for (int i = 0; i < pairs.length; i += 2) {
            out.put((String) pairs[i], (Integer) pairs[i + 1]);
        }
        return Collections.unmodifiableMap(out);
    }

    // ---------------------------------------------------------------- session

    public static final class Raw {
        public final String sent;
        /** Raw GCDH frame bytes (header + optional compressed body), may be empty. */
        public final byte[] reply;
        public final int status;
        public final int type;
        /** Decompressed reply body, may be empty. */
        public final byte[] body;

        Raw(String sent, byte[] reply, int status, int type, byte[] body) {
            this.sent = sent;
            this.reply = reply;
            this.status = status;
            this.type = type;
            this.body = body;
        }
    }

    private static final class Reply {
        final int status;
        final byte[] wire;
        final byte[] body;

        Reply(int status, byte[] wire, byte[] body) {
            this.status = status;
            this.wire = wire;
            this.body = body;
        }
    }

    public static final class Session implements AutoCloseable {
        private final Socket socket;
        private final InputStream in;
        private final OutputStream out;
        private final String model;
        private final String uuid;

        private final Object sendLock = new Object();
        private final Object replyLock = new Object();
        private final Map<Integer, ArrayDeque<Reply>> replies = new HashMap<>();
        private final Map<Integer, Integer> replyCounts = new HashMap<>();
        private final Map<Integer, Reply> lastReplies = new HashMap<>();

        private Device device;
        private Map<String, Integer> keys = keysFor(0);
        private volatile boolean useJson;
        private volatile boolean closed;
        private volatile boolean alive = true;
        private volatile String lostReason;
        private Thread readerThread;
        private Thread keepaliveThread;

        public Session(String ip, String model) throws IOException {
            this.model = model == null || model.isEmpty() ? "Android" : model;
            this.uuid = UUID.randomUUID() + "-" + UUID.randomUUID();
            this.socket = new Socket();
            this.socket.connect(new InetSocketAddress(ip, LOGIN_PORT), 5000);
            this.socket.setSoTimeout(5000);
            this.socket.setTcpNoDelay(true);
            this.in = socket.getInputStream();
            this.out = socket.getOutputStream();
        }

        public Device login() throws IOException, InterruptedException {
            sendRaw(HANDSHAKE.getBytes(StandardCharsets.US_ASCII));
            byte[] echo = readExact(HANDSHAKE.length());
            if (!HANDSHAKE.equals(new String(echo, StandardCharsets.US_ASCII).trim())) {
                throw new IOException("bad handshake echo");
            }
            Thread.sleep(300L);

            // Login request 998 is always XML; the body format is only known
            // after the 108-byte record comes back.
            useJson = false;
            command(CMD_LOGIN, "<data>" + escapeXml(model) + "</data>"
                    + "<uuid>" + escapeXml(uuid) + "</uuid>");
            byte[] record = readExact(RECORD_LEN);
            device = new Device(record);
            if (device.connectedFull) {
                close();
                throw new IOException("STB reports no free client slot (connected_full is set)");
            }
            useJson = device.useJson;
            keys = keysFor(device.platformId);
            socket.setSoTimeout(1000);
            startBackground();
            return device;
        }

        private void startBackground() {
            readerThread = new Thread(this::readerLoop, "stb-reader");
            readerThread.setDaemon(true);
            readerThread.start();
            keepaliveThread = new Thread(this::keepaliveLoop, "stb-keepalive");
            keepaliveThread.setDaemon(true);
            keepaliveThread.start();
        }

        public Device getDevice() {
            return device;
        }

        public boolean usesJson() {
            return useJson;
        }

        public Integer codeFor(String name) {
            return keys.get(name);
        }

        public void key(String name) throws IOException {
            Integer code = keys.get(name);
            if (code == null) {
                throw new IllegalArgumentException("unknown key: " + name);
            }
            sendKeyCode(code);
        }

        public void sendKeyCode(int code) throws IOException {
            if (useJson) {
                sendPayload(("{\"request\":\"" + CMD_KEY + "\",\"array\":[{\"KeyValue\":\""
                        + code + "\"}]}").getBytes(StandardCharsets.UTF_8));
            } else {
                command(CMD_KEY, "<KeyValue>" + code + "</KeyValue>");
            }
        }

        private static byte[] xmlPayload(int request, String body) {
            String xml;
            if (body == null || body.isEmpty()) {
                xml = XML_DECL + "<Command request=\"" + request + "\" />";
            } else {
                xml = XML_DECL + "<Command request=\"" + request + "\">"
                        + body + "</Command>";
            }
            return xml.getBytes(StandardCharsets.UTF_8);
        }

        private static byte[] jsonPayload(int request) {
            return ("{\"request\":\"" + request + "\"}")
                    .getBytes(StandardCharsets.UTF_8);
        }

        /** Send a request. In JSON mode only an empty body is allowed here. */
        public void command(int request, String body) throws IOException {
            if (useJson) {
                if (body != null && !body.isEmpty()) {
                    throw new IOException("XML body passed in JSON mode");
                }
                sendPayload(jsonPayload(request));
            } else {
                sendPayload(xmlPayload(request, body));
            }
        }

        public Raw raw(int request, String body, boolean read) throws IOException {
            byte[] payload;
            if (useJson) {
                payload = jsonConsolePayload(request, body);
            } else {
                payload = xmlPayload(request, body == null ? "" : body.trim());
            }
            String sent = new String(payload, StandardCharsets.UTF_8);
            int before = replyCount(request);
            sendPayload(payload);

            Reply reply = null;
            if (read) {
                reply = waitReply(request, before, 1000L);
            }
            if (reply == null) {
                return new Raw(sent, new byte[0], -1, -1, new byte[0]);
            }
            return new Raw(sent, reply.wire, reply.status, request, reply.body);
        }

        private static byte[] jsonConsolePayload(int request, String body) throws IOException {
            String text = body == null ? "" : body.trim();
            String json;
            if (text.isEmpty()) {
                json = "{\"request\":\"" + request + "\"}";
            } else if (text.startsWith("{")) {
                if (!text.endsWith("}")) {
                    throw new IllegalArgumentException("unterminated JSON object");
                }
                if (text.contains("\"request\"")) {
                    json = text;
                } else {
                    String rest = text.substring(1).trim();
                    json = "{\"request\":\"" + request + "\""
                            + (rest.equals("}") ? "}" : "," + rest);
                }
            } else {
                if (text.startsWith("<") || !text.contains(":")) {
                    throw new IllegalArgumentException(
                            "JSON mode: use JSON fields like \"array\":[{\"KeyValue\":\"5\"}] "
                                    + "or a full JSON object");
                }
                json = "{\"request\":\"" + request + "\"," + text + "}";
            }
            // The receiver silently rejects spaced JSON: strip whitespace outside strings.
            return compactJson(json).getBytes(StandardCharsets.UTF_8);
        }

        private static String compactJson(String text) {
            StringBuilder out = new StringBuilder(text.length());
            boolean inString = false;
            boolean escaped = false;
            for (int i = 0; i < text.length(); i++) {
                char c = text.charAt(i);
                if (inString) {
                    out.append(c);
                    if (escaped) {
                        escaped = false;
                    } else if (c == '\\') {
                        escaped = true;
                    } else if (c == '"') {
                        inString = false;
                    }
                } else if (c == '"') {
                    inString = true;
                    out.append(c);
                } else if (!Character.isWhitespace(c)) {
                    out.append(c);
                }
            }
            return out.toString();
        }

        public boolean isClosed() {
            return socket.isClosed();
        }

        public boolean isAlive() {
            return alive && !closed && !socket.isClosed();
        }

        public String lostReason() {
            return lostReason;
        }

        @Override
        public void close() {
            closed = true;
            alive = false;
            if (keepaliveThread != null) {
                keepaliveThread.interrupt();
            }
            try {
                socket.close();
            } catch (IOException ignored) {
            }
            synchronized (replyLock) {
                replyLock.notifyAll();
            }
        }

        private void sendRaw(byte[] data) throws IOException {
            synchronized (sendLock) {
                if (closed || !alive) {
                    throw new IOException(lostReason != null ? lostReason : "session is closed");
                }
                try {
                    out.write(data);
                    out.flush();
                } catch (IOException e) {
                    markLost("send failed: " + messageOf(e));
                    throw e;
                }
            }
        }

        private void sendPayload(byte[] payload) throws IOException {
            byte[] prefix = ("Start" + String.format(Locale.US, "%07d", payload.length)
                    + "End").getBytes(StandardCharsets.US_ASCII);
            // One write, like a2.c in the original app. Two writes with
            // TCP_NODELAY can arrive as separate segments and break simple
            // receiver parsers that expect the frame in one read.
            byte[] packet = new byte[prefix.length + payload.length];
            System.arraycopy(prefix, 0, packet, 0, prefix.length);
            System.arraycopy(payload, 0, packet, prefix.length, payload.length);
            sendRaw(packet);
        }

        private byte[] readExact(int count) throws IOException {
            byte[] buffer = new byte[count];
            int offset = 0;
            while (offset < count) {
                int n = in.read(buffer, offset, count - offset);
                if (n < 0) {
                    throw new IOException("connection closed by STB");
                }
                offset += n;
            }
            return buffer;
        }

        private void readerLoop() {
            byte[] header = new byte[GCDH_HEADER];
            try {
                while (!closed) {
                    fill(header, 0, GCDH_HEADER);
                    if (!(header[0] == GCDH[0] && header[1] == GCDH[1]
                            && header[2] == GCDH[2] && header[3] == GCDH[3])) {
                        throw new IOException("bad reply header");
                    }
                    long length = u32le(header, 4);
                    int type = (int) u32le(header, 8);
                    int status = (int) u32le(header, 12);
                    if (length > MAX_BODY) {
                        throw new IOException("reply too large: " + length);
                    }
                    byte[] bodyRaw = new byte[(int) length];
                    if (length > 0) {
                        fill(bodyRaw, 0, (int) length);
                    }
                    byte[] wire = new byte[GCDH_HEADER + (int) length];
                    System.arraycopy(header, 0, wire, 0, GCDH_HEADER);
                    System.arraycopy(bodyRaw, 0, wire, GCDH_HEADER, (int) length);
                    byte[] body = length > 0 ? inflate(bodyRaw) : new byte[0];
                    storeReply(type, status, wire, body);
                }
            } catch (IOException e) {
                if (!closed) {
                    markLost("connection lost: " + messageOf(e));
                }
            }
        }

        private void keepaliveLoop() {
            try {
                while (!closed) {
                    Thread.sleep(KEEPALIVE_MS);
                    if (closed) {
                        break;
                    }
                    command(CMD_KEEPALIVE, "");
                }
            } catch (InterruptedException ignored) {
                // closing
            } catch (Exception e) {
                if (!closed) {
                    markLost("keepalive failed: " + messageOf(e));
                }
            }
        }

        private void markLost(String reason) {
            synchronized (replyLock) {
                if (closed || !alive) {
                    return;
                }
                alive = false;
                closed = true;
                lostReason = reason;
                replyLock.notifyAll();
            }
            try {
                socket.close();
            } catch (IOException ignored) {
            }
        }

        private void storeReply(int type, int status, byte[] wire, byte[] body) {
            synchronized (replyLock) {
                Reply r = new Reply(status, wire, body);
                replies.computeIfAbsent(type, k -> new ArrayDeque<>()).add(r);
                lastReplies.put(type, r);
                replyCounts.put(type, replyCounts.getOrDefault(type, 0) + 1);
                replyLock.notifyAll();
            }
        }

        private int replyCount(int type) {
            synchronized (replyLock) {
                return replyCounts.getOrDefault(type, 0);
            }
        }

        private Reply waitReply(int type, int before, long timeoutMs) {
            long deadline = System.currentTimeMillis() + timeoutMs;
            synchronized (replyLock) {
                while (replyCounts.getOrDefault(type, 0) <= before) {
                    long remaining = deadline - System.currentTimeMillis();
                    if (remaining <= 0 || closed || !alive) {
                        return null;
                    }
                    try {
                        replyLock.wait(remaining);
                    } catch (InterruptedException e) {
                        Thread.currentThread().interrupt();
                        return null;
                    }
                }
                return lastReplies.get(type);
            }
        }

        /**
         * Fill buf[off..off+len) while tolerating the 1 s socket timeout used
         * by the reader loop. Returns early on close/EOF via IOException.
         */
        private void fill(byte[] buf, int off, int len) throws IOException {
            int done = 0;
            while (done < len && !closed) {
                try {
                    int n = in.read(buf, off + done, len - done);
                    if (n < 0) {
                        throw new IOException("connection closed by STB");
                    }
                    done += n;
                } catch (SocketTimeoutException ignored) {
                    // keep waiting; socket timeout lets close() be noticed
                }
            }
            if (done < len) {
                throw new IOException("connection closed");
            }
        }

        private static long u32le(byte[] b, int off) {
            return (b[off] & 0xFFL) | ((b[off + 1] & 0xFFL) << 8)
                    | ((b[off + 2] & 0xFFL) << 16) | ((b[off + 3] & 0xFFL) << 24);
        }

        private static byte[] inflate(byte[] data) {
            Inflater inflater = new Inflater();
            try {
                inflater.setInput(data);
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                byte[] buf = new byte[4096];
                while (!inflater.finished()) {
                    int n = inflater.inflate(buf);
                    if (n == 0) {
                        if (inflater.needsInput() || inflater.needsDictionary()) {
                            break;
                        }
                    } else {
                        out.write(buf, 0, n);
                    }
                }
                return out.toByteArray();
            } catch (Exception e) {
                return data;
            } finally {
                inflater.end();
            }
        }
    }

    // ------------------------------------------------------------------ utils

    public static String escapeXml(String value) {
        return value.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace("\"", "&quot;")
                .replace("'", "&apos;");
    }

    public static String messageOf(Throwable e) {
        String message = e.getMessage();
        return message == null || message.isEmpty() ? e.toString() : message;
    }
}
