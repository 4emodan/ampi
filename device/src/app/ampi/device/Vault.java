package app.ampi.device;

import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Rect;
import android.os.Bundle;
import android.os.SystemClock;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;
import java.io.ByteArrayOutputStream;
import java.math.BigInteger;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyPairGenerator;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.Principal;
import java.security.PrivateKey;
import java.security.SecureRandom;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.security.spec.ECGenParameterSpec;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.Date;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import javax.net.ssl.KeyManager;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLEngine;
import javax.net.ssl.SSLEngineResult;
import javax.net.ssl.SSLException;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509ExtendedKeyManager;
import javax.net.ssl.X509ExtendedTrustManager;
import javax.security.auth.x500.X500Principal;
import org.json.JSONException;
import org.json.JSONObject;

/** The owner's saved login, typed into an app on this phone (docs/COMPANION.md, "Signing in to an app on Ampi's phone").
 *
 * The login comes from ampi-signin on the server through TLS 1.3 that only the two of them can read: its records travel
 * inside ordinary requests ({"cmd":"vault"}), so the hub computer, adb and the Wi-Fi carry only what they can't open. This
 * app is the TLS client: its key is in the phone's keystore, and the server's certificate is the one pinned once
 * (`ampi-phone hands-pair`; only while none is pinned, and forgetting it is a button on this phone).
 *
 * Inside, one request per channel. What gets typed where is decided here, at that moment, and by nothing else: the app
 * in front is one of APPS, really from its maker (its signing certificate), nothing of another app over it, and the
 * fields are a plain sign-in form of the app itself (not in a web page shown inside it). */
final class Vault {
    private static final String KEY = "ampi-signin-channel";
    private static final String PREFS = "vault";
    private static final long CHANNEL_MS = 60_000;
    private static final long CODE_MS = 10 * 60_000;
    private static final int MAX_FRAME = 4096;
    private static final int MAX_TLS = 16_384;

    /** name -> package and the SHA-256 of its signing certificates (the current one, and the one it rotated from). */
    private static final Map<String, App> APPS = Map.of(
            "instagram", new App("com.instagram.android", "Instagram",
                    "3a10c50c18ba937506c2875e9047be74f8fd8b86fae2ff9feaa50a81fcb4c014",
                    "5f3e50f435583c9ae626302a71f7340044087a7e2c60adacfc254205a993e305"),
            "threads", new App("com.instagram.barcelona", "Threads",
                    "8f38da6b4dc34b1900353bde4630043198cbe3ef7214151f86679cd000c90500",
                    "5367570bad488d8da6a0fab78d9766a1a4c23c3c70fac0ad2e91c8f0bd58b432"));
    private static final List<String> LOG_IN = List.of("Log in", "Log In", "Login", "Log into");
    private static final List<String> SEND_CODE = List.of("Next", "Confirm", "Continue", "Submit");
    /** A code never goes in where the screen speaks of these (a net, not a wall). */
    private static final List<String> DANGER = List.of("new password", "change password", "change your password", "reset password",
            "new email", "change email", "new phone", "change phone", "add phone", "payment", "pay ", "card", "delete", "remove account",
            "deactivate", "transfer");

    record App(String pkg, String name, String... certs) {}

    private final Hands s;
    private String ch = "";
    private long since;
    private SSLEngine engine;
    private ByteBuffer netIn = ByteBuffer.allocate(0);
    private final ByteArrayOutputStream plainIn = new ByteArrayOutputStream();
    private boolean answered;
    private final Map<String, Long> filled = new HashMap<>();  // package -> when a login went in (elapsedRealtime)

    Vault(Hands s) {
        this.s = s;
    }

    static final class No extends Exception {
        final String code;

        No(String code) {
            super(code, null, false, false);
            this.code = code;
        }
    }

    // --- pairing ----------------------------------------------------------------------------------------------------------

    /** This phone's certificate for the channel (made the first time). */
    synchronized JSONObject cert() throws JSONException, No {
        try {
            return new JSONObject().put("cert", Base64.encodeToString(certificate().getEncoded(), Base64.NO_WRAP))
                    .put("pinned", pin().length > 0);
        } catch (GeneralSecurityException e) {
            throw new No("failed");
        }
    }

    /** ampi-signin's certificate, proposed: it counts only once the owner taps "Matches" on this phone's own screen
     * (VaultActivity, which Ampi can't press: Abilities never acts in this app), after comparing the code there with the
     * one the server printed. A pinned one is replaced the same way. */
    synchronized JSONObject pin(String b64) throws JSONException, No {
        byte[] der;
        try {
            der = Base64.decode(b64, Base64.DEFAULT);
            java.security.cert.CertificateFactory.getInstance("X.509").generateCertificate(new java.io.ByteArrayInputStream(der));
        } catch (IllegalArgumentException | CertificateException e) {
            throw new No("bad_request");
        }
        if (der.length < 100 || der.length > 4096) throw new No("bad_request");
        prefs(s).edit().putString("pending", Base64.encodeToString(der, Base64.NO_WRAP)).commit();
        String code;
        try {
            code = code(s, "pending");
        } catch (GeneralSecurityException e) {
            throw new No("failed");
        }
        s.startActivity(new android.content.Intent(s, VaultActivity.class)
                .addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK | android.content.Intent.FLAG_ACTIVITY_CLEAR_TASK));
        return new JSONObject().put("code", code);
    }

    /** The owner's answer on this phone. */
    static void confirm(Context c, boolean matches) {
        SharedPreferences p = prefs(c);
        String pending = p.getString("pending", "");
        SharedPreferences.Editor e = p.edit().remove("pending");
        if (matches && !pending.isEmpty()) e.putString("pin", pending);
        e.commit();
    }

    static boolean replacing(Context c) {
        return !prefs(c).getString("pin", "").isEmpty();
    }

    /** What the owner compares with the terminal: over both certificates (as ampi_phone/hands.py pair_code). */
    static String code(Context c, String which) throws GeneralSecurityException {
        byte[] signin = Base64.decode(prefs(c).getString(which, ""), Base64.DEFAULT);
        if (signin.length == 0) return "";
        String text = "ampi-hands-v1\n" + hex(sha256(signin)) + "\n" + hex(sha256(certificate().getEncoded())) + "\n";
        String b32 = base32(sha256(text.getBytes(StandardCharsets.US_ASCII))).substring(0, 20);
        return b32.substring(0, 5) + " " + b32.substring(5, 10) + " " + b32.substring(10, 15) + " " + b32.substring(15, 20);
    }

    private static SharedPreferences prefs(Context c) {
        return c.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    private byte[] pin() {
        return Base64.decode(prefs(s).getString("pin", ""), Base64.DEFAULT);
    }

    private static KeyStore store() throws GeneralSecurityException {
        try {
            KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
            ks.load(null);
            return ks;
        } catch (java.io.IOException e) {
            throw new GeneralSecurityException(e);
        }
    }

    private static X509Certificate certificate() throws GeneralSecurityException {
        KeyStore ks = store();
        if (!(ks.getCertificate(KEY) instanceof X509Certificate)) {
            SecureRandom random = new SecureRandom();
            KeyPairGenerator g = KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, "AndroidKeyStore");
            g.initialize(new KeyGenParameterSpec.Builder(KEY, KeyProperties.PURPOSE_SIGN)
                    .setAlgorithmParameterSpec(new ECGenParameterSpec("secp256r1"))
                    .setDigests(KeyProperties.DIGEST_NONE, KeyProperties.DIGEST_SHA256)
                    .setCertificateSubject(new X500Principal("CN=ampi-device-hands"))
                    .setCertificateSerialNumber(new BigInteger(64, random).add(BigInteger.ONE))
                    .setCertificateNotBefore(Date.from(Instant.parse("2020-01-01T00:00:00Z")))
                    .setCertificateNotAfter(Date.from(Instant.parse("2049-01-01T00:00:00Z")))
                    .build());
            g.generateKeyPair();
        }
        if (ks.getCertificate(KEY) instanceof X509Certificate c) return c;
        throw new GeneralSecurityException("no key");
    }

    // --- the channel ------------------------------------------------------------------------------------------------------

    /** {"ch","new"?,"tls"} -> {"tls"}: what the server sent goes in, what this side says comes out. */
    synchronized JSONObject step(JSONObject r) throws JSONException, No {
        String id = r.getString("ch");
        if (!id.matches("[0-9a-f]{16}")) throw new No("bad_request");
        long now = SystemClock.elapsedRealtime();
        if (r.optBoolean("new")) {
            end();
            byte[] server = pin();
            if (server.length == 0) throw new No("no_pin");
            try {
                engine = context(server).createSSLEngine();
                engine.setUseClientMode(true);
                engine.setEnabledProtocols(new String[] {"TLSv1.3"});
                engine.beginHandshake();
            } catch (GeneralSecurityException | SSLException e) {
                end();
                throw new No("failed");
            }
            ch = id;
            since = now;
        } else if (engine == null || !ch.equals(id) || now - since > CHANNEL_MS) {
            end();
            throw new No("no_channel");
        }
        byte[] in;
        try {
            in = Base64.decode(r.optString("tls", ""), Base64.DEFAULT);
        } catch (IllegalArgumentException e) {
            end();
            throw new No("bad_request");
        }
        if (in.length > MAX_TLS || netIn.remaining() + in.length > 2 * MAX_TLS) {
            end();
            throw new No("bad_request");
        }
        ByteBuffer more = ByteBuffer.allocate(netIn.remaining() + in.length);
        more.put(netIn).put(in).flip();
        netIn = more;
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        try {
            pump(out);
            if (!answered && engine.getHandshakeStatus() == SSLEngineResult.HandshakeStatus.NOT_HANDSHAKING) {
                JSONObject req = frame();
                if (req != null) {
                    answered = true;
                    JSONObject answer = answer(req);
                    req = null;
                    byte[] body = answer.toString().getBytes(StandardCharsets.UTF_8);
                    wrap(ByteBuffer.wrap(ByteBuffer.allocate(4 + body.length).putInt(body.length).put(body).array()), out);
                    engine.closeOutbound();
                    pump(out);
                }
            }
        } catch (SSLException e) {
            end();
            throw new No("untrusted");  // (also anything else TLS refused; ampi-signin sees which)
        }
        byte[] said = out.toByteArray();
        if (said.length > MAX_TLS) {
            end();
            throw new No("failed");
        }
        if (answered && engine.isOutboundDone()) end();
        return new JSONObject().put("tls", Base64.encodeToString(said, Base64.NO_WRAP));
    }

    private void end() {
        if (engine != null) {
            try {
                engine.closeInbound();
            } catch (SSLException ignored) {
            }
            engine.closeOutbound();
        }
        engine = null;
        ch = "";
        netIn = ByteBuffer.allocate(0);
        Arrays.fill(plainIn.toByteArray(), (byte) 0);
        plainIn.reset();
        answered = false;
    }

    private void pump(ByteArrayOutputStream out) throws SSLException {
        for (int i = 0; i < 64; i++) {
            switch (engine.getHandshakeStatus()) {
                case NEED_TASK -> {
                    for (Runnable t = engine.getDelegatedTask(); t != null; t = engine.getDelegatedTask()) t.run();
                    continue;
                }
                case NEED_WRAP -> {
                    if (wrap(ByteBuffer.allocate(0), out)) continue;
                    return;
                }
                default -> {
                    if (!netIn.hasRemaining() || !unwrap()) {
                        if (engine.getHandshakeStatus() == SSLEngineResult.HandshakeStatus.NEED_WRAP) continue;
                        return;
                    }
                }
            }
        }
        throw new SSLException("too many steps");
    }

    private boolean wrap(ByteBuffer src, ByteArrayOutputStream out) throws SSLException {
        ByteBuffer packet = ByteBuffer.allocate(engine.getSession().getPacketBufferSize());
        SSLEngineResult r = engine.wrap(src, packet);
        out.write(packet.array(), 0, packet.position());
        return r.getStatus() == SSLEngineResult.Status.OK && (packet.position() > 0 || r.bytesConsumed() > 0);
    }

    /** One record; false when more bytes are needed. */
    private boolean unwrap() throws SSLException {
        ByteBuffer plain = ByteBuffer.allocate(engine.getSession().getApplicationBufferSize());
        SSLEngineResult r = engine.unwrap(netIn, plain);
        if (plain.position() > 0) {
            if (plainIn.size() + plain.position() > MAX_FRAME + 4) throw new SSLException("too long");
            plainIn.write(plain.array(), 0, plain.position());
            Arrays.fill(plain.array(), (byte) 0);
        }
        return r.getStatus() == SSLEngineResult.Status.OK && (r.bytesConsumed() > 0 || r.bytesProduced() > 0);
    }

    private JSONObject frame() {
        byte[] got = plainIn.toByteArray();
        try {
            if (got.length < 4) return null;
            int n = ByteBuffer.wrap(got, 0, 4).getInt();
            if (n <= 0 || n > MAX_FRAME) return new JSONObject();
            if (got.length < 4 + n) return null;
            return new JSONObject(new String(got, 4, n, StandardCharsets.UTF_8));
        } catch (JSONException e) {
            return new JSONObject();
        } finally {
            Arrays.fill(got, (byte) 0);
        }
    }

    private static SSLContext context(byte[] server) throws GeneralSecurityException {
        KeyStore ks = store();
        X509Certificate cert = certificate();
        if (!(ks.getKey(KEY, null) instanceof PrivateKey key)) throw new GeneralSecurityException("no key");
        SSLContext ctx = SSLContext.getInstance("TLSv1.3");
        ctx.init(new KeyManager[] {new OneKey(key, cert)}, new TrustManager[] {new Pin(server)}, null);
        return ctx;
    }

    // --- typing it in -----------------------------------------------------------------------------------------------------

    private JSONObject answer(JSONObject req) throws JSONException {
        try {
            String op = req.optString("op");
            App app = APPS.get(req.optString("app"));
            if (app == null) throw new No("bad_request");
            boolean pressed = switch (op) {
                case "fill" -> fill(app, req.getString("user"), req.getString("secret"), req.optBoolean("press"));
                case "code" -> code(app, req.getString("code"), req.optBoolean("press"));
                default -> throw new No("bad_request");
            };
            return new JSONObject().put("ok", true).put("pressed", pressed);
        } catch (No e) {
            return new JSONObject().put("ok", false).put("error", e.code);
        } catch (JSONException e) {
            return new JSONObject().put("ok", false).put("error", "bad_request");
        }
    }

    /** The login screen: exactly a user name field, a password field and one "Log in" button of the app itself, no web
     * page anywhere in the window, nothing that speaks of changing the account. Typed in and pressed in one go (a login
     * left in a field could be shown with the field's eye; see guarded()). */
    private boolean fill(App app, String user, String secret, boolean pressWanted) throws No {
        AccessibilityNodeInfo root = front(app);
        Form f = form(root);
        if (f.web || f.passwords.size() != 1 || f.others.size() != 1 || f.buttons(LOG_IN).size() != 1) throw new No("form");
        if (f.danger()) throw new No("danger");
        AccessibilityNodeInfo userField = f.others.get(0), password = f.passwords.get(0);
        int window = root.getWindowId();
        if (!set(userField, user)) throw new No("not_set");
        Form again = form(same(app, window));
        if (!again.sameAs(f)) throw new No("form");
        if (!set(password, secret)) {
            set(password, "");
            throw new No("not_set");
        }
        filled.put(app.pkg(), SystemClock.elapsedRealtime());
        secretIds.put(app.pkg(), password.getViewIdResourceName() == null ? "" : password.getViewIdResourceName());
        userField.refresh();
        CharSequence t = userField.getText();
        Form last = form(same(app, window));
        List<AccessibilityNodeInfo> button = last.buttons(LOG_IN);
        if (t == null || !user.equals(t.toString()) || !last.sameAs(f) || button.size() != 1
                || !button.get(0).performAction(AccessibilityNodeInfo.ACTION_CLICK)) {
            set(password, "");
            throw new No("not_set");
        }
        return true;
    }

    /** A code: only within 10 minutes after a login went into the same app, into its one short field for digits on a screen
     * that asks for a code (not a message box, a search, a comment), with nothing about changing the account. */
    private boolean code(App app, String code, boolean press) throws No {
        Long when = filled.get(app.pkg());
        if (when == null || SystemClock.elapsedRealtime() - when > CODE_MS) throw new No("too_late");
        AccessibilityNodeInfo root = front(app);
        Form f = form(root);
        if (f.web || !f.passwords.isEmpty() || f.others.size() != 1 || !codeField(f.others.get(0))
                || !f.text.contains("code")) throw new No("no_field");
        if (f.danger()) throw new No("danger");
        int window = root.getWindowId();
        if (!set(f.others.get(0), code)) throw new No("not_set");
        if (!press) return false;
        List<AccessibilityNodeInfo> button = form(same(app, window)).buttons(SEND_CODE);
        return button.size() == 1 && button.get(0).performAction(AccessibilityNodeInfo.ACTION_CLICK);
    }

    private static boolean codeField(AccessibilityNodeInfo n) {
        int type = n.getInputType();
        int max = n.getMaxTextLength();
        boolean digits = (type & android.text.InputType.TYPE_MASK_CLASS) == android.text.InputType.TYPE_CLASS_NUMBER;
        return !n.isMultiLine() && (digits || max >= 4 && max <= 10);
    }

    /** What is on the app's screen, read once. */
    private static final class Form {
        final List<AccessibilityNodeInfo> passwords = new ArrayList<>(), others = new ArrayList<>(), clickable = new ArrayList<>();
        final List<String> ids = new ArrayList<>();
        boolean web;
        String text = "";

        List<AccessibilityNodeInfo> buttons(List<String> labels) {
            List<AccessibilityNodeInfo> out = new ArrayList<>();
            for (AccessibilityNodeInfo n : clickable) if (labels.contains(Vault.label(n))) out.add(n);
            return out;
        }

        boolean danger() {
            for (String d : DANGER) if (text.contains(d)) return true;
            return false;
        }

        boolean sameAs(Form o) {
            return !o.web && !web && ids.equals(o.ids) && passwords.size() == o.passwords.size() && others.size() == o.others.size();
        }
    }

    private static Form form(AccessibilityNodeInfo root) {
        Form f = new Form();
        StringBuilder text = new StringBuilder();
        walk(root, f, text, 0);
        f.text = text.toString().toLowerCase(Locale.ROOT);
        return f;
    }

    private static void walk(AccessibilityNodeInfo n, Form f, StringBuilder text, int depth) {
        if (n == null || depth > 80) return;
        if (isWeb(n)) f.web = true;  // a page of anyone's, shown inside the app: nothing goes in while one is there
        if (n.isVisibleToUser()) {
            if (n.isEditable()) {
                (n.isPassword() ? f.passwords : f.others).add(n);
                f.ids.add((n.isPassword() ? "p:" : "e:") + n.getViewIdResourceName());
            } else {
                if (n.getText() != null && text.length() < 20_000) text.append(n.getText()).append('\n');
                if (n.getContentDescription() != null && text.length() < 20_000) text.append(n.getContentDescription()).append('\n');
            }
            if (n.isClickable() && n.isEnabled()) f.clickable.add(n);
        }
        for (int i = 0; i < n.getChildCount(); i++) walk(n.getChild(i), f, text, depth + 1);
    }

    /** A clickable element's own words, or its children's (a button with a text inside). */
    private static String label(AccessibilityNodeInfo n) {
        CharSequence t = n.getText() != null && n.getText().length() > 0 ? n.getText() : n.getContentDescription();
        if (t != null && t.length() > 0) return t.toString().trim();
        for (int i = 0; i < n.getChildCount(); i++) {
            AccessibilityNodeInfo k = n.getChild(i);
            if (k != null && k.getText() != null && k.getText().length() > 0) return k.getText().toString().trim();
        }
        return "";
    }

    /** The app's window is still the one (same window, still in front, nothing over it). */
    private AccessibilityNodeInfo same(App app, int window) throws No {
        AccessibilityNodeInfo root = front(app);
        if (root.getWindowId() != window) throw new No("form");
        return root;
    }

    // --- after a login went in --------------------------------------------------------------------------------------------

    private final Map<String, String> secretIds = new HashMap<>();  // package -> the password field's resource id
    private static final long GUARD_MS = 30_000;

    /** Whether `pkg` shows a field the login went into that still has something in it: then Ampi may not touch, read or
     * take a picture of that app's screen (the field's eye would show the password). After 30 s it is emptied instead:
     * a sign-in that didn't go through leaves nothing behind. Called by Abilities before every reading and acting. */
    synchronized boolean guarded(String pkg) {
        Long when = filled.get(pkg);
        if (when == null || SystemClock.elapsedRealtime() - when > CODE_MS) return false;
        List<AccessibilityNodeInfo> full = secretFields(pkg);
        if (full.isEmpty()) return false;
        if (SystemClock.elapsedRealtime() - when < GUARD_MS) return true;
        boolean left = false;
        for (AccessibilityNodeInfo n : full) if (!set(n, "")) left = true;
        return left || !secretFields(pkg).isEmpty();
    }

    /** guarded() for every app a login went into lately that has a window on the screen. */
    synchronized boolean anyGuarded() {
        for (String pkg : new ArrayList<>(filled.keySet())) if (guarded(pkg)) return true;
        return false;
    }

    private List<AccessibilityNodeInfo> secretFields(String pkg) {
        List<AccessibilityNodeInfo> out = new ArrayList<>();
        if (android.os.Build.VERSION.SDK_INT >= 34) s.clearCache();
        for (AccessibilityWindowInfo w : s.getWindows()) {
            AccessibilityNodeInfo root = w.getRoot();
            if (root == null || root.getPackageName() == null || !pkg.equals(root.getPackageName().toString())) continue;
            secrets(root, secretIds.getOrDefault(pkg, ""), out, 0);
        }
        return out;
    }

    private static void secrets(AccessibilityNodeInfo n, String id, List<AccessibilityNodeInfo> out, int depth) {
        if (n == null || depth > 80) return;
        boolean secretField = n.isPassword() || !id.isEmpty() && id.equals(n.getViewIdResourceName());
        if (secretField && n.isEditable() && n.getText() != null && n.getText().length() > 0) out.add(n);
        for (int i = 0; i < n.getChildCount(); i++) secrets(n.getChild(i), id, out, depth + 1);
    }

    /** The app's own window, in front: its package, its maker's signature, and no other app's window over it; nothing on
     * the phone that could keep what is typed (an autofill service, a keyboard that isn't the system's own). */
    private AccessibilityNodeInfo front(App app) throws No {
        if (!genuine(app)) throw new No("not_genuine");
        if (!quiet()) throw new No("listeners");
        if (android.os.Build.VERSION.SDK_INT >= 34) s.clearCache();
        List<AccessibilityWindowInfo> ws = new ArrayList<>(s.getWindows());
        ws.sort(Comparator.comparingInt(AccessibilityWindowInfo::getLayer).reversed());
        for (AccessibilityWindowInfo w : ws) {
            int type = w.getType();
            if (type == AccessibilityWindowInfo.TYPE_INPUT_METHOD || type == AccessibilityWindowInfo.TYPE_SPLIT_SCREEN_DIVIDER) continue;
            AccessibilityNodeInfo root = w.getRoot();
            String pkg = root == null || root.getPackageName() == null ? "" : root.getPackageName().toString();
            if (type == AccessibilityWindowInfo.TYPE_SYSTEM && "com.android.systemui".equals(pkg)) {
                Rect b = new Rect();
                w.getBoundsInScreen(b);
                if (b.height() < 300) continue;  // the status and navigation bars
                throw new No("covered");  // a panel pulled down, a dialog of the system
            }
            if (type != AccessibilityWindowInfo.TYPE_APPLICATION || !app.pkg().equals(pkg)) throw new No(pkg.equals(app.pkg()) ? "covered" : "not_front");
            if (!w.isActive() && !w.isFocused()) throw new No("not_front");
            return root;
        }
        throw new No("not_front");
    }

    private boolean genuine(App app) {
        PackageManager pm = s.getPackageManager();
        for (String c : app.certs()) {
            if (pm.hasSigningCertificate(app.pkg(), unhex(c), PackageManager.CERT_INPUT_SHA256)) return true;
        }
        return false;
    }

    /** No autofill service, and the keyboard in use is one that came with the phone (Admin sets both; checked here too:
     * adb could change them). */
    private boolean quiet() {
        android.content.ContentResolver cr = s.getContentResolver();
        String autofill = android.provider.Settings.Secure.getString(cr, "autofill_service");
        // The setting keeps naming a service after DISALLOW_AUTOFILL (Admin.setUp); the restriction turns it off all the same.
        boolean noAutofill = s.getSystemService(android.os.UserManager.class)
                .hasUserRestriction(android.os.UserManager.DISALLOW_AUTOFILL);
        if (!noAutofill && autofill != null && !autofill.isEmpty()) return false;
        String ime = android.provider.Settings.Secure.getString(cr, android.provider.Settings.Secure.DEFAULT_INPUT_METHOD);
        if (ime == null || !ime.contains("/")) return false;
        try {
            int flags = s.getPackageManager().getApplicationInfo(ime.substring(0, ime.indexOf('/')), 0).flags;
            return (flags & android.content.pm.ApplicationInfo.FLAG_SYSTEM) != 0;
        } catch (PackageManager.NameNotFoundException e) {
            return false;
        }
    }

    private static boolean isWeb(AccessibilityNodeInfo n) {
        CharSequence c = n.getClassName();
        return c != null && (c.toString().endsWith("WebView") || c.toString().startsWith("org.chromium."));
    }

    private static boolean set(AccessibilityNodeInfo n, String value) {
        Bundle b = new Bundle();
        b.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, value);
        boolean done = n.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, b);
        b.clear();
        return done;
    }

    // --- small things -----------------------------------------------------------------------------------------------------

    private static byte[] sha256(byte[] b) throws GeneralSecurityException {
        return MessageDigest.getInstance("SHA-256").digest(b);
    }

    private static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder();
        for (byte x : b) sb.append(String.format("%02x", x));
        return sb.toString();
    }

    private static byte[] unhex(String h) {
        byte[] out = new byte[h.length() / 2];
        for (int i = 0; i < out.length; i++) out[i] = (byte) Integer.parseInt(h.substring(2 * i, 2 * i + 2), 16);
        return out;
    }

    private static String base32(byte[] b) {
        String abc = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
        StringBuilder out = new StringBuilder();
        int buf = 0, bits = 0;
        for (byte x : b) {
            buf = (buf << 8) | (x & 0xff);
            bits += 8;
            while (bits >= 5) {
                out.append(abc.charAt((buf >> (bits - 5)) & 31));
                bits -= 5;
            }
        }
        if (bits > 0) out.append(abc.charAt((buf << (5 - bits)) & 31));
        return out.toString();
    }

    private static final class OneKey extends X509ExtendedKeyManager {
        private final PrivateKey key;
        private final X509Certificate cert;

        OneKey(PrivateKey key, X509Certificate cert) {
            this.key = key;
            this.cert = cert;
        }

        @Override public String chooseClientAlias(String[] types, Principal[] issuers, Socket s) { return KEY; }
        @Override public String chooseEngineClientAlias(String[] types, Principal[] issuers, SSLEngine e) { return KEY; }
        @Override public String[] getClientAliases(String type, Principal[] issuers) { return new String[] {KEY}; }
        @Override public X509Certificate[] getCertificateChain(String a) { return new X509Certificate[] {cert}; }
        @Override public PrivateKey getPrivateKey(String a) { return key; }
        @Override public String[] getServerAliases(String type, Principal[] issuers) { return null; }
        @Override public String chooseServerAlias(String type, Principal[] issuers, Socket s) { return null; }
    }

    /** Exactly one server: the pinned ampi-signin. */
    private static final class Pin extends X509ExtendedTrustManager {
        private final byte[] server;

        Pin(byte[] server) {
            this.server = server.clone();
        }

        private void check(X509Certificate[] chain) throws CertificateException {
            if (server.length == 0 || chain == null || chain.length == 0 || !Arrays.equals(chain[0].getEncoded(), server)) {
                throw new CertificateException("not the pinned sign-in service");
            }
        }

        @Override public void checkServerTrusted(X509Certificate[] c, String t) throws CertificateException { check(c); }
        @Override public void checkServerTrusted(X509Certificate[] c, String t, Socket s) throws CertificateException { check(c); }
        @Override public void checkServerTrusted(X509Certificate[] c, String t, SSLEngine e) throws CertificateException { check(c); }
        @Override public void checkClientTrusted(X509Certificate[] c, String t) throws CertificateException { throw new CertificateException(); }
        @Override public void checkClientTrusted(X509Certificate[] c, String t, Socket s) throws CertificateException { throw new CertificateException(); }
        @Override public void checkClientTrusted(X509Certificate[] c, String t, SSLEngine e) throws CertificateException { throw new CertificateException(); }
        @Override public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
    }
}
