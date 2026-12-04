package app.ampi.device;

import android.accessibilityservice.AccessibilityService;
import android.accessibilityservice.GestureDescription;
import android.app.KeyguardManager;
import android.app.PendingIntent;
import android.app.admin.DevicePolicyManager;
import android.content.ContentResolver;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.graphics.Bitmap;
import android.graphics.Path;
import android.graphics.Rect;
import android.hardware.HardwareBuffer;
import android.location.LocationManager;
import android.media.AudioManager;
import android.net.ConnectivityManager;
import android.net.NetworkCapabilities;
import android.net.Uri;
import android.net.wifi.WifiManager;
import android.os.BatteryManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.PowerManager;
import android.os.StatFs;
import android.provider.Settings;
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
    static final int VERSION = 2;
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
                case "info": return ok(info());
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
                case "screenshot": return ok(screenshot(r.optInt("width", SHOT_WIDTH), r.optInt("quality", 70)));
                case "touch": return ok(touch(r));
                case "tap": return ok(tap(r));
                case "swipe": return ok(swipe(r));
                case "act": return ok(act(r));
                case "key": return ok(key(r.getString("key")));
                case "open": return ok(open(r.getString("app"), r.optString("link", "")));
                case "remove": return ok(remove(r.getString("app")));
                case "wake": return ok(wake());
                case "settings": return ok(settings(r.getString("setting"), r.getString("level")));
                case "clear": return ok(clear(r.getString("app")));
                case "permission": return ok(permission(r.getString("app"), r.getString("perm"), r.getString("grant")));
                // The sign-in channel (Vault): what goes through it is for ampi-signin's eyes only.
                case "vault": return ok(s.vault.step(r));
                case "vault_cert": return ok(s.vault.cert());
                case "vault_pin": return ok(s.vault.pin(r.getString("cert")));
                default: throw new No("bad_request");
            }
        } catch (No e) {
            return refused(e.code);
        } catch (Vault.No e) {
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
        // Android keeps the nodes it gave this service and updates them only on the events it subscribes to (window
        // changes, not every content change): without this, a bar that slid in or a list that refreshed could be read
        // as it was before. Every read and every check before acting starts here, from the app's current screen.
        if (android.os.Build.VERSION.SDK_INT >= 34) s.clearCache();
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
            if (root != null) walk(root, wi, 0, -1, nodes, s.vault.guarded(app(root)));
        }
        return new JSONObject().put("app", foreground()).put("windows", windows).put("nodes", nodes)
                .put("cut", nodes.length() >= MAX_NODES);
    }

    @SuppressWarnings("deprecation")  // isChecked: getChecked() only from Android 16
    /** `hide`: a login was typed into this window and is still there: no field's text is given. */
    private static void walk(AccessibilityNodeInfo n, int window, int depth, int parent, JSONArray out, boolean hide) throws JSONException {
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
                    .put("cls", shortClass(n.getClassName()))
                    .put("text", n.isPassword() ? "(password)" : hide && n.isEditable() ? "(hidden)" : clip(n.getText()))
                    .put("desc", clip(n.getContentDescription())).put("rid", clip(n.getViewIdResourceName()))
                    .put("b", box(b)).put("f", f.toString()).put("o", n.getDrawingOrder()));
        }
        for (int i = 0; i < n.getChildCount(); i++) walk(n.getChild(i), window, depth + 1, me, out, hide);
    }

    /** The window at a point (the top one), its app, and the label there: what ampi-tools shows the owner and checks again
     * right before acting. */
    private static final class Hit {
        String app = "", label = "";
        AccessibilityNodeInfo node;  // the smallest uncovered node there with a label (or the smallest at all)
        // A text field drawn exactly under `node` (an app's hint drawn over its own field, beside it, not inside it).
        AccessibilityNodeInfo field;
    }

    private Hit hit(int x, int y) {
        Hit h = new Hit();
        for (AccessibilityWindowInfo w : windowsTopFirst()) {
            Rect b = new Rect();
            w.getBoundsInScreen(b);
            if (!b.contains(x, y)) continue;
            AccessibilityNodeInfo root = w.getRoot();
            h.app = app(root);
            List<Cand> cs = new ArrayList<>();
            if (root != null && root.isVisibleToUser()) find(root, x, y, cs, false, 0);
            else for (AccessibilityNodeInfo k : kids(root, 0)) find(k, x, y, cs, false, 1);
            long best = Long.MAX_VALUE, bare = Long.MAX_VALUE;
            for (Cand c : cs) {
                if (c.covered) continue;
                if (!c.label.isEmpty() && c.area < best) {
                    best = c.area;
                    h.label = c.label;
                    h.node = c.node;
                } else if (h.label.isEmpty() && c.area < bare) {
                    bare = c.area;
                    h.node = c.node;
                }
            }
            if (h.node != null && !h.node.isEditable()) {
                Rect nb = new Rect();
                h.node.getBoundsInScreen(nb);
                AccessibilityNodeInfo only = null;
                int n = 0;
                for (Cand c : cs) {
                    Rect cb = new Rect();
                    c.node.getBoundsInScreen(cb);
                    if (c.node.isEditable() && cb.equals(nb)) {
                        only = c.node;
                        n++;
                    }
                }
                if (n == 1) h.field = only;
            }
            return h;
        }
        return h;
    }

    /** An element at the point. `open` while its own children are gone through (they are drawn over it, not beside). */
    private static final class Cand {
        AccessibilityNodeInfo node;
        String label;
        long area;
        boolean open, covered;
    }

    /** The visible elements at a point, in the order they are drawn (`layout`'s parents, each one's children by their
     * drawing order): an element that is pressable or labelled covers every one before it there except its own parents
     * (a dialog's button over the page under the dialog, a floating button over a list; Android still lists what is
     * under them). Inside a web page the order is the page's, not the drawing's, so its elements cover nothing. It
     * goes on inside an element that isn't at the point (a web page's wrapper around a box fixed over the page): what
     * `layout` lists at a point can be named here. */
    private static void find(AccessibilityNodeInfo n, int x, int y, List<Cand> cs, boolean web, int depth) {
        if (n == null || depth > 80) return;
        Rect b = new Rect();
        n.getBoundsInScreen(b);
        Cand c = null;
        if (b.contains(x, y)) {
            c = new Cand();
            c.node = n;
            c.label = label(n);
            c.area = (long) b.width() * b.height();
            if (!web && (!c.label.isEmpty() || n.isClickable())) {
                for (Cand o : cs) if (!o.open) o.covered = true;
            }
            cs.add(c);
            c.open = true;
        }
        boolean inWeb = web || "WebView".equals(shortClass(n.getClassName()));
        for (AccessibilityNodeInfo k : kids(n, depth)) find(k, x, y, cs, inWeb, depth + 1);
        if (c != null) c.open = false;
    }

    /** An element's children as `layout` gives them (going through ones that aren't visible), in drawing order. */
    private static List<AccessibilityNodeInfo> kids(AccessibilityNodeInfo n, int depth) {
        List<AccessibilityNodeInfo> out = new ArrayList<>();
        through(n, depth, out);
        out.sort(Comparator.comparingInt(AccessibilityNodeInfo::getDrawingOrder));  // (stable: listed order on ties)
        return out;
    }

    private static void through(AccessibilityNodeInfo n, int depth, List<AccessibilityNodeInfo> out) {
        if (n == null || depth >= 80) return;
        for (int i = 0; i < n.getChildCount(); i++) {
            AccessibilityNodeInfo k = n.getChild(i);
            if (k == null) continue;
            if (k.isVisibleToUser()) out.add(k);
            else through(k, depth + 1, out);
        }
    }

    private JSONObject at(int x, int y) throws JSONException {
        Hit h = hit(x, y);
        return new JSONObject().put("app", h.app).put("label", h.label);
    }

    private JSONObject screenshot(int width, int quality) throws JSONException, No {
        if (s.vault.anyGuarded()) throw new No("guarded");  // a login typed in is still in its field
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
        int w = Math.max(240, Math.min(Math.min(width, SHOT_WIDTH), b.getWidth()));
        Bitmap small = Bitmap.createScaledBitmap(b, w, Math.round(b.getHeight() * (w / (float) b.getWidth())), true);
        ByteArrayOutputStream jpeg = new ByteArrayOutputStream();
        small.compress(Bitmap.CompressFormat.JPEG, Math.max(30, Math.min(quality, 90)), jpeg);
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
        if (s.vault.guarded(h.app)) throw new No("guarded");  // a login typed in is still in its field (its eye would show it)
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

    // A touch held down while the owner draws it on their own phone (a check streamed to them): down, moves, up. Each part
    // is a stroke that continues the last one, so the finger stays down in between. A part is sent off without waiting
    // for it: the next one waits only for it to end, so the time on the way overlaps the finger's moving (a still finger
    // between parts would be a long press). Guarded by `this` (one request at a time).
    private GestureDescription.StrokeDescription held;
    private float heldX, heldY;
    private CountDownLatch heldDone;
    private AtomicBoolean heldOk;

    private JSONObject touch(JSONObject r) throws JSONException, No {
        String phase = r.getString("phase");
        int ms = Math.max(10, Math.min(r.optInt("ms", 50), 1000));
        if (phase.equals("down")) {
            int x = r.getInt("x"), y = r.getInt("y");
            check(r, x, y);  // the app asked for, at the point the finger goes down (no label: the owner sees it)
            held = null;  // an older touch is over: a new gesture cancels it
            Path p = new Path();
            p.moveTo(x, y);
            heldX = x;
            heldY = y;
            boolean moves = points(r, p);
            GestureDescription.StrokeDescription s0 = new GestureDescription.StrokeDescription(p, 0, moves ? ms : 20, true);
            send(s0);
            held = s0;
            return new JSONObject().put("done", true);
        }
        if (held == null) throw new No("no_touch");
        Path p = new Path();
        p.moveTo(heldX, heldY);
        boolean more = phase.equals("move");
        if (more) {
            if (!points(r, p)) throw new No("bad_request");
        } else if (!phase.equals("up")) {
            throw new No("bad_request");
        }
        GestureDescription.StrokeDescription last = held;
        held = null;  // (if this part fails, the touch is over)
        waitHeld();  // the part before has to end first, or this one would cut it off
        GestureDescription.StrokeDescription next = last.continueStroke(p, 0, more ? ms : 10, more);
        send(next);
        if (more) {
            held = next;
        } else {
            waitHeld();  // lifted: done when it is done
        }
        return new JSONObject().put("done", true);
    }

    /** The points of a move (1-100 [x, y]) as lines from where the finger is; false: none given. */
    private boolean points(JSONObject r, Path p) throws JSONException, No {
        JSONArray pts = r.optJSONArray("pts");
        if (pts == null) return false;
        if (pts.length() == 0 || pts.length() > 100) throw new No("bad_request");
        for (int i = 0; i < pts.length(); i++) {
            JSONArray pt = pts.getJSONArray(i);
            heldX = (float) pt.getDouble(0);
            heldY = (float) pt.getDouble(1);
            p.lineTo(heldX, heldY);
        }
        return true;
    }

    private void send(GestureDescription.StrokeDescription stroke) throws No {
        CountDownLatch done = new CountDownLatch(1);
        AtomicBoolean ok = new AtomicBoolean();
        heldDone = done;
        heldOk = ok;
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
        if (!sent) {
            heldDone = null;
            throw new No("failed");
        }
    }

    private void waitHeld() throws No {
        CountDownLatch done = heldDone;
        if (done == null) return;
        heldDone = null;
        await(done, 3);
        if (!heldOk.get()) throw new No("cancelled");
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
                if (!e.isEditable() && h.field != null) e = h.field;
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

    // --- the phone itself: its state and settings (device owner) --------------------------------------------

    private static final int[] STREAMS = {AudioManager.STREAM_MUSIC, AudioManager.STREAM_RING, AudioManager.STREAM_ALARM};
    private static final String[] STREAM_NAMES = {"volume_media", "volume_ring", "volume_alarm"};

    private JSONObject info() throws JSONException {
        JSONObject o = new JSONObject().put("model", Build.MANUFACTURER + " " + Build.MODEL).put("android", Build.VERSION.RELEASE)
                .put("patch", Build.VERSION.SECURITY_PATCH);
        Intent bat = s.registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        if (bat != null) {
            int scale = Math.max(1, bat.getIntExtra(BatteryManager.EXTRA_SCALE, 100));
            o.put("battery", bat.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) * 100 / scale)
                    .put("charging", bat.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) != 0);
        }
        StatFs fs = new StatFs(Environment.getDataDirectory().getPath());
        o.put("free_mb", fs.getAvailableBytes() >> 20).put("total_mb", fs.getTotalBytes() >> 20);
        ConnectivityManager cm = s.getSystemService(ConnectivityManager.class);
        NetworkCapabilities nc = cm.getNetworkCapabilities(cm.getActiveNetwork());
        o.put("wifi", s.getSystemService(WifiManager.class).isWifiEnabled())
                .put("wifi_connected", nc != null && nc.hasTransport(NetworkCapabilities.TRANSPORT_WIFI))
                .put("location", s.getSystemService(LocationManager.class).isLocationEnabled());
        AudioManager am = s.getSystemService(AudioManager.class);
        for (int i = 0; i < STREAMS.length; i++) {
            o.put(STREAM_NAMES[i], am.getStreamVolume(STREAMS[i]) * 100 / Math.max(1, am.getStreamMaxVolume(STREAMS[i])));
        }
        if (Admin.owner(s)) o.put("muted", s.getSystemService(DevicePolicyManager.class).isMasterVolumeMuted(Admin.who(s)));
        ContentResolver cr = s.getContentResolver();
        o.put("brightness_auto", Settings.System.getInt(cr, Settings.System.SCREEN_BRIGHTNESS_MODE, 0) == 1)
                .put("brightness", Settings.System.getInt(cr, Settings.System.SCREEN_BRIGHTNESS, 0) * 100 / 255)
                .put("screen_timeout", Settings.System.getInt(cr, Settings.System.SCREEN_OFF_TIMEOUT, 0) / 1000);
        return o;
    }

    @SuppressWarnings("deprecation")  // the only way to wake the screen from a service; held for 3 s
    private JSONObject wake() throws JSONException {
        PowerManager pm = s.getSystemService(PowerManager.class);
        if (!pm.isInteractive()) {
            pm.newWakeLock(PowerManager.SCREEN_BRIGHT_WAKE_LOCK | PowerManager.ACQUIRE_CAUSES_WAKEUP, "ampi:wake").acquire(3000);
            for (int i = 0; i < 20 && !pm.isInteractive(); i++) {  // it turns on a moment later
                try {
                    Thread.sleep(50);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    break;
                }
            }
        }
        return new JSONObject().put("screen_on", pm.isInteractive());
    }

    @SuppressWarnings("deprecation")  // setWifiEnabled: still allowed to a device owner
    private JSONObject settings(String name, String level) throws JSONException, No {
        if (!Admin.owner(s)) throw new No("not_owner");
        DevicePolicyManager dpm = s.getSystemService(DevicePolicyManager.class);
        boolean on = level.equals("on");
        try {
            switch (name) {
                case "sound": dpm.setMasterVolumeMuted(Admin.who(s), !on); break;
                case "volume_media": case "volume_ring": case "volume_alarm": {
                    int stream = STREAMS[java.util.Arrays.asList(STREAM_NAMES).indexOf(name)];
                    AudioManager am = s.getSystemService(AudioManager.class);
                    am.setStreamVolume(stream, Math.round(Integer.parseInt(level) * am.getStreamMaxVolume(stream) / 100f), 0);
                    break;
                }
                case "brightness":
                    if (level.equals("auto")) {
                        dpm.setSystemSetting(Admin.who(s), Settings.System.SCREEN_BRIGHTNESS_MODE, "1");
                    } else {
                        dpm.setSystemSetting(Admin.who(s), Settings.System.SCREEN_BRIGHTNESS_MODE, "0");
                        dpm.setSystemSetting(Admin.who(s), Settings.System.SCREEN_BRIGHTNESS,
                                String.valueOf(Math.max(1, Integer.parseInt(level) * 255 / 100)));
                    }
                    break;
                case "screen_timeout":
                    dpm.setSystemSetting(Admin.who(s), Settings.System.SCREEN_OFF_TIMEOUT, String.valueOf(Integer.parseInt(level) * 1000));
                    break;
                case "wifi":
                    if (!s.getSystemService(WifiManager.class).setWifiEnabled(on)) throw new No("not_allowed");
                    break;
                case "location": dpm.setLocationEnabled(Admin.who(s), on); break;
                default: throw new No("no_setting");
            }
        } catch (SecurityException | IllegalArgumentException e) {
            throw new No("not_allowed");
        }
        return new JSONObject().put("done", true);
    }

    private void ownedApp(String app) throws No {
        if (!Admin.owner(s)) throw new No("not_owner");
        if (app.equals(s.getPackageName())) throw new No("own_app");
        try {
            ApplicationInfo ai = s.getPackageManager().getApplicationInfo(app, 0);
            if ((ai.flags & ApplicationInfo.FLAG_SYSTEM) != 0) throw new No("system_app");
        } catch (PackageManager.NameNotFoundException e) {
            throw new No("no_app");
        }
    }

    private JSONObject clear(String app) throws JSONException, No {
        ownedApp(app);
        CountDownLatch done = new CountDownLatch(1);
        AtomicBoolean ok = new AtomicBoolean();
        s.getSystemService(DevicePolicyManager.class).clearApplicationUserData(Admin.who(s), app, s.getMainExecutor(),
                (pkg, succeeded) -> {
                    ok.set(succeeded);
                    done.countDown();
                });
        await(done, 10);
        if (!ok.get()) throw new No("failed");
        return new JSONObject().put("done", true);
    }

    private static String[] permissionsOf(String name) throws No {
        switch (name) {
            case "camera": return new String[] {android.Manifest.permission.CAMERA};
            case "microphone": return new String[] {android.Manifest.permission.RECORD_AUDIO};
            case "location": return new String[] {android.Manifest.permission.ACCESS_FINE_LOCATION, android.Manifest.permission.ACCESS_COARSE_LOCATION};
            case "notifications": return new String[] {android.Manifest.permission.POST_NOTIFICATIONS};
            case "photos": return new String[] {android.Manifest.permission.READ_MEDIA_IMAGES, android.Manifest.permission.READ_MEDIA_VIDEO};
            case "contacts": return new String[] {android.Manifest.permission.READ_CONTACTS, android.Manifest.permission.WRITE_CONTACTS};
            default: throw new No("bad_request");
        }
    }

    private JSONObject permission(String app, String name, String grant) throws JSONException, No {
        ownedApp(app);
        int state;
        switch (grant) {
            case "grant": state = DevicePolicyManager.PERMISSION_GRANT_STATE_GRANTED; break;
            case "deny": state = DevicePolicyManager.PERMISSION_GRANT_STATE_DENIED; break;
            case "default": state = DevicePolicyManager.PERMISSION_GRANT_STATE_DEFAULT; break;
            default: throw new No("bad_request");
        }
        DevicePolicyManager dpm = s.getSystemService(DevicePolicyManager.class);
        int done = 0, asked = 0;
        for (String p : permissionsOf(name)) {
            try {
                // Only what the app asks for counts (an app may use coarse location without fine).
                if (!java.util.Arrays.asList(s.getPackageManager().getPackageInfo(app, PackageManager.GET_PERMISSIONS)
                        .requestedPermissions == null ? new String[0] : s.getPackageManager().getPackageInfo(app,
                        PackageManager.GET_PERMISSIONS).requestedPermissions).contains(p)) continue;
                asked++;
                if (dpm.setPermissionGrantState(Admin.who(s), app, p, state)) done++;
            } catch (SecurityException | IllegalArgumentException | PackageManager.NameNotFoundException e) {
                // One Android keeps from administrators: counted as not done.
            }
        }
        if (asked == 0) throw new No("not_requested");
        if (done < asked) throw new No(done == 0 ? "not_allowed" : "partly");
        return new JSONObject().put("done", true);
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
