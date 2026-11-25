package app.ampi.companion;

import android.accessibilityservice.AccessibilityService;
import android.accessibilityservice.AccessibilityServiceInfo;
import android.graphics.Rect;
import android.hardware.HardwareBuffer;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;
import java.util.ArrayList;
import java.util.List;

/** Reads the screens of one app, while the owner records. It has no code that presses, types or scrolls. */
public final class HandsService extends AccessibilityService {
    private static HandsService me;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Runnable look = this::look;
    private long lastShot, firstAsked;

    static boolean on() {
        return me != null;
    }

    static void off() {
        if (me != null) me.disableSelf();
    }

    @Override
    protected void onServiceConnected() {
        AccessibilityServiceInfo i = getServiceInfo();
        i.packageNames = new String[] {Target.APP};
        setServiceInfo(i);
        me = this;
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent e) {
        long now = SystemClock.elapsedRealtime();
        if (!Recording.on(now) || e.getPackageName() == null || !Target.APP.contentEquals(e.getPackageName())) return;
        if (!main.hasCallbacks(look)) firstAsked = now;
        main.removeCallbacks(look);
        main.postDelayed(look, now - firstAsked > 2000 ? 0 : 500);  // a screen that never rests is looked at too
    }

    private void look() {
        long now = SystemClock.elapsedRealtime();
        if (!Recording.on(now)) return;
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root == null || root.getPackageName() == null || !Target.APP.contentEquals(root.getPackageName())) return;
        List<Seen.Node> nodes = new ArrayList<>();
        walk(root, 0, nodes);
        if (!Recording.add(nodes, now)) return;
        int screen = Recording.count() - 1;
        if (now - lastShot < 1500) return;
        lastShot = now;
        // only whether it is allowed: the picture is thrown away
        takeScreenshotOfWindow(root.getWindowId(), getMainExecutor(), new TakeScreenshotCallback() {
            @Override
            public void onSuccess(ScreenshotResult r) {
                HardwareBuffer b = r.getHardwareBuffer();
                b.close();
                Recording.shot(screen, "allowed");
            }

            @Override
            public void onFailure(int code) {
                Recording.shot(screen, code == ERROR_TAKE_SCREENSHOT_SECURE_WINDOW ? "refused (secure)" : "failed " + code);
            }
        });
    }

    private static void walk(AccessibilityNodeInfo n, int depth, List<Seen.Node> out) {
        if (n == null || out.size() >= Seen.MAX_NODES || depth > 60) return;
        Rect r = new Rect();
        n.getBoundsInScreen(r);
        if (n.isVisibleToUser())
            out.add(new Seen.Node(depth, s(n.getClassName()), s(n.getViewIdResourceName()), n.isPassword() ? "(password)" : s(n.getText()),
                    s(n.getContentDescription()), n.isClickable(), n.isEnabled(), n.isEditable(), r.left + "," + r.top + "," + r.right + "," + r.bottom));
        for (int i = 0; i < n.getChildCount(); i++) walk(n.getChild(i), depth + 1, out);
    }

    private static String s(CharSequence c) {
        return c == null ? "" : c.toString();
    }

    @Override
    public void onInterrupt() {}

    @Override
    public void onDestroy() {
        me = null;
        main.removeCallbacks(look);
        super.onDestroy();
    }
}
