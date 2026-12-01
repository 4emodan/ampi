package app.ampi.companion;

import java.io.ByteArrayOutputStream;
import java.io.Closeable;
import java.io.IOException;
import java.io.InputStream;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.util.Base64;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import javax.net.ssl.HostnameVerifier;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLEngine;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509ExtendedTrustManager;

/**
 * Pairing by QR code (docs/COMPANION.md): the QR names the relay, the box, a SHA-256 of the box's certificate and a one-time
 * ticket. Through the relay, a TLS pinned to that hash; then the ticket and this phone's certificate, and the box's answer.
 * No Android in here: tested on the desktop (RelayTest).
 */
final class QrPairing implements Closeable {
    record Offer(String relay, String box, byte[] serverHash, String ticket) {}

    private static final Pattern TEXT = Pattern.compile(
            "AMPI3\\|([A-Za-z0-9.-]{1,253}:[0-9]{1,5})\\|([a-z2-7]{20})\\|([A-Za-z0-9_-]{43})\\|([A-Za-z0-9_-]{22})");
    private static final Pattern OK = Pattern.compile("\\{\\s*\"ok\"\\s*:\\s*true\\s*,\\s*\"signin\"\\s*:\\s*\"([A-Za-z0-9+/=]{0,8000})\"\\s*}");
    private static final Pattern PAIRED = Pattern.compile("\\{\\s*\"paired\"\\s*:\\s*true\\s*}");
    private static final Pattern ERROR = Pattern.compile("\"error\"\\s*:\\s*\"((?:[^\"\\\\]|\\\\.){0,300})\"");

    /** The QR's text, or null if it isn't an Ampi pairing code. */
    static Offer parse(String text) {
        if (text == null) return null;
        Matcher m = TEXT.matcher(text.trim());
        if (!m.matches()) return null;
        return new Offer(m.group(1), m.group(2), Base64.getUrlDecoder().decode(m.group(3)), m.group(4));
    }

    final byte[] server;  // the box's certificate (its hash is the QR's)
    final byte[] signin;  // the sign-in service's, or empty
    private final Tls tls;
    private final Socket outer;

    private QrPairing(byte[] server, byte[] signin, Tls tls, Socket outer) {
        this.server = server;
        this.signin = signin;
        this.tls = tls;
        this.outer = outer;
    }

    /** Through the relay to the box's pairing; {@code mine} is this phone's new certificate. */
    static QrPairing open(Offer o, byte[] mine, Socket raw, SSLSocketFactory relayTls, HostnameVerifier names)
            throws IOException, GeneralSecurityException {
        Socket outer = Relay.open(raw, o.relay(), o.box(), relayTls, names, true);
        try {
            SSLContext ctx = SSLContext.getInstance("TLSv1.3");
            ctx.init(null, new TrustManager[] {new HashPin(o.serverHash())}, null);
            Tls t = new Tls(ctx, outer.getInputStream(), outer.getOutputStream());
            byte[] server = t.peer();
            if (!MessageDigest.isEqual(sha256(server), o.serverHash())) throw new IOException("that isn't Ampi's box");
            t.write(("{\"v\":3,\"t\":\"" + o.ticket() + "\",\"cert\":\"" + Base64.getEncoder().encodeToString(mine) + "\"}\n")
                    .getBytes(StandardCharsets.UTF_8));
            outer.setSoTimeout(30_000);
            String answer = line(t.input());
            Matcher m = OK.matcher(answer);
            if (!m.matches()) throw new IOException(error(answer, "the box didn't take this code (it works once: start again on the box)"));
            return new QrPairing(server, Base64.getDecoder().decode(m.group(1)), t, outer);
        } catch (IOException | GeneralSecurityException | RuntimeException e) {
            outer.close();
            throw e;
        }
    }

    /** The owner's answer here; null once the box has added this phone, else why not. Waits for the box's own yes. */
    String confirm(boolean yes) throws IOException {
        tls.write(("{\"confirm\":" + yes + "}\n").getBytes(StandardCharsets.UTF_8));
        if (!yes) return "cancelled";
        outer.setSoTimeout(600_000);
        String answer = line(tls.input());
        return PAIRED.matcher(answer).matches() ? null : error(answer, "the box didn't pair this phone");
    }

    private static String error(String answer, String otherwise) {
        Matcher m = ERROR.matcher(answer);
        return m.find() ? Texts.line(m.group(1).replace("\\\"", "\""), 200) : otherwise;
    }

    private static String line(InputStream in) throws IOException {
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        while (true) {
            int c = in.read();
            if (c < 0) throw new IOException("the box ended the pairing");
            if (c == '\n') return b.toString(StandardCharsets.UTF_8);
            if (b.size() >= 16_384) throw new IOException("the box answered oddly");
            b.write(c);
        }
    }

    static byte[] sha256(byte[] b) {
        try {
            return MessageDigest.getInstance("SHA-256").digest(b);
        } catch (java.security.NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    @Override
    public void close() throws IOException {
        try {
            tls.close();
        } finally {
            outer.close();
        }
    }

    /** The box's certificate must hash to the QR's. */
    static final class HashPin extends X509ExtendedTrustManager {
        private final byte[] hash;

        HashPin(byte[] hash) {
            this.hash = hash.clone();
        }

        private void check(X509Certificate[] chain) throws CertificateException {
            if (hash.length != 32 || chain == null || chain.length == 0 || !MessageDigest.isEqual(sha256(chain[0].getEncoded()), hash)) {
                throw new CertificateException("that isn't Ampi's box");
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
