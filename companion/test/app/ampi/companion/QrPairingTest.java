package app.ampi.companion;

import java.io.FileInputStream;
import java.net.Socket;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;

import javax.net.ssl.SSLContext;
import javax.net.ssl.TrustManagerFactory;

/** The app's QR pairing against `ampi-phone pair` through the relay (run by tests/test_pairing.py): QR RELAY.CRT PHONE.CRT [no]. */
final class QrPairingTest {
    public static void main(String[] a) throws Exception {
        CertificateFactory cf = CertificateFactory.getInstance("X.509");
        KeyStore relayTrust = KeyStore.getInstance(KeyStore.getDefaultType());
        relayTrust.load(null, null);
        try (var f = new FileInputStream(a[1])) {
            relayTrust.setCertificateEntry("relay", cf.generateCertificate(f));
        }
        TrustManagerFactory tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        tmf.init(relayTrust);
        SSLContext outer = SSLContext.getInstance("TLS");
        outer.init(null, tmf.getTrustManagers(), null);
        byte[] mine;
        try (var f = new FileInputStream(a[2])) {
            mine = cf.generateCertificate(f).getEncoded();
        }
        QrPairing.Offer o = QrPairing.parse(a[0]);
        if (o == null) {
            System.out.println("not an offer");
            return;
        }
        try (Socket raw = new Socket(); QrPairing p = QrPairing.open(o, mine, raw, outer.getSocketFactory(), (h, s) -> true)) {
            System.out.println("code " + Texts.pairCode(p.server, mine, p.signin).substring(0, 11));
            String r = p.confirm(a.length < 4);
            System.out.println(r == null ? "paired" : "error " + r);
        } catch (java.io.IOException | java.security.GeneralSecurityException e) {
            System.out.println("error " + e.getMessage());
        }
    }
}
