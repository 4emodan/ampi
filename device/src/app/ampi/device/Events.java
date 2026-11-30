package app.ampi.device;

import android.app.Notification;
import android.os.Bundle;
import java.security.SecureRandom;
import java.util.ArrayDeque;
import java.util.Locale;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

/** What happened on the phone, for watchers: notifications (app, title, text). Kept in memory only, the last 200;
 * nothing is kept while Ampi is stopped. `boot` changes when the service starts again, so the server knows the numbers
 * started over. */
final class Events {
    private static final int KEEP = 200, MAX_TEXT = 1000, MAX_BACK = 50;
    private static final ArrayDeque<JSONObject> events = new ArrayDeque<>();
    private static final String BOOT = String.format(Locale.ROOT, "%016x", new SecureRandom().nextLong());
    private static long seq;

    private Events() {}

    static synchronized void notification(String app, Notification n, CharSequence fallback) {
        String title = "", text = "";
        if (n != null) {
            Bundle x = n.extras;
            title = str(x.getCharSequence(Notification.EXTRA_TITLE));
            CharSequence big = x.getCharSequence(Notification.EXTRA_BIG_TEXT);
            text = str(big != null ? big : x.getCharSequence(Notification.EXTRA_TEXT));
        }
        if (title.isEmpty() && text.isEmpty()) text = str(fallback);
        if (title.isEmpty() && text.isEmpty()) return;
        try {
            events.add(new JSONObject().put("seq", ++seq).put("time", System.currentTimeMillis() / 1000)
                    .put("kind", "notification").put("app", app).put("title", title).put("text", text));
        } catch (JSONException e) {
            return;
        }
        while (events.size() > KEEP) events.poll();
    }

    /** Events after `after` of this boot (all kept ones after a restart), at most 50; and where the numbers are. */
    static synchronized JSONObject since(long after, String boot) throws JSONException {
        long from = BOOT.equals(boot) ? after : 0;
        JSONArray out = new JSONArray();
        for (JSONObject e : events) {
            if (e.getLong("seq") > from && out.length() < MAX_BACK) out.put(e);
        }
        long last = out.length() > 0 ? out.getJSONObject(out.length() - 1).getLong("seq") : Math.max(from, 0);
        if (!BOOT.equals(boot)) last = Math.max(last, out.length() > 0 ? last : seq);
        return new JSONObject().put("boot", BOOT).put("last", last).put("newest", seq).put("events", out)
                .put("more", out.length() >= MAX_BACK);
    }

    private static String str(CharSequence c) {
        if (c == null) return "";
        String t = c.toString().trim();
        return t.length() > MAX_TEXT ? t.substring(0, MAX_TEXT) : t;
    }
}
