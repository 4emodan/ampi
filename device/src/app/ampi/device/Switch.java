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

    @Override
    public void onReceive(Context c, Intent i) {
        set(c, !stopped(c));
    }

    static void show(Context c) {
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel(CHANNEL, "Ampi's control", NotificationManager.IMPORTANCE_LOW));
        boolean off = stopped(c);
        PendingIntent flip = PendingIntent.getBroadcast(c, 0, new Intent(c, Switch.class), PendingIntent.FLAG_IMMUTABLE);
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
