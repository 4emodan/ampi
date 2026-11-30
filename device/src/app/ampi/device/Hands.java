package app.ampi.device;

import android.accessibilityservice.AccessibilityService;
import android.net.Credentials;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.util.Log;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import org.json.JSONException;
import org.json.JSONObject;

/** The accessibility service, and the socket the main Ampi reaches it on: an abstract local socket that only adb (the
 * USB cable) can reach. One request at a time: one JSON line in, one JSON line out. */
public final class Hands extends AccessibilityService {
    static final String SOCKET = "ampi-device";
    private static final int MAX_LINE = 64 * 1024;
    private static final int SHELL = 2000;  // adbd: `adb forward ... localabstract:ampi-device`
    private volatile boolean running;
    private LocalServerSocket server;
    private Abilities abilities;

    @Override
    protected void onServiceConnected() {
        abilities = new Abilities(this);
        try {
            Admin.setUp(this);
        } catch (SecurityException e) {
            // Right after an update Android may not have the administrator back yet; Admin.onEnabled does it then.
            Log.w("AmpiDevice", "administrator not ready: " + e.getMessage());
        }
        Switch.show(this);
        running = true;
        Thread t = new Thread(this::serve, "ampi-device");
        t.setDaemon(true);
        t.start();
    }

    private void serve() {
        try {
            server = new LocalServerSocket(SOCKET);
        } catch (IOException e) {
            Log.e("AmpiDevice", "no socket", e);
            return;
        }
        while (running) {
            try (LocalSocket s = server.accept()) {
                Credentials who = s.getPeerCredentials();
                // Only adb (shell, or root on a test build): no app on the phone can reach Ampi's hands.
                if (who.getUid() != SHELL && who.getUid() != 0) continue;
                s.setSoTimeout(10_000);
                String line = readLine(s.getInputStream());
                JSONObject reply;
                try {
                    reply = abilities.handle(new JSONObject(line));
                } catch (JSONException e) {
                    reply = Abilities.refused("bad_request");
                }
                OutputStream out = s.getOutputStream();
                out.write((reply.toString() + "\n").getBytes(StandardCharsets.UTF_8));
                out.flush();
            } catch (IOException | RuntimeException e) {
                if (running) Log.w("AmpiDevice", "request failed: " + e.getClass().getSimpleName());
            }
        }
    }

    private static String readLine(InputStream in) throws IOException {
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        int c;
        while ((c = in.read()) != -1 && c != '\n') {
            if (b.size() >= MAX_LINE) throw new IOException("too long");
            b.write(c);
        }
        return b.toString(StandardCharsets.UTF_8);
    }

    @Override
    public void onAccessibilityEvent(android.view.accessibility.AccessibilityEvent e) {}

    @Override
    public void onInterrupt() {}

    @Override
    public void onDestroy() {
        running = false;
        try {
            if (server != null) server.close();
        } catch (IOException ignored) {
        }
        super.onDestroy();
    }
}
