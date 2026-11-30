package app.ampi.companion;

import android.app.KeyguardManager;
import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.os.SystemClock;

import java.util.ArrayDeque;
import java.util.HashMap;
import java.util.Map;

/**
 * Approvals confirmed here (docs/DEVICE.md): when the owner's Telegram is signed in on Ampi's own phone, a tap on Approve
 * in Telegram could have come from Ampi. The server then asks this phone too, and only a fingerprint (or the screen lock)
 * here says yes. Ampi has no way into this phone; the answer goes back on the paired connection only when the server asks.
 */
final class Confirm {
    static final String TOKEN = "token";
    private static final String TAG = "confirm";
    private static final int CODE = 3, PER_HOUR = 30, KEEP = 20;
    private static final long MAX_MS = 5 * 60_000;
    private static final ArrayDeque<Long> asked = new ArrayDeque<>();
    private static final Map<String, Item> items = new HashMap<>();

    static final class Item {
        final String title, text;
        final long until;  // elapsedRealtime
        String state = "pending";

        Item(String title, String text, long until) {
            this.title = title;
            this.text = text;
            this.until = until;
        }
    }

    private Confirm() {}

    static boolean token(String t) {
        return t != null && t.matches("[0-9]{1,12}\\.[0-9a-f]{16}");
    }

    static void ask(Context c, String token, String title, String text, long waitS) throws AlarmStore.Refused {
        if (!token(token) || title.isEmpty() || text.isEmpty() || waitS < 30) throw new AlarmStore.Refused("bad_request");
        if (!c.getSystemService(KeyguardManager.class).isDeviceSecure()) throw new AlarmStore.Refused("no_lock");
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        if (!nm.areNotificationsEnabled() || Notes.off(c, App.CONFIRM)) throw new AlarmStore.Refused("notifications_off");
        long now = SystemClock.elapsedRealtime(), left = Math.min(waitS * 1000, MAX_MS);
        synchronized (Confirm.class) {
            while (!asked.isEmpty() && asked.peek() < now - 3600_000L) asked.poll();
            if (asked.size() >= PER_HOUR) throw new AlarmStore.Refused("limit_hour");
            if (items.containsKey(token)) throw new AlarmStore.Refused("bad_request");  // one question per token
            asked.add(now);
            items.values().removeIf(i -> i.until < now - MAX_MS);
            if (items.size() >= KEEP) throw new AlarmStore.Refused("busy");
            items.put(token, new Item(title, text, now + left));
        }
        Intent page = new Intent(c, ConfirmActivity.class).putExtra(TOKEN, token);
        Notification.Builder b = new Notification.Builder(c, App.CONFIRM).setSmallIcon(R.drawable.ic_ampi)
                .setContentTitle(title).setContentText("Tap to check it and confirm with your fingerprint").setAutoCancel(true)
                .setLocalOnly(true).setTimeoutAfter(left).setVisibility(Notification.VISIBILITY_PRIVATE)
                .setAllowSystemGeneratedContextualActions(false)
                .setContentIntent(PendingIntent.getActivity(c, CODE + token.hashCode(), page,
                        PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT));
        nm.notify(TAG, token.hashCode(), b.build());
        if (!Notes.appeared(nm, TAG)) {
            synchronized (Confirm.class) {
                items.remove(token);
            }
            throw new AlarmStore.Refused("not_shown");
        }
    }

    /** pending, approved, rejected or expired; unknown for a token this phone wasn't asked (or forgot, after a restart). */
    static synchronized String state(String token) {
        Item i = items.get(token);
        if (i == null) return "unknown";
        if (i.state.equals("pending") && i.until < SystemClock.elapsedRealtime()) i.state = "expired";
        return i.state;
    }

    static synchronized Item get(String token) {
        Item i = items.get(token);
        return i != null && i.state.equals("pending") && i.until >= SystemClock.elapsedRealtime() ? i : null;
    }

    /** Only ConfirmActivity calls this: yes after the fingerprint (or screen lock), no after "Reject". Decided once. */
    static synchronized void decide(Context c, String token, boolean yes) {
        Item i = get(token);
        if (i == null) return;
        i.state = yes ? "approved" : "rejected";
        c.getSystemService(NotificationManager.class).cancel(TAG, token.hashCode());
    }
}
