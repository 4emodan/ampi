package app.ampi.device;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** The off switch: a notification that is always there. Stopping works from the phone and from the main Ampi; starting
 * again only from the phone (a person's tap), so a hijacked Ampi can't switch itself back on. */
public final class Switch extends BroadcastReceiver {
    private static final String CHANNEL = "control";
    private static final String PREFS = "switch";
    private static final int ID = 1;

    static boolean stopped(Context c) {
        return c.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getBoolean("stopped", false);
    }

    static void set(Context c, boolean stopped) {
        c.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putBoolean("stopped", stopped).commit();
        show(c);
    }

    /** The off switch is there: notifications allowed and its channel not blocked. Hidden, it counts as stopped. */
    static boolean visible(Context c) {
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        NotificationChannel ch = nm.getNotificationChannel(CHANNEL);
        return nm.areNotificationsEnabled() && ch != null && ch.getImportance() != NotificationManager.IMPORTANCE_NONE;
    }

    static void ensureShown(Context c) {
        for (android.service.notification.StatusBarNotification n : c.getSystemService(NotificationManager.class).getActiveNotifications())
            if (n.getId() == ID) return;
        show(c);
    }

    @Override
    public void onReceive(Context c, Intent i) {
        // Each button says what it does: a tap on "Stop" right after a stop from Telegram never starts Ampi again.
        if ("stop".equals(i.getAction())) set(c, true);
    }

    static void show(Context c) {
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel(CHANNEL, "Ampi's control", NotificationManager.IMPORTANCE_LOW));
        boolean off = stopped(c);
        // Stopping: straight away. Starting again: a screen where the owner taps (an app that can fire notification buttons
        // can't press that one: no other accessibility service is allowed, and Ampi never acts in its own app).
        PendingIntent flip = off
                ? PendingIntent.getActivity(c, 2, new Intent(c, StartActivity.class), PendingIntent.FLAG_IMMUTABLE)
                : PendingIntent.getBroadcast(c, 1, new Intent("stop").setClass(c, Switch.class), PendingIntent.FLAG_IMMUTABLE);
        Notification n = new Notification.Builder(c, CHANNEL)
                .setSmallIcon(android.R.drawable.ic_menu_manage)
                .setContentTitle(off ? "Ampi is stopped" : "Ampi can control this phone")
                .setContentText(off ? "It can't read or touch anything until you let it again." : "Through the USB cable only.")
                .setOngoing(true)
                .addAction(new Notification.Action.Builder(null, off ? "Let Ampi control again" : "Stop Ampi", flip).build())
                .build();
        nm.notify(ID, n);
    }
}
