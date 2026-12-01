package app.ampi.companion;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.security.GeneralSecurityException;
import java.util.Arrays;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

/** Connecting to the paired server's gateway: directly, or through the Ampi relay (Relay, docs/RELAY.md). */
final class Link {
    private Link() {}

    /** TLS with the pinned server over {@code raw} (which the caller can close to end it). */
    static Conn connect(Config cfg, Socket raw) throws IOException, GeneralSecurityException {
        if (cfg.relay().isEmpty()) {
            raw.connect(new InetSocketAddress(cfg.host(), cfg.port()), 15_000);
            raw.setTcpNoDelay(true);
            SSLSocket s = (SSLSocket) Keys.context(cfg.alias(), cfg.server()).getSocketFactory()
                    .createSocket(raw, cfg.host(), cfg.port(), true);
            s.setEnabledProtocols(new String[] {"TLSv1.3"});
            s.setSoTimeout(20_000);
            s.startHandshake();
            return Conn.of(s);
        }
        Socket outer = Relay.open(raw, cfg.relay(), cfg.box(), (SSLSocketFactory) SSLSocketFactory.getDefault(),
                HttpsURLConnection.getDefaultHostnameVerifier());
        // The same TLS as directly, but as an engine over the relay's streams, not an SSLSocket on top of the relay's:
        // Android's would use the TCP socket's file descriptor underneath and skip the relay's TLS.
        Tls t = new Tls(Keys.context(cfg.alias(), cfg.server()), outer.getInputStream(), outer.getOutputStream());
        if (!Arrays.equals(t.peer(), cfg.server())) {
            t.close();
            throw new IOException("this is not the paired server");
        }
        return Conn.over(t, outer);
    }

    /** TLS 1.3: the server's refusal of this phone only shows at the first read, so nothing counts before "welcome". */
    static JSONObject welcome(Conn s) throws IOException {
        String f = Frames.read(s.in);
        JSONObject w;
        try {
            w = f == null ? new JSONObject() : new JSONObject(f);
        } catch (JSONException e) {
            throw new IOException("bad message");
        }
        if (!"welcome".equals(w.optString("t"))) throw new IOException("the server doesn't accept this phone");
        if (w.optInt("proto") != 1) throw new IOException("the server speaks another version: update the app");
        return w;
    }
}
