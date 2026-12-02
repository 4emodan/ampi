package app.ampi.companion;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.util.Base64;
import android.util.Log;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;
import java.net.Socket;
import java.security.GeneralSecurityException;
import java.util.ArrayDeque;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * A check to solve (docs/COMPANION.md): a page on Ampi's phone (or its server's browser) stopped at a bot check, which only
 * the owner solves. A second connection to the gateway: pictures of that screen come in, the owner's touches go out, and
 * StreamActivity shows it. Ampi never solves a check; this phone only shows one and sends back what the owner does.
 */
final class StreamSession implements Runnable {
    static final long LIFE = 250_000;
    private static final long SETUP = 20_000;
    private static final int MAX_PICTURE = 2 * 1024 * 1024, MAX_HELLO = 4096, PER_HOUR = 10;
    private static final String TAG = "stream";
    private static final Handler main = new Handler(Looper.getMainLooper());
    private static final ArrayDeque<Long> opened = new ArrayDeque<>();
    private static StreamSession current;

    /** What StreamActivity shows; called on the main thread. */
    interface Screen {
        void picture(Bitmap b, int w, int h);

        void note(String text);

        void ended(String why);
    }

    final String site, source;
    final long until;  // elapsedRealtime
    private final Context c;
    private final Config cfg;
    private final String ch;
    private final PowerManager.WakeLock lock;
    private final Socket raw = new Socket();
    private final ExecutorService out = Executors.newSingleThreadExecutor();
    private volatile Conn conn;
    private volatile String title = "";
    private volatile Bitmap last;
    private volatile int lastW, lastH;
    private volatile String endedWhy;
    private Screen screen;  // main thread only

    private StreamSession(Context c, Config cfg, String ch, String site, String source) {
        this.c = c.getApplicationContext();
        this.cfg = cfg;
        this.ch = ch;
        this.site = site;
        this.source = source;
        until = SystemClock.elapsedRealtime() + LIFE;
        lock = c.getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "ampi:stream");
        lock.setReferenceCounted(false);
    }

    /** The gateway asked for a channel (it has one at a time: an older one here is over). */
    static synchronized void open(Context c, Config cfg, String ch, String site, String source) {
        if (!ch.matches("[0-9a-f]{32}") || !Hosts.valid(site)) return;
        long now = SystemClock.elapsedRealtime();
        while (!opened.isEmpty() && opened.peekFirst() <= now - 3600_000L) opened.removeFirst();
        if (opened.size() >= PER_HOUR) return;
        opened.addLast(now);
        if (current != null) current.close();
        StreamSession s = new StreamSession(c, cfg, ch, site, source.equals("headless") ? "headless" : "phone");
        current = s;
        try {
            s.lock.acquire(SETUP);
            new Thread(s, "ampi-stream").start();
        } catch (Throwable e) {
            current = null;
            Log.e("Ampi", "stream", e);
            if (s.lock.isHeld()) s.lock.release();
        }
    }

    static synchronized StreamSession current() {
        return current;
    }

    static synchronized void closeCurrent() {
        if (current != null) current.close();
    }

    String title() {
        return title;
    }

    /** StreamActivity is showing it (null: not any more). */
    void attach(Screen s) {
        screen = s;
        if (s != null) {
            if (last != null) s.picture(last, lastW, lastH);
            if (endedWhy != null) s.ended(endedWhy);
        }
        send(new JSONObject(), s != null ? "watching" : "away");
    }

    void down(int x, int y) {
        try {
            send(new JSONObject().put("x", x).put("y", y), "down");
        } catch (JSONException e) {
            // Not with numbers.
        }
    }

    void move(org.json.JSONArray points) {
        try {
            send(new JSONObject().put("p", points), "move");
        } catch (JSONException e) {
            // Not with an array.
        }
    }

    void up() {
        send(new JSONObject(), "up");
    }

    /** done or give_up: the owner's answer, then the channel ends. */
    void finish(String how) {
        send(new JSONObject(), how);
        out.execute(() -> main.postDelayed(this::close, 1500));
    }

    private void send(JSONObject o, String t) {
        if (endedWhy != null) return;
        try {
            o.put("t", t);
        } catch (JSONException e) {
            return;
        }
        String text = o.toString();
        try {
            out.execute(() -> {
                Conn s = conn;
                if (s == null) return;
                try {
                    Frames.write(s.out, text);
                } catch (IOException e) {
                    close();
                }
            });
        } catch (RuntimeException e) {
            // Shut down: it is over.
        }
    }

    void close() {
        try {
            new Thread(() -> {
                try {
                    raw.close();
                    Conn s = conn;
                    if (s != null) s.close();
                } catch (IOException e) {
                    // Closed either way.
                }
            }, "ampi-close").start();
        } catch (Throwable e) {
            Log.e("Ampi", "close", e);
        }
    }

    @Override
    public void run() {
        Runnable end = this::close;
        main.postDelayed(end, SETUP);
        String why = "lost";
        try {
            Conn s = Link.connect(cfg, raw);
            conn = s;
            s.setSoTimeout((int) SETUP);
            Link.welcome(s);
            Frames.write(s.out, new JSONObject().put("t", "stream").put("ch", ch).toString());
            String first = Frames.read(s.in, MAX_HELLO);
            if (first == null) return;
            JSONObject hello = new JSONObject(first);
            if (!hello.optString("t").equals("hello") || !hello.optString("site").equals(site)) throw new IOException("not a check");
            title = Texts.line(hello.optString("title"), 80);
            long left = until - SystemClock.elapsedRealtime();
            lock.acquire(left);
            main.removeCallbacks(end);
            main.postDelayed(end, left);
            s.setSoTimeout((int) left);
            send(new JSONObject(), "away");  // pictures only while the owner looks
            notifyOwner();
            while (true) {
                String f = Frames.read(s.in, MAX_PICTURE);
                if (f == null) break;
                JSONObject m = new JSONObject(f);
                switch (m.optString("t")) {
                    case "frame" -> picture(m);
                    case "note" -> {
                        String text = Texts.line(m.optString("text"), 120);
                        main.post(() -> {
                            if (screen != null) screen.note(text);
                        });
                    }
                    case "end" -> {
                        String w = m.optString("why");
                        why = w.matches("[a-z_]{1,20}") ? w : "lost";
                    }
                    default -> { }
                }
            }
        } catch (IOException | GeneralSecurityException | JSONException e) {
            Log.i("Ampi", "stream: " + e);
        } catch (Throwable e) {  // a broken message must not end the app (an alarm may be ringing)
            Log.e("Ampi", "stream", e);
        } finally {
            main.removeCallbacks(end);
            close();
            out.shutdown();
            String said = why;
            endedWhy = said;
            c.getSystemService(NotificationManager.class).cancel(TAG, 1);
            main.post(() -> {
                if (screen != null) screen.ended(said);
            });
            synchronized (StreamSession.class) {
                if (current == this) current = null;
            }
            if (lock.isHeld()) lock.release();
        }
    }

    private void picture(JSONObject m) {
        int w = m.optInt("w"), h = m.optInt("h");
        if (w < 100 || h < 100 || w > 10000 || h > 10000) return;
        byte[] jpg;
        try {
            jpg = Base64.decode(m.optString("jpg"), Base64.DEFAULT);
        } catch (IllegalArgumentException e) {
            return;
        }
        BitmapFactory.Options o = new BitmapFactory.Options();
        o.inJustDecodeBounds = true;
        BitmapFactory.decodeByteArray(jpg, 0, jpg.length, o);
        if (o.outWidth <= 0 || o.outHeight <= 0 || o.outWidth > 2000 || o.outHeight > 4000) return;
        Bitmap b = BitmapFactory.decodeByteArray(jpg, 0, jpg.length);
        if (b == null) return;
        last = b;
        lastW = w;
        lastH = h;
        main.post(() -> {
            if (screen != null) screen.picture(b, w, h);
        });
    }

    private void notifyOwner() {
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        Intent page = new Intent(c, StreamActivity.class);
        String who = source.equals("headless") ? "Ampi's browser" : "Ampi's phone";
        Notification.Builder b = new Notification.Builder(c, App.HELP).setSmallIcon(R.drawable.ic_ampi)
                .setContentTitle("A check to solve on " + site)
                .setContentText(who + " is stopped at a bot check. Tap to solve it here; Ampi never does.")
                .setAutoCancel(true).setLocalOnly(true).setTimeoutAfter(until - SystemClock.elapsedRealtime())
                .setVisibility(Notification.VISIBILITY_PRIVATE).setCategory(Notification.CATEGORY_CALL)
                .setAllowSystemGeneratedContextualActions(false)
                .setContentIntent(PendingIntent.getActivity(c, 7, page, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT));
        nm.notify(TAG, 1, b.build());
    }
}
