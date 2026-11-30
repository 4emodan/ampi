package app.ampi.device;

import android.accessibilityservice.AccessibilityService;
import android.accessibilityservice.GestureDescription;
import android.app.KeyguardManager;
import android.app.PendingIntent;
import android.content.Intent;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.graphics.Bitmap;
import android.graphics.Path;
import android.graphics.Rect;
import android.hardware.HardwareBuffer;
import android.net.Uri;
import android.os.Bundle;
import android.os.PowerManager;
import android.util.Base64;
import android.view.Display;
import android.view.WindowManager;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;
import java.io.ByteArrayOutputStream;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

/** What the phone can do for the main Ampi. It decides nothing: every right and approval is checked by ampi-tools. Its own
 * fixed rules: nothing while stopped, never in this app itself, and every action names the app it is meant for and is
 * refused if something else is there (or the element at that point changed). */
final class Abilities {
    static final int VERSION = 1;
    private static final int MAX_NODES = 1500;
    private static final int MAX_TEXT = 500;
    private static final int SHOT_WIDTH = 720;
    private static final String SYSTEM_UI = "com.android.systemui";
    private final Hands s;

    Abilities(Hands s) {
        this.s = s;
    }

    static JSONObject refused(String code) {
        try {
            return new JSONObject().put("ok", false).put("error", code);
        } catch (JSONException e) {
            throw new IllegalStateException(e);
        }
    }

    private static JSONObject ok(JSONObject data) throws JSONException {
        return new JSONObject().put("ok", true).put("data", data);
    }

    /** A refusal with a code (ampi-tools turns codes into words; no text from the phone reaches the model). */
    private static final class No extends Exception {
        final String code;

        No(String code) {
            super(code, null, false, false);
            this.code = code;
        }
    }

    JSONObject handle(JSONObject r) throws JSONException {
        String cmd = r.optString("cmd");
        try {
            switch (cmd) {
                case "state": return ok(state());
                case "apps": return ok(apps());
                case "stop":
                    Switch.set(s, true);  // stopping always works; starting again only from the phone
                    return ok(new JSONObject().put("stopped", true));
                default:
                    break;
            }
            // Stopped by the owner, or its notification (the off switch) hidden or blocked: nothing at all.
            if (Switch.stopped(s) || !Switch.visible(s)) throw new No("stopped");
            // Asked long ago (queued behind other requests, a stalled link): too late to act on.
            long until = r.optLong("until", 0);
            if (until > 0 && System.currentTimeMillis() > until) throw new No("late");
            Switch.ensureShown(s);  // swiped away (Android 14+ allows it): back before anything happens
            switch (cmd) {
                case "layout": return ok(layout());
                case "events": return ok(Events.since(r.optLong("after", 0), r.optString("boot", "")));
                case "at": return ok(at(r.getInt("x"), r.getInt("y")));
                case "screenshot": return ok(screenshot());
                case "tap": return ok(tap(r));
                case "swipe": return ok(swipe(r));
                case "act": return ok(act(r));
                case "key": return ok(key(r.getString("key")));
                case "open": return ok(open(r.getString("app"), r.optString("link", "")));
                case "remove": return ok(remove(r.getString("app")));
                default: throw new No("bad_request");
            }
        } catch (No e) {
            return refused(e.code);
        } catch (JSONException e) {
            return refused("bad_request");
        }
    }

    // --- reading ------------------------------------------------------------------------------------------

    private JSONObject state() throws JSONException {
        Rect size = s.getSystemService(WindowManager.class).getCurrentWindowMetrics().getBounds();
        return new JSONObject().put("version", VERSION).put("app", foreground()).put("stopped", Switch.stopped(s))
                .put("owner", Admin.owner(s)).put("screen_on", s.getSystemService(PowerManager.class).isInteractive())
                .put("locked", s.getSystemService(KeyguardManager.class).isKeyguardLocked())
                .put("width", size.width()).put("height", size.height());
    }

    private String foreground() {
        AccessibilityNodeInfo root = s.getRootInActiveWindow();
        return root == null || root.getPackageName() == null ? "" : root.getPackageName().toString();
    }

    private JSONObject apps() throws JSONException {
        PackageManager pm = s.getPackageManager();
        JSONArray out = new JSONArray();
        Intent launcher = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER);
        for (ResolveInfo ri : pm.queryIntentActivities(launcher, 0)) {
            ApplicationInfo ai = ri.activityInfo.applicationInfo;
            out.put(new JSONObject().put("app", ai.packageName).put("label", clip(ai.loadLabel(pm)))
                    .put("system", (ai.flags & ApplicationInfo.FLAG_SYSTEM) != 0));
        }
        return new JSONObject().put("apps", out);
    }

    private List<AccessibilityWindowInfo> windowsTopFirst() {
        List<AccessibilityWindowInfo> ws = new ArrayList<>(s.getWindows());
        ws.sort(Comparator.comparingInt(AccessibilityWindowInfo::getLayer).reversed());
        return ws;
    }

    private JSONObject layout() throws JSONException {
        JSONArray windows = new JSONArray(), nodes = new JSONArray();
        List<AccessibilityWindowInfo> ws = windowsTopFirst();
        for (int wi = 0; wi < ws.size(); wi++) {
            AccessibilityWindowInfo w = ws.get(wi);
            AccessibilityNodeInfo root = w.getRoot();
            Rect b = new Rect();
            w.getBoundsInScreen(b);
            windows.put(new JSONObject().put("i", wi).put("type", type(w.getType())).put("app", app(root))
                    .put("title", clip(w.getTitle())).put("active", w.isActive()).put("b", box(b)));
            if (root != null) walk(root, wi, 0, -1, nodes);
        }
        return new JSONObject().put("app", foreground()).put("windows", windows).put("nodes", nodes)
                .put("cut", nodes.length() >= MAX_NODES);
    }

    @SuppressWarnings("deprecation")  // isChecked: getChecked() only from Android 16
    private static void walk(AccessibilityNodeInfo n, int window, int depth, int parent, JSONArray out) throws JSONException {
        if (n == null || out.length() >= MAX_NODES || depth > 80) return;
        int me = parent;
        if (n.isVisibleToUser()) {
            me = out.length();
            Rect b = new Rect();
            n.getBoundsInScreen(b);
            StringBuilder f = new StringBuilder();
            if (n.isClickable()) f.append('c');
            if (n.isLongClickable()) f.append('l');
            if (n.isEditable()) f.append('e');
            if (n.isScrollable()) f.append('s');
            if (n.isCheckable()) f.append(n.isChecked() ? 'X' : 'x');
            if (n.isFocused()) f.append('f');
            if (n.isSelected()) f.append('S');
            if (!n.isEnabled()) f.append('d');
            out.put(new JSONObject().put("i", me).put("w", window).put("p", parent).put("d", depth)
                    .put("cls", shortClass(n.getClassName())).put("text", n.isPassword() ? "(password)" : clip(n.getText()))
                    .put("desc", clip(n.getContentDescription())).put("rid", clip(n.getViewIdResourceName()))
                    .put("b", box(b)).put("f", f.toString()));
        }
        for (int i = 0; i < n.getChildCount(); i++) walk(n.getChild(i), window, depth + 1, me, out);
    }

    /** The window at a point (the top one), its app, and the label there: what ampi-tools shows the owner and checks again
     * right before acting. */
    private static final class Hit {
        String app = "", label = "";
        AccessibilityNodeInfo node;  // the smallest node there with a label (or the smallest at all)
    }

    private Hit hit(int x, int y) {
        Hit h = new Hit();
        for (AccessibilityWindowInfo w : windowsTopFirst()) {
            Rect b = new Rect();
            w.getBoundsInScreen(b);
            if (!b.contains(x, y)) continue;
            AccessibilityNodeInfo root = w.getRoot();
            h.app = app(root);
            find(root, x, y, h, new long[] {Long.MAX_VALUE, Long.MAX_VALUE});
            return h;
        }
        return h;
    }

    private static void find(AccessibilityNodeInfo n, int x, int y, Hit h, long[] best) {
        if (n == null) return;
        Rect b = new Rect();
        n.getBoundsInScreen(b);
        if (!b.contains(x, y) || !n.isVisibleToUser()) return;
        long area = (long) b.width() * b.height();
        String l = label(n);
        if (!l.isEmpty() && area < best[0]) {
            best[0] = area;
            h.label = l;
            h.node = n;
        } else if (h.label.isEmpty() && area < best[1]) {
            best[1] = area;
            h.node = n;
        }
        for (int i = 0; i < n.getChildCount(); i++) find(n.getChild(i), x, y, h, best);
    }

    private JSONObject at(int x, int y) throws JSONException {
        Hit h = hit(x, y);
        return new JSONObject().put("app", h.app).put("label", h.label);
    }

    private JSONObject screenshot() throws JSONException, No {
        CountDownLatch done = new CountDownLatch(1);
        AtomicReference<Bitmap> shot = new AtomicReference<>();
        AtomicReference<String> failed = new AtomicReference<>();
        s.takeScreenshot(Display.DEFAULT_DISPLAY, s.getMainExecutor(), new AccessibilityService.TakeScreenshotCallback() {
            @Override
            public void onSuccess(AccessibilityService.ScreenshotResult r) {
                try (HardwareBuffer hb = r.getHardwareBuffer()) {
                    Bitmap hw = Bitmap.wrapHardwareBuffer(hb, r.getColorSpace());
                    if (hw != null) shot.set(hw.copy(Bitmap.Config.ARGB_8888, false));
                }
                done.countDown();
            }

            @Override
            public void onFailure(int code) {
                failed.set(code == AccessibilityService.ERROR_TAKE_SCREENSHOT_SECURE_WINDOW ? "secure"
                        : code == AccessibilityService.ERROR_TAKE_SCREENSHOT_INTERVAL_TIME_SHORT ? "too_soon" : "failed");
                done.countDown();
            }
        });
        await(done, 5);
        if (failed.get() != null) throw new No(failed.get());
        Bitmap b = shot.get();
        if (b == null) throw new No("failed");
        int w = Math.min(SHOT_WIDTH, b.getWidth());
        Bitmap small = Bitmap.createScaledBitmap(b, w, Math.round(b.getHeight() * (w / (float) b.getWidth())), true);
        ByteArrayOutputStream jpeg = new ByteArrayOutputStream();
        small.compress(Bitmap.CompressFormat.JPEG, 70, jpeg);
        return new JSONObject().put("jpeg", Base64.encodeToString(jpeg.toByteArray(), Base64.NO_WRAP))
                .put("width", small.getWidth()).put("height", small.getHeight()).put("scale", b.getWidth() / (double) w);
    }

    // --- acting -----------------------------------------------------------------------------------------------

    /** The app must be the one asked for (never this app), and the label at the point the one shown (when given). */
    private Hit check(JSONObject r, int x, int y) throws JSONException, No {
        String want = r.getString("app");
        if (want.equals(s.getPackageName())) throw new No("own_app");
        Hit h = hit(x, y);
        if (h.app.equals(s.getPackageName())) throw new No("own_app");
        if (h.app.isEmpty() || h.app.equals(SYSTEM_UI)) throw new No("system_ui");  // notifications, their replies
        if (!want.equals(h.app)) throw new No("app_changed");
        if (r.has("expect") && !r.getString("expect").equals(h.label)) throw new No("changed");
        return h;
    }

    private JSONObject tap(JSONObject r) throws JSONException, No {
        int x = r.getInt("x"), y = r.getInt("y");
        check(r, x, y);
        Path p = new Path();
        p.moveTo(x, y);
        gesture(new GestureDescription.StrokeDescription(p, 0, r.optBoolean("long") ? 800 : 60));
        return new JSONObject().put("done", true);
    }

    private JSONObject swipe(JSONObject r) throws JSONException, No {
        int x = r.getInt("x"), y = r.getInt("y");
        check(r, x, y);
        Path p = new Path();
        p.moveTo(x, y);
        p.lineTo(r.getInt("x2"), r.getInt("y2"));
        gesture(new GestureDescription.StrokeDescription(p, 0, Math.max(100, Math.min(r.optInt("ms", 400), 3000))));
        return new JSONObject().put("done", true);
    }

    private void gesture(GestureDescription.StrokeDescription stroke) throws No {
        CountDownLatch done = new CountDownLatch(1);
        AtomicBoolean ok = new AtomicBoolean();
        boolean sent = s.dispatchGesture(new GestureDescription.Builder().addStroke(stroke).build(),
                new AccessibilityService.GestureResultCallback() {
                    @Override
                    public void onCompleted(GestureDescription g) {
                        ok.set(true);
                        done.countDown();
                    }

                    @Override
                    public void onCancelled(GestureDescription g) {
                        done.countDown();
                    }
                }, null);
        if (!sent) throw new No("failed");
        await(done, 5);
        if (!ok.get()) throw new No("cancelled");
    }

    /** An action on the element at a point that has exactly the label shown (click, long, scroll, focus, set_text). */
    private JSONObject act(JSONObject r) throws JSONException, No {
        Hit h = check(r, r.getInt("x"), r.getInt("y"));
        AccessibilityNodeInfo n = h.node;
        if (n == null) throw new No("changed");
        String g = r.getString("gesture");
        boolean done;
        switch (g) {
            case "click": done = up(n, AccessibilityNodeInfo::isClickable).performAction(AccessibilityNodeInfo.ACTION_CLICK); break;
            case "long": done = up(n, AccessibilityNodeInfo::isLongClickable).performAction(AccessibilityNodeInfo.ACTION_LONG_CLICK); break;
            case "scroll_forward": done = up(n, AccessibilityNodeInfo::isScrollable).performAction(AccessibilityNodeInfo.ACTION_SCROLL_FORWARD); break;
            case "scroll_backward": done = up(n, AccessibilityNodeInfo::isScrollable).performAction(AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD); break;
            case "focus": done = n.performAction(AccessibilityNodeInfo.ACTION_FOCUS); break;
            case "set_text": {
                AccessibilityNodeInfo e = up(n, AccessibilityNodeInfo::isEditable);
                if (!e.isEditable()) throw new No("not_editable");
                Bundle b = new Bundle();
                b.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, r.getString("text"));
                done = e.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, b);
                break;
            }
            default: throw new No("bad_request");
        }
        if (!done) throw new No("failed");
        return new JSONObject().put("done", true);
    }

    private interface Is {
        boolean test(AccessibilityNodeInfo n);
    }

    private static AccessibilityNodeInfo up(AccessibilityNodeInfo n, Is is) {
        for (AccessibilityNodeInfo p = n; p != null; p = p.getParent()) if (is.test(p)) return p;
        return n;
    }

    private JSONObject key(String key) throws JSONException, No {
        int a;
        switch (key) {
            case "back": a = AccessibilityService.GLOBAL_ACTION_BACK; break;
            case "home": a = AccessibilityService.GLOBAL_ACTION_HOME; break;
            default: throw new No("bad_request");
        }
        if (!s.performGlobalAction(a)) throw new No("failed");
        return new JSONObject().put("done", true);
    }

    private JSONObject open(String app, String link) throws JSONException, No {
        if (app.equals(s.getPackageName())) throw new No("own_app");
        PackageManager pm = s.getPackageManager();
        Intent i = null;
        if (!link.isEmpty()) {
            i = new Intent(Intent.ACTION_VIEW, Uri.parse(link)).setPackage(app);
            if (i.resolveActivity(pm) == null) throw new No("no_link");
        } else {
            i = pm.getLaunchIntentForPackage(app);
            if (i == null) throw new No("no_app");
        }
        s.startActivity(i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        return new JSONObject().put("done", true);
    }

    private JSONObject remove(String app) throws JSONException, No {
        if (!Admin.owner(s)) throw new No("not_owner");
        if (app.equals(s.getPackageName())) throw new No("own_app");
        try {
            ApplicationInfo ai = s.getPackageManager().getApplicationInfo(app, 0);
            if ((ai.flags & ApplicationInfo.FLAG_SYSTEM) != 0) throw new No("system_app");
        } catch (PackageManager.NameNotFoundException e) {
            throw new No("no_app");
        }
        PendingIntent result = PendingIntent.getBroadcast(s, 1, new Intent("app.ampi.device.REMOVED").setPackage(s.getPackageName()),
                PendingIntent.FLAG_IMMUTABLE);
        s.getPackageManager().getPackageInstaller().uninstall(app, result.getIntentSender());
        return new JSONObject().put("started", true);
    }

    // --- small helpers ------------------------------------------------------------------------------------

    private static void await(CountDownLatch l, int seconds) throws No {
        try {
            if (!l.await(seconds, TimeUnit.SECONDS)) throw new No("timeout");
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new No("timeout");
        }
    }

    private static String app(AccessibilityNodeInfo root) {
        return root == null || root.getPackageName() == null ? "" : root.getPackageName().toString();
    }

    private static String label(AccessibilityNodeInfo n) {
        if (n.isPassword()) return "";
        String t = clip(n.getText()).trim();
        return t.isEmpty() ? clip(n.getContentDescription()).trim() : t;
    }

    private static String clip(CharSequence c) {
        if (c == null) return "";
        String t = c.toString();
        return t.length() > MAX_TEXT ? t.substring(0, MAX_TEXT) : t;
    }

    private static String shortClass(CharSequence c) {
        if (c == null) return "";
        String t = c.toString();
        return t.substring(t.lastIndexOf('.') + 1);
    }

    private static JSONArray box(Rect b) {
        return new JSONArray().put(b.left).put(b.top).put(b.right).put(b.bottom);
    }

    private static String type(int t) {
        switch (t) {
            case AccessibilityWindowInfo.TYPE_APPLICATION: return "app";
            case AccessibilityWindowInfo.TYPE_INPUT_METHOD: return "keyboard";
            case AccessibilityWindowInfo.TYPE_SYSTEM: return "system";
            case AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY: return "overlay";
            case AccessibilityWindowInfo.TYPE_SPLIT_SCREEN_DIVIDER: return "divider";
            default: return "other";
        }
    }
}
