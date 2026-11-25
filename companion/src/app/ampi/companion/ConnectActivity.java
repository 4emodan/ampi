package app.ampi.companion;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.graphics.Insets;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.JsPromptResult;
import android.webkit.JsResult;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.ServiceWorkerClient;
import android.webkit.ServiceWorkerController;
import android.webkit.SslErrorHandler;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebStorage;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.io.ByteArrayInputStream;
import java.util.Map;

/**
 * A site's own sign-in page, on this phone, for the owner: the email is filled in and sent once, and a check for bots is the owner's.
 * Runs in the process ":web", which loads nothing of the app's secrets; starts and ends without cookies.
 */
public final class ConnectActivity extends Activity {
    private static final long STEP = 700, TRY = 60_000;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable over = this::finish;
    private Sites.Site site;
    private String account = "", email = "";
    private WebView web;
    private TextView state;
    private boolean pressed, filled;
    private long id, until;
    private int round;
    private static int alive;  // instances: the last one leaves nothing behind
    private long tryUntil;
    private BroadcastReceiver end;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        getWindow().setHideOverlayWindows(true);
        end = new BroadcastReceiver() {
            @Override
            public void onReceive(Context c, Intent i) {
                if (account.equals(i.getStringExtra(Connect.ACCOUNT)) && id == i.getLongExtra(Connect.ID, 0)) finish();
            }
        };
        registerReceiver(end, new IntentFilter(Connect.END), Context.RECEIVER_NOT_EXPORTED);
        alive++;
        if (saved != null) {
            id = saved.getLong(Connect.ID);
            pressed = saved.getBoolean("pressed");
        }
        ServiceWorkerController.getInstance().setServiceWorkerClient(new ServiceWorkerClient() {
            @Override
            public WebResourceResponse shouldInterceptRequest(WebResourceRequest r) {
                return site != null && Sites.part(site, r.getUrl().toString()) ? null : no();
            }
        });
        begin(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        begin(intent);
    }

    private void begin(Intent i) {
        until = i.getLongExtra(Connect.UNTIL, 0);
        long left = until - SystemClock.elapsedRealtime(), number = i.getLongExtra(Connect.ID, 0);
        String name = i.getStringExtra(Connect.ACCOUNT), address = i.getStringExtra(Connect.EMAIL);
        Sites.Site s = Sites.get(name);
        if (s == null || !Sites.email(address) || left <= 0) {
            finish();
            return;
        }
        if (web != null && id == number && account.equals(name)) return;  // it is open already
        if (id != number) pressed = filled = false;
        site = s;
        account = name;
        email = address;
        id = number;
        handler.removeCallbacksAndMessages(null);
        handler.postDelayed(over, left);
        draw();
        int mine = ++round;
        wipe(() -> {
            if (web == null || mine != round) return;
            tryUntil = SystemClock.elapsedRealtime() + TRY;
            web.loadUrl(site.start());
            if (pressed) yours();
            else handler.postDelayed(() -> step(mine), STEP);
        });
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        out.putLong(Connect.ID, id);
        out.putBoolean("pressed", pressed);
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (until <= SystemClock.elapsedRealtime()) finish();  // (the handler's clock stops while the phone sleeps)
    }

    private void draw() {
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setBackgroundColor(Ui.background(this));
        col.setOnApplyWindowInsetsListener((v, insets) -> {
            Insets x = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
            v.setPadding(x.left, x.top, x.right, x.bottom);
            return WindowInsets.CONSUMED;
        });
        int light = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
        LinearLayout top = new LinearLayout(this);
        top.setOrientation(LinearLayout.VERTICAL);
        int pad = Ui.dp(this, 14);
        top.setPadding(pad, Ui.dp(this, 8), pad, Ui.dp(this, 8));
        Ui.add(top, "Connect " + site.title() + "  ·  " + site.host(), 18, Ui.text(this));
        state = Ui.small(top, "Opening the page for " + email + "…");
        Ui.button(top, "Close", false, v -> finish());
        col.addView(top, Ui.FULL, Ui.WRAP);
        drop();
        web = make();
        col.addView(web, new LinearLayout.LayoutParams(Ui.FULL, 0, 1));
        setContentView(col);
        getWindow().getInsetsController().setSystemBarsAppearance(Ui.dark(this) ? 0 : light, light);
    }

    @SuppressLint("SetJavaScriptEnabled")
    private WebView make() {
        WebView w = new WebView(this);
        WebSettings s = w.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setGeolocationEnabled(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setSupportMultipleWindows(false);
        s.setJavaScriptCanOpenWindowsAutomatically(false);
        CookieManager.getInstance().setAcceptThirdPartyCookies(w, false);
        w.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS);
        w.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                String url = r.getUrl().toString();
                return r.isForMainFrame() ? !Sites.page(site, url) : !frame(url);
            }

            @Override
            public WebResourceResponse shouldInterceptRequest(WebView v, WebResourceRequest r) {
                String url = r.getUrl().toString();
                boolean ok = r.isForMainFrame() ? Sites.page(site, url) : Sites.part(site, url) || url.startsWith("data:") || url.startsWith("blob:");
                return ok ? null : no();
            }

            @Override
            public void onPageStarted(WebView v, String url, android.graphics.Bitmap icon) {
                if (v == web && !Sites.page(site, url) && !"about:blank".equals(url)) finish();
            }

            @Override
            public void onReceivedSslError(WebView v, SslErrorHandler h, android.net.http.SslError e) {
                h.cancel();
            }

            @Override
            public boolean onRenderProcessGone(WebView v, RenderProcessGoneDetail d) {
                finish();
                return true;
            }
        });
        w.setWebChromeClient(new WebChromeClient() {  // permissions, files and windows: none
            @Override
            public boolean onJsAlert(WebView v, String url, String text, JsResult r) {
                r.cancel();
                return true;
            }

            @Override
            public boolean onJsConfirm(WebView v, String url, String text, JsResult r) {
                r.cancel();
                return true;
            }

            @Override
            public boolean onJsPrompt(WebView v, String url, String text, String value, JsPromptResult r) {
                r.cancel();
                return true;
            }
        });
        return w;
    }

    private static WebResourceResponse no() {
        return new WebResourceResponse("text/plain", "utf-8", 403, "Not needed here", Map.of(), new ByteArrayInputStream(new byte[0]));
    }

    private boolean frame(String url) {
        return Sites.part(site, url) || url.startsWith("about:");
    }

    private void yours() {
        state.setText("Asked for the email to " + email + ". If nothing happens, enter it on the page again.");
    }

    /** Fills in the email and presses the button, once. After that (or when the page is not as known) it is the owner's. */
    private void step(int mine) {
        WebView w = web;
        if (w == null || mine != round || isFinishing() || pressed) return;
        if (SystemClock.elapsedRealtime() > tryUntil) {
            state.setText("Enter " + email + " on the page and continue.");
            return;
        }
        String url = w.getUrl();
        if (url == null || !Sites.page(site, url)) {
            handler.postDelayed(() -> step(mine), STEP);
            return;
        }
        w.evaluateJavascript(Sites.script(site, email, !filled), said -> {
            if (w != web || mine != round || isFinishing() || pressed) return;
            if ("\"filled\"".equals(said)) filled = true;
            if ("\"ready\"".equals(said)) {
                pressed = true;  // before: whatever comes of the press, there is no second one
                w.evaluateJavascript(Sites.press(site, email), null);
                state.setText("Asked for the email to " + email + ". If the page asks whether you are a person, answer here. This closes by itself "
                        + "when Ampi has it; don't open its link. If nothing happens, press the page's button.");
            } else {
                handler.postDelayed(() -> step(mine), STEP);
            }
        });
    }

    /** No cookies or storage of any visit. */
    private static void wipe(Runnable then) {
        WebStorage.getInstance().deleteAllData();
        CookieManager.getInstance().removeAllCookies(b -> {
            CookieManager.getInstance().flush();
            if (then != null) then.run();
        });
    }

    private void drop() {
        WebView w = web;
        web = null;
        if (w == null) return;
        w.stopLoading();
        w.clearCache(true);
        if (w.getParent() instanceof android.view.ViewGroup g) g.removeView(w);
        w.destroy();
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        unregisterReceiver(end);
        drop();
        if (--alive == 0) wipe(null);
        super.onDestroy();
    }
}
