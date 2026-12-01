package app.ampi.companion;

import java.io.Closeable;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.Socket;
import java.net.SocketException;
import java.util.Arrays;

import javax.net.ssl.SSLSocket;

/**
 * The connection to the gateway after its pinned TLS: an SSLSocket straight over TCP, or, through the Ampi relay, a TLS
 * engine (Tls) inside the relay's own TLS. Closing it ends it all; its timeout is the one of the socket underneath.
 * One thread reads and writes at a time.
 */
final class Conn implements Closeable {
    final InputStream in;
    final OutputStream out;
    private final Socket socket;
    private final Closeable end;

    private Conn(InputStream in, OutputStream out, Socket socket, Closeable end) {
        this.in = in;
        this.out = out;
        this.socket = socket;
        this.end = end;
    }

    static Conn of(SSLSocket s) throws IOException {
        return new Conn(s.getInputStream(), s.getOutputStream(), s, s);
    }

    static Conn over(Tls t, Socket outer) {
        OutputStream o = new OutputStream() {
            @Override
            public void write(int b) throws IOException {
                t.write(new byte[] {(byte) b});
            }

            @Override
            public void write(byte[] b, int off, int len) throws IOException {
                t.write(Arrays.copyOfRange(b, off, off + len));
            }
        };
        return new Conn(t.input(), o, outer, () -> {
            try {
                t.close();
            } finally {
                outer.close();
            }
        });
    }

    void setSoTimeout(int ms) throws SocketException {
        socket.setSoTimeout(ms);
    }

    @Override
    public void close() throws IOException {
        end.close();
    }
}
