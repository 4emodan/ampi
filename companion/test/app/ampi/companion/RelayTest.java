package app.ampi.companion;

import java.io.ByteArrayInputStream;
import java.io.FileInputStream;
import java.net.Socket;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.Arrays;

import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.TrustManager;
import javax.net.ssl.TrustManagerFactory;
import javax.net.ssl.X509TrustManager;

/** The phone through the relay to a server (run by tests/test_relay.py): RELAY BOX RELAY.CRT P12 SERVER.CRT. */
final class RelayTest {
    public static void main(String[] a) throws Exception {
        CertificateFactory cf = CertificateFactory.getInstance("X.509");
        KeyStore relayTrust = KeyStore.getInstance(KeyStore.getDefaultType());
        relayTrust.load(null, null);
        try (var f = new FileInputStream(a[2])) {
            relayTrust.setCertificateEntry("relay", cf.generateCertificate(f));
        }
        TrustManagerFactory tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        tmf.init(relayTrust);
        SSLContext outer = SSLContext.getInstance("TLS");
        outer.init(null, tmf.getTrustManagers(), null);

        KeyStore ks = KeyStore.getInstance("PKCS12");
        try (var f = new FileInputStream(a[3])) {
            ks.load(f, "test".toCharArray());
        }
        KeyManagerFactory keys = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
        keys.init(ks, "test".toCharArray());
        byte[] pinned;
        try (var f = new FileInputStream(a[4])) {
            pinned = cf.generateCertificate(new ByteArrayInputStream(f.readAllBytes())).getEncoded();
        }
        SSLContext inner = SSLContext.getInstance("TLSv1.3");
        inner.init(keys.getKeyManagers(), new TrustManager[] {new X509TrustManager() {
            @Override public void checkClientTrusted(X509Certificate[] c, String t) { throw new IllegalStateException(); }
            @Override public void checkServerTrusted(X509Certificate[] c, String t) throws java.security.cert.CertificateException {
                if (!Arrays.equals(c[0].getEncoded(), pinned)) throw new java.security.cert.CertificateException("another server");
            }
            @Override public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
        }}, null);
        try (Socket raw = new Socket()) {
            Socket under = Relay.open(raw, a[0], a[1], outer.getSocketFactory());
            SSLSocket s = (SSLSocket) inner.getSocketFactory().createSocket(under, "ampi-box", 1, true);
            s.setEnabledProtocols(new String[] {"TLSv1.3"});
            s.setSoTimeout(20_000);
            s.startHandshake();
            // Echoes frames until the other side ends.
            for (String f = Frames.read(s.getInputStream()); f != null; f = Frames.read(s.getInputStream())) {
                s.getOutputStream().write(Frames.bytes(f));
                s.getOutputStream().flush();
            }
            System.out.println("goodbye");
        } catch (java.io.IOException e) {
            System.out.println("error " + e.getMessage());
        }
    }
}
