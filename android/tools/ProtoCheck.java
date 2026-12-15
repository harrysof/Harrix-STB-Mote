package com.harris.stbremote;

/**
 * Desktop check for the pure-Java protocol implementation. Not packaged in
 * the APK.
 *
 *   javac --release 17 -d tools/out \
 *       app/src/main/java/com/harris/stbremote/StbProtocol.java tools/ProtoCheck.java
 *   java -cp tools/out com.harris.stbremote.ProtoCheck 192.168.100.6
 */
public final class ProtoCheck {

    public static void main(String[] args) throws Exception {
        String ip = "192.168.100.6";
        boolean scan = true;
        for (String arg : args) {
            if ("--no-scan".equals(arg)) {
                scan = false;
            } else {
                ip = arg;
            }
        }

        if (scan) {
            System.out.println("== discovery (6 s) ==");
            StbProtocol.discover(6, new StbProtocol.DiscoveryListener() {
                @Override
                public void onDevice(StbProtocol.Device device, String sourceIp) {
                    System.out.println("  " + sourceIp + "  " + device);
                }

                @Override
                public void onDone(int count) {
                    System.out.println("  -> " + count + " device(s)");
                }

                @Override
                public void onError(String message) {
                    System.out.println("  ! " + message);
                }
            });
        }

        System.out.println("== login " + ip + ":20001 ==");
        try (StbProtocol.Session session = new StbProtocol.Session(ip, "ProtoCheck")) {
            StbProtocol.Device device = session.login();
            System.out.println("  " + device);
            System.out.println("  keymap: " + (device.platformId == 30 ? "platform-30" : "standard")
                    + " (" + StbProtocol.keysFor(device.platformId).size() + " keys)"
                    + ", mode: " + (device.useJson ? "JSON" : "XML"));

            // Key value 0 is not in the app's map, so it should be ignored by
            // the box. Sending it exercises the negotiated body format.
            session.sendKeyCode(0);
            Thread.sleep(400L);
            session.sendKeyCode(0);
            Thread.sleep(400L);
            System.out.println("  control frame path: OK (socket accepted two frames, "
                    + (device.useJson ? "JSON" : "XML") + ")");
        }
    }
}
