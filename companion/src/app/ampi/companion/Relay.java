package app.ampi.companion;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.regex.Pattern;

import javax.net.ssl.HostnameVerifier;
import javax.net.ssl.SSLParameters;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

/**
 * Through the Ampi relay (docs/RELAY.md): its own TLS, checked as any website's, then one line each way; what follows is the
 * server's own TLS, which the relay only passes on. No Android in here: tested on the desktop (RelayTest).
 */
final class Relay {
    static final Pattern ADDRESS = Pattern.compile("[A-Za-z0-9.-]{1,253}:[0-9]{1,5}");
    static final Pattern BOX = Pattern.compile("[a-z2-7]{20}");
    private static final Pattern OK = Pattern.compile("\\{\\s*\"ok\"\\s*:\\s*true\\s*}");

    private Relay() {}

    /** The socket the server's TLS goes over. {@code raw} ends it all when closed. */
    static Socket open(Socket raw, String relay, String box, SSLSocketFactory factory, HostnameVerifier names) throws IOException {
        return open(raw, relay, box, factory, names, false);
    }

    /** {@code pair}: pairing by QR code (the box joins this to `ampi-phone pair`, not to its gateway). */
    static Socket open(Socket raw, String relay, String box, SSLSocketFactory factory, HostnameVerifier names, boolean pair)
            throws IOException {
        if (!ADDRESS.matcher(relay).matches() || !BOX.matcher(box).matches()) throw new IOException("no relay set up");
        int colon = relay.lastIndexOf(':');
        String host = relay.substring(0, colon);
        int port = Integer.parseInt(relay.substring(colon + 1));
        raw.connect(new InetSocketAddress(host, port), 15_000);
        raw.setTcpNoDelay(true);
        SSLSocket outer = (SSLSocket) factory.createSocket(raw, host, port, true);
        SSLParameters p = outer.getSSLParameters();
        p.setEndpointIdentificationAlgorithm("HTTPS");  // the relay's name, as for any website
        outer.setSSLParameters(p);
        outer.setSoTimeout(20_000);
        outer.startHandshake();
        if (!names.verify(host, outer.getSession())) throw new IOException("that isn't the relay (its certificate is for another name)");
        OutputStream out = outer.getOutputStream();
        out.write(("{\"v\":1,\"phone\":\"" + box + "\"" + (pair ? ",\"pair\":true" : "") + "}\n").getBytes(StandardCharsets.UTF_8));
        out.flush();
        String answer = line(outer.getInputStream());
        if (!OK.matcher(answer).matches()) {
            throw new IOException(answer.contains("\"busy\"") ? "the relay is busy for Ampi's box" : "Ampi's box isn't connected to the relay");
        }
        return outer;
    }

    /** One line, read byte by byte: nothing after it may be taken from the stream. */
    static String line(InputStream in) throws IOException {
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        while (true) {
            int c = in.read();
            if (c < 0) throw new IOException("the relay closed the connection");
            if (c == '\n') return b.toString(StandardCharsets.UTF_8);
            if (b.size() >= 512) throw new IOException("the relay answered oddly");
            b.write(c);
        }
    }
}
