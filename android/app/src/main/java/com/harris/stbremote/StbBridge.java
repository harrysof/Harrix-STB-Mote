package com.harris.stbremote;

import android.content.Context;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.HapticFeedbackConstants;
import android.view.View;
import android.webkit.JavascriptInterface;
import android.webkit.WebView;

import org.json.JSONException;
import org.json.JSONObject;

import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Exposes the STB protocol to the local WebView UI.
 *
 * All socket work happens on a single network thread; callbacks are marshalled
 * back to the WebView's UI thread.
 */
public final class StbBridge {

    private static final String TAG = "StbBridge";

    private final MainActivity activity;
    private final WebView web;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService net = Executors.newSingleThreadExecutor(r -> {
        Thread t = new Thread(r, "stb-net");
        t.setDaemon(true);
        return t;
    });
    private final WifiManager.MulticastLock multicastLock;

    private volatile StbProtocol.Session session;
    private volatile boolean scanning;
    private volatile boolean destroyed;
    private Thread scanThread;

    public StbBridge(MainActivity activity, WebView web) {
        this.activity = activity;
        this.web = web;

        WifiManager wifi = (WifiManager) activity.getApplicationContext()
                .getSystemService(Context.WIFI_SERVICE);
        WifiManager.MulticastLock lock = null;
        try {
            if (wifi != null) {
                lock = wifi.createMulticastLock("stb-scan");
                lock.setReferenceCounted(false);
            }
        } catch (Exception e) {
            Log.w(TAG, "multicast lock unavailable: " + e);
        }
        this.multicastLock = lock;
    }

    // ------------------------------------------------------------- haptics

    @JavascriptInterface
    public void haptic(String kind) {
        final int effect;
        if ("ok".equals(kind) || "power".equals(kind)) {
            effect = HapticFeedbackConstants.VIRTUAL_KEY;
        } else if ("dpad".equals(kind) || "tick".equals(kind)) {
            effect = HapticFeedbackConstants.CLOCK_TICK;
        } else {
            effect = HapticFeedbackConstants.KEYBOARD_TAP;
        }
        main.post(() -> {
            if (destroyed || activity == null) {
                return;
            }
            try {
                View decor = activity.getWindow().getDecorView();
                if (!decor.performHapticFeedback(effect) && web != null) {
                    web.performHapticFeedback(effect);
                }
            } catch (Exception e) {
                Log.w(TAG, "haptic: " + e);
            }
        });
    }

    // ------------------------------------------------------------- discovery

    @JavascriptInterface
    public void scan() {
        if (scanning) {
            return;
        }
        scanning = true;
        acquireMulticastLock();
        scanThread = new Thread(() -> {
            try {
                StbProtocol.discover(6, new StbProtocol.DiscoveryListener() {
                    @Override
                    public void onDevice(StbProtocol.Device device, String sourceIp) {
                        emit("device", deviceJson(device, sourceIp));
                    }

                    @Override
                    public void onDone(int count) {
                        emit("scanDone", json("count", count));
                    }

                    @Override
                    public void onError(String message) {
                        emit("scanError", json("message", message));
                    }
                });
            } finally {
                scanning = false;
                releaseMulticastLock();
            }
        }, "stb-discovery");
        scanThread.setDaemon(true);
        scanThread.start();
    }

    // ------------------------------------------------------------- session

    @JavascriptInterface
    public void connect(String ip) {
        final String address = ip == null ? "" : ip.trim();
        if (address.isEmpty()) {
            emit("error", json("message", "empty IP address"));
            return;
        }
        net.execute(() -> {
            closeSession();
            StbProtocol.Session s = null;
            try {
                s = new StbProtocol.Session(address, Build.MODEL);
                StbProtocol.Device d = s.login();
                session = s;
                JSONObject out = deviceJson(d, address);
                out.put("profile", d.platformId == 30 ? "platform-30" : "standard");
                emit("connected", out);
            } catch (Exception e) {
                if (s != null) {
                    s.close();
                }
                closeSession();
                emit("error", json("message", StbProtocol.messageOf(e)));
            }
        });
    }

    @JavascriptInterface
    public void disconnect() {
        net.execute(() -> {
            closeSession();
            emit("disconnected", json("message", "Disconnected"));
        });
    }

    @JavascriptInterface
    public void key(String name) {
        final String keyName = name == null ? "" : name;
        net.execute(() -> {
            StbProtocol.Session s = session;
            if (s == null) {
                emit("keyError", json("message", "not connected"));
                return;
            }
            Integer code = s.codeFor(keyName);
            if (code == null) {
                emit("keyError", json("message", "unknown key: " + keyName));
                return;
            }
            try {
                if (!s.isAlive()) {
                    throw new java.io.IOException(
                            s.lostReason() == null ? "session closed" : s.lostReason());
                }
                s.key(keyName);
                emit("sent", json("name", keyName, "code", code,
                        "mode", s.usesJson() ? "json" : "xml"));
            } catch (Exception e) {
                s.close();
                closeSession();
                emit("lost", json("message", StbProtocol.messageOf(e)));
            }
        });
    }

    @JavascriptInterface
    public void raw(int request, String body, boolean read) {
        final String payload = body == null ? "" : body;
        net.execute(() -> {
            StbProtocol.Session s = session;
            if (s == null) {
                emit("console", json("text", "! not connected\n\n"));
                return;
            }
            try {
                StbProtocol.Raw result = s.raw(request, payload, read);
                emit("console", json("text", ">> " + result.sent + "\n"));
                if (read) {
                    if (result.reply.length == 0) {
                        emit("console", json("text", "<< (no reply within 1 s)\n\n"));
                    } else {
                        emit("console", json("text", formatReply(result)));
                    }
                }
            } catch (IllegalArgumentException e) {
                emit("console", json("text", "! " + StbProtocol.messageOf(e) + "\n\n"));
            } catch (Exception e) {
                s.close();
                closeSession();
                emit("lost", json("message", StbProtocol.messageOf(e)));
                emit("console", json("text", "! " + StbProtocol.messageOf(e) + "\n\n"));
            }
        });
    }

    public void shutdown() {
        destroyed = true;
        scanning = false;
        if (scanThread != null) {
            scanThread.interrupt();
        }
        closeSession();
        net.shutdownNow();
        releaseMulticastLock();
    }

    // ------------------------------------------------------------- internals

    private void closeSession() {
        StbProtocol.Session s = session;
        session = null;
        if (s != null) {
            s.close();
        }
    }

    private void acquireMulticastLock() {
        try {
            if (multicastLock != null && !multicastLock.isHeld()) {
                multicastLock.acquire();
            }
        } catch (Exception e) {
            Log.w(TAG, "multicast lock: " + e);
        }
    }

    private void releaseMulticastLock() {
        try {
            if (multicastLock != null && multicastLock.isHeld()) {
                multicastLock.release();
            }
        } catch (Exception e) {
            Log.w(TAG, "multicast unlock: " + e);
        }
    }

    private JSONObject deviceJson(StbProtocol.Device d, String sourceIp) {
        JSONObject o = new JSONObject();
        try {
            o.put("ip", sourceIp);
            o.put("recordIp", d.ip);
            o.put("model", d.model);
            o.put("sn", d.sn);
            o.put("platform", d.platformId);
            o.put("sw", d.swVersion);
            o.put("sat", d.sat);
            o.put("sat2ip", d.sat2ip);
            o.put("satFinder", d.satFinder);
            o.put("mode", d.useJson ? "json" : "xml");
        } catch (JSONException ignored) {
        }
        return o;
    }

    private static JSONObject json(Object... pairs) {
        JSONObject o = new JSONObject();
        try {
            for (int i = 0; i + 1 < pairs.length; i += 2) {
                o.put((String) pairs[i], pairs[i + 1]);
            }
        } catch (JSONException ignored) {
        }
        return o;
    }

    private static String statusName(int status) {
        switch (status) {
            case 0:
                return "OK";
            case 1:
                return "failed";
            case 2:
                return "format error";
            case 3:
                return "out of memory";
            case 5:
                return "timeout";
            case 9:
                return "wrong password";
            case 16:
                return "channel is being recorded";
            case 17:
                return "receiver is showing a menu";
            default:
                return "unknown";
        }
    }

    private static String formatReply(StbProtocol.Raw reply) {
        byte[] data = reply.reply;
        StringBuilder hex = new StringBuilder();
        for (byte b : data) {
            hex.append(String.format(Locale.US, "%02x ", b));
        }
        byte[] shownBytes = reply.body.length > 0 ? reply.body : data;
        String shown;
        try {
            shown = new String(shownBytes, java.nio.charset.StandardCharsets.UTF_8)
                    .replaceAll("[\\x00-\\x1f]+", " ").trim();
        } catch (Exception e) {
            shown = "";
        }
        int limit = Math.min(shown.length(), 600);
        if (shown.length() > limit) {
            shown = shown.substring(0, limit) + "...";
        }
        return "<< " + data.length + " bytes  status=" + reply.status
                + " (" + statusName(reply.status) + ")\n"
                + "   hex: " + hex + "\n   txt: " + shown + "\n\n";
    }

    private void emit(String type, JSONObject data) {
        final String js = "window.Native&&window.Native.emit("
                + JSONObject.quote(type) + ","
                + (data == null ? "{}" : data.toString()) + ");";
        main.post(() -> {
            if (destroyed || web == null) {
                return;
            }
            try {
                web.evaluateJavascript(js, null);
            } catch (Exception e) {
                Log.w(TAG, "evaluateJavascript: " + e);
            }
        });
    }
}
