package app.ampi.companion;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.os.SystemClock;
import android.util.Log;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.Socket;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.HexFormat;

/**
 * App updates (docs/COMPANION.md): the server says a newer app is there; this fetches it on a connection of its own, checks
 * it is this app, newer, and signed with the same key, and shows a notification. Installing takes the owner's tap (and
 * Android's own prompt): the server can offer a file, never make the phone take one.
 */
final class Updater implements Runnable {
    static final String FILE = "update.apk";
    private static final int MAX = 64 * 1024 * 1024;
    private static final long TIMEOUT = 120_000, AGAIN = 30 * 60_000;
    private static final String TAG = "update";
    private static boolean running;
    private static long lastTry;
    private static int lastCode;

    private final Context c;
    private final Config cfg;
    private final int code;
    private final String name, sha;
    private final long size;

    private Updater(Context c, Config cfg, int code, String name, long size, String sha) {
        this.c = c.getApplicationContext();
        this.cfg = cfg;
        this.code = code;
        this.name = name;
        this.size = size;
        this.sha = sha;
    }

    static long ownCode(Context c) {
        try {
            return c.getPackageManager().getPackageInfo(c.getPackageName(), 0).getLongVersionCode();
        } catch (PackageManager.NameNotFoundException e) {
            return Long.MAX_VALUE;
        }
    }

    static File file(Context c) {
        return new File(c.getNoBackupFilesDir(), FILE);
    }

    /** {"t":"update","code","name","size","sha256"} from the server. */
    static synchronized void offered(Context c, Config cfg, JSONObject m) {
        int code = m.optInt("code");
        String name = Texts.line(m.optString("name"), 20), sha = m.optString("sha256");
        long size = m.optLong("size");
        if (code <= ownCode(c) || name.isEmpty() || !sha.matches("[0-9a-f]{64}") || size <= 0 || size > MAX) return;
        long now = SystemClock.elapsedRealtime();
        if (running || (code == lastCode && now - lastTry < AGAIN && lastTry != 0)) return;
        File have = file(c);
        if (have.length() == size && sha.equals(hash(have))) {  // fetched before: only the notice again
            show(c, name);
            return;
        }
        running = true;
        lastTry = now;
        lastCode = code;
        new Thread(new Updater(c, cfg, code, name, size, sha), "ampi-update").start();
    }

    @Override
    public void run() {
        File part = new File(c.getNoBackupFilesDir(), FILE + ".part");
        try (Socket raw = new Socket()) {
            Conn s = Link.connect(cfg, raw);
            try {
                s.setSoTimeout((int) TIMEOUT);
                Link.welcome(s);
                Frames.write(s.out, new JSONObject().put("t", "update.get").put("code", code).toString());
                String f = Frames.read(s.in, 4096);
                if (f == null) throw new IOException("no answer");
                JSONObject head = new JSONObject(f);
                if (!head.optString("t").equals("apk") || head.optInt("code") != code || head.optLong("size") != size
                        || !head.optString("sha256").equals(sha)) throw new IOException("another file");
                MessageDigest d = MessageDigest.getInstance("SHA-256");
                long start = SystemClock.elapsedRealtime();
                try (FileOutputStream out = new FileOutputStream(part)) {
                    copy(s.in, out, d, start);
                }
                if (!HexFormat.of().formatHex(d.digest()).equals(sha)) throw new IOException("not the file announced");
            } finally {
                s.close();
            }
            if (!mine(part)) throw new IOException("not this app, not newer, or another key");
            File done = file(c);
            if (!part.renameTo(done)) throw new IOException("can't keep it");
            show(c, name);
            Log.i("Ampi", "update " + name + " fetched");
        } catch (IOException | GeneralSecurityException | JSONException e) {
            Log.i("Ampi", "update: " + e);
        } catch (Throwable e) {  // nothing here may end the app (an alarm may be ringing)
            Log.e("Ampi", "update", e);
        } finally {
            //noinspection ResultOfMethodCallIgnored
            part.delete();
            synchronized (Updater.class) {
                running = false;
            }
        }
    }

    private void copy(InputStream in, FileOutputStream out, MessageDigest d, long start) throws IOException {
        byte[] buf = new byte[65536];
        long left = size;
        while (left > 0) {
            if (SystemClock.elapsedRealtime() - start > TIMEOUT) throw new IOException("too slow");
            int n = in.read(buf, 0, (int) Math.min(buf.length, left));
            if (n < 0) throw new IOException("cut short");
            out.write(buf, 0, n);
            d.update(buf, 0, n);
            left -= n;
        }
    }

    /** This app (same package), newer than the one running, signed with exactly the same key. */
    private boolean mine(File apk) {
        PackageManager pm = c.getPackageManager();
        PackageInfo got = pm.getPackageArchiveInfo(apk.getPath(), PackageManager.GET_SIGNING_CERTIFICATES);
        if (got == null || !c.getPackageName().equals(got.packageName) || got.getLongVersionCode() != code
                || code <= ownCode(c) || got.signingInfo == null) return false;
        try {
            Signature[] own = pm.getPackageInfo(c.getPackageName(), PackageManager.GET_SIGNING_CERTIFICATES).signingInfo
                    .getApkContentsSigners();
            return Arrays.equals(own, got.signingInfo.getApkContentsSigners());
        } catch (PackageManager.NameNotFoundException e) {
            return false;
        }
    }

    static String hash(File f) {
        try (var in = new java.io.FileInputStream(f)) {
            MessageDigest d = MessageDigest.getInstance("SHA-256");
            byte[] buf = new byte[65536];
            int n;
            while ((n = in.read(buf)) > 0) d.update(buf, 0, n);
            return HexFormat.of().formatHex(d.digest());
        } catch (IOException | GeneralSecurityException e) {
            return "";
        }
    }

    static void show(Context c, String name) {
        Intent page = new Intent(c, UpdateActivity.class).putExtra("name", name);
        Notification n = new Notification.Builder(c, App.UPDATES).setSmallIcon(R.drawable.ic_ampi)
                .setContentTitle("Ampi app " + name + " is ready").setContentText("Tap to install the update")
                .setAutoCancel(true).setLocalOnly(true).setVisibility(Notification.VISIBILITY_PRIVATE)
                .setAllowSystemGeneratedContextualActions(false)
                .setContentIntent(PendingIntent.getActivity(c, 9, page, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT))
                .build();
        c.getSystemService(NotificationManager.class).notify(TAG, 1, n);
    }

    static void clear(Context c) {
        c.getSystemService(NotificationManager.class).cancel(TAG, 1);
    }
}
