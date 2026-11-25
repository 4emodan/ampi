package app.ampi.companion;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;

/**
 * Connecting an account (Ampi asked, the owner approved in Telegram): a notification that opens the site's sign-in page. The page
 * runs in a process of its own (ConnectActivity), which knows nothing of the logins or keys in this one.
 */
final class Connect {
    static final String END = "app.ampi.companion.CONNECT_END", ACCOUNT = "account", EMAIL = "email", ID = "id", UNTIL = "until";
    private static final String TAG = "connect";
    private static final int NOTE = 4, CODE = 2, PER_HOUR = 10;
    private static final long MAX_MS = 10 * 60_000;
    private static final java.util.ArrayDeque<Long> asked = new java.util.ArrayDeque<>();
    private static String account;  // the one that is open
    private static long open;       // its number (the approval's)
    private static long until;      // elapsedRealtime

    private Connect() {}

    static void request(Context c, String name, String email, long id, long waitS) throws AlarmStore.Refused {
        Sites.Site site = Sites.get(name);
        if (site == null) throw new AlarmStore.Refused("no_such_account");
        if (!Sites.email(email) || id <= 0 || waitS < 30) throw new AlarmStore.Refused("bad_request");
        if (!RingService.texts().isEmpty()) throw new AlarmStore.Refused("ringing");
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        if (!nm.areNotificationsEnabled() || Notes.off(c, App.CONNECT)) throw new AlarmStore.Refused("notifications_off");
        long now = SystemClock.elapsedRealtime(), left = Math.min(waitS * 1000, MAX_MS);
        synchronized (Connect.class) {
            while (!asked.isEmpty() && asked.peek() < now - 3600_000L) asked.poll();
            if (account != null && until > now && !account.equals(name)) throw new AlarmStore.Refused("busy");
            if (asked.size() >= PER_HOUR) throw new AlarmStore.Refused("limit_hour");
            asked.add(now);
            account = name;
            open = id;
            until = now + left;
        }
        Intent page = new Intent(c, ConnectActivity.class).putExtra(ACCOUNT, name).putExtra(EMAIL, email).putExtra(ID, id).putExtra(UNTIL, now + left);
        Notification.Builder b = new Notification.Builder(c, App.CONNECT).setSmallIcon(R.drawable.ic_ampi)
                .setContentTitle("Connect " + site.title()).setContentText("Tap to open its sign-in page").setAutoCancel(false).setLocalOnly(true)
                .setContentIntent(PendingIntent.getActivity(c, CODE, page, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT))
                .setTimeoutAfter(left).setVisibility(Notification.VISIBILITY_PRIVATE).setAllowSystemGeneratedContextualActions(false);
        Notes.grouped(c, App.CONNECT, b, R.drawable.ic_ampi);
        nm.notify(TAG, NOTE, b.build());
        new Handler(Looper.getMainLooper()).postDelayed(() -> end(c, name, id), left);
        if (!Notes.appeared(nm, TAG)) {
            end(c, name, id);
            throw new AlarmStore.Refused("not_shown");
        }
    }

    /** It is over: the notification goes, and the page when it is open. */
    static void end(Context c, String name, long id) {
        synchronized (Connect.class) {
            if (!name.equals(account) || open != id) return;
            account = null;
        }
        hide(c);
        c.sendBroadcast(new Intent(END).setPackage(c.getPackageName()).putExtra(ACCOUNT, name).putExtra(ID, id));
    }

    static void hide(Context c) {
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        nm.cancel(TAG, NOTE);
        nm.cancel(App.CONNECT, Notes.SUMMARY);
    }
}
