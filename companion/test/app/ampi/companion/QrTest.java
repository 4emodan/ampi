package app.ampi.companion;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.Arrays;
import java.util.Random;

/**
 * Tests for QrDecode: GF(256), Reed-Solomon, format and version info, codeword tables, whole matrices
 * from a small test encoder, and rendered camera-like images. Prints "ok".
 * "QrTest pgm FILE..." decodes binary PGM (P5) files instead and prints one line per file.
 */
final class QrTest {
    private static int failures;

    public static void main(String[] a) throws Exception {
        if (a.length > 0 && a[0].equals("pgm")) {
            for (int i = 1; i < a.length; i++) System.out.println(decodePgm(Files.readAllBytes(Paths.get(a[i]))));
            return;
        }
        gf();
        reedSolomon();
        format();
        version();
        tables();
        matrices();
        images();
        garbage();
        if (failures > 0) {
            System.out.println(failures + " failure(s)");
            System.exit(1);
        }
        System.out.println("ok");
    }

    private static void check(boolean ok, String what) {
        if (!ok) {
            failures++;
            System.out.println("FAIL " + what);
        }
    }

    // ---------- GF(256), computed independently by shift-and-add ----------

    static int gmul(int a, int b) {
        int r = 0;
        while (b != 0) {
            if ((b & 1) != 0) r ^= a;
            b >>= 1;
            a <<= 1;
            if ((a & 0x100) != 0) a ^= 0x11D;
        }
        return r;
    }

    static int alpha(int i) {
        int v = 1;
        for (int k = 0; k < i; k++) v = gmul(v, 2);
        return v;
    }

    private static void gf() {
        boolean ok = true;
        for (int x = 0; x < 256; x++)
            for (int y = 0; y < 256; y++) {
                ok &= QrDecode.mul(x, y) == gmul(x, y);
                if (y != 0) ok &= QrDecode.div(gmul(x, y), y) == x;
            }
        check(ok, "GF(256) mul/div");
        check(alpha(255) == 1 && alpha(8) == 0x1D, "alpha powers");
    }

    // ---------- Reed-Solomon ----------

    /** Data followed by EC codewords; generator (x - a^0)...(x - a^(ec-1)). */
    static int[] rsEncode(int[] data, int ec) {
        int[] g = {1}; // highest power first
        for (int i = 0; i < ec; i++) {
            int[] ng = new int[g.length + 1];
            int r = alpha(i);
            for (int j = 0; j < g.length; j++) {
                ng[j] ^= g[j];
                ng[j + 1] ^= gmul(g[j], r);
            }
            g = ng;
        }
        int[] rem = new int[ec];
        for (int d : data) {
            int f = d ^ rem[0];
            System.arraycopy(rem, 1, rem, 0, ec - 1);
            rem[ec - 1] = 0;
            for (int j = 0; j < ec; j++) rem[j] ^= gmul(g[j + 1], f);
        }
        int[] out = Arrays.copyOf(data, data.length + ec);
        System.arraycopy(rem, 0, out, data.length, ec);
        return out;
    }

    private static int[] corrupt(int[] cw, int errors, Random rnd) {
        int[] c = cw.clone();
        boolean[] used = new boolean[c.length];
        for (int k = 0; k < errors; k++) {
            int p;
            do p = rnd.nextInt(c.length); while (used[p]);
            used[p] = true;
            c[p] ^= 1 + rnd.nextInt(255);
        }
        return c;
    }

    private static void reedSolomon() {
        Random rnd = new Random(7);
        int[][] shapes = {{19, 7}, {16, 10}, {13, 13}, {9, 17}, {34, 10}, {15, 22}, {15, 28}, {116, 30}, {12, 24}, {43, 26}};
        for (int[] sh : shapes) {
            int t = sh[1] / 2;
            boolean fixed = true, refused = true;
            for (int trial = 0; trial < 30; trial++) {
                int[] data = new int[sh[0]];
                for (int i = 0; i < data.length; i++) data[i] = rnd.nextInt(256);
                int[] cw = rsEncode(data, sh[1]);
                for (int e = 0; e <= t; e++) {
                    int[] c = corrupt(cw, e, rnd);
                    fixed &= QrDecode.rsCorrect(c, sh[1]) && Arrays.equals(c, cw);
                }
                for (int e : new int[] {t + 1, t + 2, sh[1]}) refused &= !QrDecode.rsCorrect(corrupt(cw, e, rnd), sh[1]);
            }
            check(fixed, "RS corrects up to " + t + " errors in (" + (sh[0] + sh[1]) + "," + sh[0] + ")");
            check(refused, "RS refuses more than " + t + " errors in (" + (sh[0] + sh[1]) + "," + sh[0] + ")");
        }
    }

    // ---------- Format and version info (BCH tables built here from the spec's codes) ----------

    static int bch(int value, int poly, int deg) {
        int r = value << deg;
        for (int i = 31; i >= deg; i--) if ((r >> i & 1) != 0) r ^= poly << (i - deg);
        return value << deg | r;
    }

    static int formatWord(int level, int mask) { // level 0..3 = L, M, Q, H
        int ind = new int[] {1, 0, 3, 2}[level];
        return bch(ind << 3 | mask, 0x537, 10) ^ 0x5412;
    }

    private static void format() {
        check(formatWord(1, 0) == 0b101010000010010, "format M/0");
        check(formatWord(0, 0) == 0b111011111000100, "format L/0");
        check(formatWord(0, 1) == 0b111001011110011, "format L/1");
        check(formatWord(0, 7) == 0b110100101110110, "format L/7");
        check(formatWord(2, 0) == 0b011010101011111, "format Q/0");
        check(formatWord(3, 0) == 0b001011010001001, "format H/0");
        Random rnd = new Random(3);
        boolean ok = true;
        int minDist = 99;
        for (int lv = 0; lv < 4; lv++)
            for (int mask = 0; mask < 8; mask++) {
                int w = formatWord(lv, mask), want = (lv ^ 1) << 3 | mask;
                ok &= QrDecode.FORMAT[want] == w;
                for (int e = 0; e <= 3; e++)
                    for (int trial = 0; trial < 20; trial++)
                        ok &= QrDecode.decodeFormat(flip(w, e, 15, rnd), flip(w, 3, 15, rnd)) == want
                                && QrDecode.decodeFormat(flip(w, e, 15, rnd), flip(w, e, 15, rnd)) == want;
                for (int lv2 = 0; lv2 < 4; lv2++)
                    for (int m2 = 0; m2 < 8; m2++)
                        if (lv2 != lv || m2 != mask) minDist = Math.min(minDist, Integer.bitCount(w ^ formatWord(lv2, m2)));
            }
        check(ok, "format decode with up to 3 bit errors, all 32 values");
        check(minDist == 7, "format code distance 7 (got " + minDist + ")");
    }

    private static int flip(int w, int bits, int len, Random rnd) {
        int m = 0;
        while (Integer.bitCount(m) < bits) m |= 1 << rnd.nextInt(len);
        return w ^ m;
    }

    private static void version() {
        check(bch(7, 0x1F25, 12) == 0b000111110010010100, "version 7 word");
        check(bch(8, 0x1F25, 12) == 0x085BC && bch(10, 0x1F25, 12) == 0x0A4D3, "version 8, 10 words");
        check(bch(40, 0x1F25, 12) == 0x28C69, "version 40 word");
        Random rnd = new Random(4);
        boolean ok = true;
        for (int v = 7; v <= 40; v++) {
            int w = bch(v, 0x1F25, 12);
            ok &= QrDecode.VERSION[v] == w;
            for (int e = 0; e <= 3; e++)
                for (int trial = 0; trial < 20; trial++)
                    ok &= QrDecode.decodeVersion(flip(w, e, 18, rnd), flip(w, 3, 18, rnd)) == v
                            && QrDecode.decodeVersion(flip(w, e, 18, rnd), flip(w, e, 18, rnd)) == v;
        }
        check(ok, "version decode with up to 3 bit errors, versions 7..40");
    }

    // ---------- Codeword tables ----------

    private static void tables() {
        int[] totals = {26, 44, 70, 100, 134, 172, 196, 242, 292, 346, 404, 466, 532, 581, 655, 733, 815, 901, 991, 1085};
        for (int v = 1; v <= 20; v++) {
            int n = 17 + 4 * v, free = 0;
            boolean[][] f = QrDecode.functionMask(v);
            for (boolean[] row : f) for (boolean b : row) if (!b) free++;
            int rem = v == 1 ? 0 : v <= 6 ? 7 : v <= 13 ? 0 : 3;
            check(free == totals[v - 1] * 8 + rem, "data modules of version " + v);
            for (int lv = 0; lv < 4; lv++) {
                int[] e = QrDecode.ecInfo(v, lv);
                check((e[1] + e[3]) * e[0] + e[1] * e[2] + e[3] * e[4] == totals[v - 1], "codewords v" + v + " level " + lv);
                check(e[3] == 0 || e[4] == e[2] + 1, "group 2 is one longer, v" + v + " level " + lv);
            }
            int[] al = QrDecode.ALIGN[v - 1];
            check(v == 1 || (al[0] == 6 && al[al.length - 1] == n - 7), "alignment positions v" + v);
        }
    }

    // ---------- A small encoder for round trips ----------

    static final String ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:";

    private static void put(StringBuilder sb, int value, int len) {
        for (int i = len - 1; i >= 0; i--) sb.append((value >> i & 1) != 0 ? '1' : '0');
    }

    /** segs: mode (1 numeric, 2 alphanumeric, 4 byte), text, ... ; errors: codeword errors per block. */
    static boolean[][] encode(int v, int level, int mask, int errors, Random rnd, Object... segs) {
        int cls = v <= 9 ? 0 : 1;
        StringBuilder sb = new StringBuilder();
        for (int s = 0; s < segs.length; s += 2) {
            int mode = (Integer) segs[s];
            String t = (String) segs[s + 1];
            put(sb, mode, 4);
            if (mode == 1) {
                put(sb, t.length(), cls == 0 ? 10 : 12);
                int i = 0;
                for (; i + 3 <= t.length(); i += 3) put(sb, Integer.parseInt(t.substring(i, i + 3)), 10);
                if (t.length() - i == 2) put(sb, Integer.parseInt(t.substring(i)), 7);
                if (t.length() - i == 1) put(sb, Integer.parseInt(t.substring(i)), 4);
            } else if (mode == 2) {
                put(sb, t.length(), cls == 0 ? 9 : 11);
                int i = 0;
                for (; i + 2 <= t.length(); i += 2) put(sb, ALNUM.indexOf(t.charAt(i)) * 45 + ALNUM.indexOf(t.charAt(i + 1)), 11);
                if (i < t.length()) put(sb, ALNUM.indexOf(t.charAt(i)), 6);
            } else {
                byte[] b = t.getBytes(StandardCharsets.UTF_8);
                put(sb, b.length, cls == 0 ? 8 : 16);
                for (byte x : b) put(sb, x & 0xff, 8);
            }
        }
        int[] e = QrDecode.ecInfo(v, level);
        int ec = e[0], g1 = e[1], d1 = e[2], g2 = e[3], d2 = e[4], cap = g1 * d1 + g2 * d2;
        if (sb.length() > cap * 8) throw new IllegalArgumentException("too long");
        put(sb, 0, Math.min(4, cap * 8 - sb.length()));
        while (sb.length() % 8 != 0) sb.append('0');
        for (int pad = 0xEC; sb.length() < cap * 8; pad ^= 0xEC ^ 0x11) put(sb, pad, 8);
        int[] data = new int[cap];
        for (int i = 0; i < cap; i++) data[i] = Integer.parseInt(sb.substring(i * 8, i * 8 + 8), 2);

        int nb = g1 + g2;
        int[][] blocks = new int[nb][];
        for (int b = 0, p = 0; b < nb; b++) {
            int dl = b < g1 ? d1 : d2;
            blocks[b] = corrupt(rsEncode(Arrays.copyOfRange(data, p, p + dl), ec), errors, rnd);
            p += dl;
        }
        int[] all = new int[cap + nb * ec];
        int q = 0;
        for (int i = 0; i < Math.max(d1, d2); i++) for (int b = 0; b < nb; b++) if (i < (b < g1 ? d1 : d2)) all[q++] = blocks[b][i];
        for (int i = 0; i < ec; i++) for (int b = 0; b < nb; b++) all[q++] = blocks[b][(b < g1 ? d1 : d2) + i];

        int n = 17 + 4 * v;
        boolean[][] m = new boolean[n][n];
        for (int[] o : new int[][] {{0, 0}, {n - 7, 0}, {0, n - 7}})
            for (int y = 0; y < 7; y++) for (int x = 0; x < 7; x++) m[o[1] + y][o[0] + x] = Math.max(Math.abs(x - 3), Math.abs(y - 3)) != 2;
        for (int i = 8; i < n - 8; i++) m[6][i] = m[i][6] = i % 2 == 0;
        int[] al = QrDecode.ALIGN[v - 1];
        for (int cy : al) for (int cx : al) {
            if ((cx == 6 && cy == 6) || (cx == 6 && cy == n - 7) || (cx == n - 7 && cy == 6)) continue;
            for (int y = -2; y <= 2; y++) for (int x = -2; x <= 2; x++) m[cy + y][cx + x] = Math.max(Math.abs(x), Math.abs(y)) != 1;
        }
        m[n - 8][8] = true;
        int fw = formatWord(level, mask);
        int[][] pos1 = {{0, 8}, {1, 8}, {2, 8}, {3, 8}, {4, 8}, {5, 8}, {7, 8}, {8, 8}, {8, 7}, {8, 5}, {8, 4}, {8, 3}, {8, 2}, {8, 1}, {8, 0}};
        for (int k = 0; k < 15; k++) {
            boolean b = (fw >> (14 - k) & 1) != 0;
            m[pos1[k][1]][pos1[k][0]] = b;
            if (k < 7) m[n - 1 - k][8] = b;
            else m[8][n - 15 + k] = b;
        }
        if (v >= 7) {
            int vw = bch(v, 0x1F25, 12);
            for (int k = 0; k < 18; k++) {
                boolean b = (vw >> k & 1) != 0;
                m[k / 3][n - 11 + k % 3] = b;
                m[n - 11 + k % 3][k / 3] = b;
            }
        }
        boolean[][] fn = QrDecode.functionMask(v);
        int bit = 0;
        boolean up = true;
        for (int x = n - 1; x > 0; x -= 2) {
            if (x == 6) x = 5;
            for (int k = 0; k < n; k++) {
                int y = up ? n - 1 - k : k;
                for (int c = 0; c < 2; c++) {
                    if (fn[y][x - c]) continue;
                    boolean d = bit < all.length * 8 && (all[bit >> 3] >> (7 - (bit & 7)) & 1) != 0;
                    bit++;
                    m[y][x - c] = d ^ QrDecode.maskBit(mask, y, x - c);
                }
            }
            up = !up;
        }
        return m;
    }

    static String randomText(Random rnd, int len) {
        String chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789:/?=&-_.~";
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < len; i++) sb.append(chars.charAt(rnd.nextInt(chars.length())));
        return sb.toString();
    }

    static int byteCapacity(int v, int level) {
        int[] e = QrDecode.ecInfo(v, level);
        return e[1] * e[2] + e[3] * e[4] - (v <= 9 ? 2 : 3);
    }

    private static void matrices() {
        Random rnd = new Random(11);
        int bad = 0;
        for (int v = 1; v <= 20; v++)
            for (int lv = 0; lv < 4; lv++)
                for (int mask = 0; mask < 8; mask++) {
                    String text = randomText(rnd, rnd.nextInt(byteCapacity(v, lv) + 1));
                    int t = QrDecode.ecInfo(v, lv)[0] / 2;
                    if (!text.equals(QrDecode.decodeMatrix(encode(v, lv, mask, t, rnd, 4, text)))) {
                        bad++;
                        if (bad < 5) System.out.println("  matrix v" + v + " level " + lv + " mask " + mask);
                    }
                }
        check(bad == 0, "all versions 1-20, levels and masks with max correctable errors per block (" + bad + " bad)");
        int refused = 0;
        for (int i = 0; i < 20; i++) {
            int v = 1 + rnd.nextInt(20), lv = rnd.nextInt(4);
            String text = randomText(rnd, byteCapacity(v, lv));
            if (QrDecode.decodeMatrix(encode(v, lv, i % 8, QrDecode.ecInfo(v, lv)[0] / 2 + 1, rnd, 4, text)) == null) refused++;
        }
        check(refused == 20, "too many errors refused (" + refused + "/20)");
        String mixed = "Grüße, мир! ✓";
        boolean[][] m = encode(5, 1, 3, 0, rnd, 1, "0123456789012", 2, "HELLO WORLD $%*+-./:", 4, mixed, 1, "7", 2, "A");
        check(("0123456789012HELLO WORLD $%*+-./:" + mixed + "7A").equals(QrDecode.decodeMatrix(m)), "multiple segments, UTF-8");
        m = encode(12, 2, 6, 0, rnd, 1, "31415926535897932384626", 4, "pi");
        check("31415926535897932384626pi".equals(QrDecode.decodeMatrix(m)), "numeric + byte, version 12");
        // Damage format copy 1 badly; copy 2 still reads.
        m = encode(3, 0, 4, 0, rnd, 4, "format");
        for (int i = 0; i <= 5; i++) m[8][i] = !m[8][i];
        check("format".equals(QrDecode.decodeMatrix(m)), "format from second copy");
        check(QrDecode.decodeMatrix(new boolean[25][21]) == null && QrDecode.decodeMatrix(new boolean[101][101]) == null
                && QrDecode.decodeMatrix(new boolean[0][0]) == null && QrDecode.decodeMatrix(new boolean[21][21]) == null,
                "bad matrices give null");
    }

    // ---------- Rendered images ----------

    /** Draws the code into a w x h frame: centre, module size, rotation, keystone, light-on-dark, uneven light, noise. */
    static byte[] render(boolean[][] m, int w, int h, double cx, double cy, double mod, double deg, double keystone,
                         boolean invert, Random rnd) {
        int n = m.length;
        double s = n * mod, a = Math.toRadians(deg);
        double[] corners = {-s / 2, -s / 2, s / 2, -s / 2, s / 2, s / 2, -s / 2, s / 2};
        for (int i = 0; i < 8; i += 2) {
            double x = corners[i], y = corners[i + 1] * (1 + keystone * corners[i] / s);
            corners[i] = cx + x * Math.cos(a) - y * Math.sin(a);
            corners[i + 1] = cy + x * Math.sin(a) + y * Math.cos(a);
        }
        double[] toModule = QrDecode.quadToQuad(corners, new double[] {0, 0, n, 0, n, n, 0, n});
        byte[] img = new byte[w * h];
        double[] p = new double[2];
        for (int y = 0; y < h; y++)
            for (int x = 0; x < w; x++) {
                int darkCount = 0;
                for (int sy = 0; sy < 2; sy++)
                    for (int sx = 0; sx < 2; sx++) {
                        QrDecode.map(toModule, x + 0.25 + 0.5 * sx, y + 0.25 + 0.5 * sy, p);
                        boolean d = p[0] >= 0 && p[1] >= 0 && p[0] < n && p[1] < n && m[(int) p[1]][(int) p[0]];
                        if (d != invert) darkCount++;
                    }
                double light = 100 + 140.0 * x / w, dark = 15 + 45.0 * y / h;
                double val = dark + (light - dark) * (4 - darkCount) / 4 + rnd.nextGaussian() * 6;
                img[y * w + x] = (byte) Math.max(0, Math.min(255, (int) val));
            }
        return img;
    }

    private static void images() {
        Random rnd = new Random(5);
        // version, level, mask, module px, degrees, keystone, inverted
        double[][] cases = {
            {1, 0, 0, 8, 0, 0, 0}, {2, 1, 3, 6, 30, 0.1, 0}, {3, 2, 5, 5, 90, 0, 0}, {4, 3, 7, 5, 180, -0.15, 0},
            {5, 2, 1, 5, 217, 0.05, 0}, {7, 1, 2, 5, 10, 0.1, 0}, {10, 0, 6, 4, -45, 0, 0}, {14, 3, 4, 5, 5, 0.08, 0},
            {20, 1, 1, 5, 3, 0, 0}, {20, 0, 2, 4.5, 45, 0.05, 0}, {3, 1, 0, 6, 15, 0, 1}, {6, 0, 5, 3, 0, 0, 0},
            {8, 2, 3, 6, 300, -0.1, 1}, {2, 0, 4, 2.5, 60, 0, 0},
        };
        long time = 0;
        int runs = 0;
        for (double[] c : cases) {
            int v = (int) c[0], lv = (int) c[1];
            String text = randomText(rnd, Math.min(byteCapacity(v, lv), 40 + rnd.nextInt(200)));
            boolean[][] m = encode(v, lv, (int) c[2], 0, rnd, 4, text);
            int w = 1280, h = 720;
            byte[] img = render(m, w, h, w / 2.0 + 37, h / 2.0 - 11, c[3], c[4], c[5], c[6] != 0, rnd);
            long t0 = System.nanoTime();
            String got = QrDecode.decode(img, w, h, w);
            time += System.nanoTime() - t0;
            runs++;
            check(text.equals(got), "image v" + v + " level " + lv + " mask " + (int) c[2] + " module " + c[3]
                    + " rotated " + c[4] + (c[6] != 0 ? " inverted" : ""));
        }
        // Row stride wider than the width, code off-centre.
        boolean[][] m = encode(4, 1, 2, 0, rnd, 4, "stride");
        byte[] img = render(m, 700, 480, 250, 200, 5, 20, 0, false, rnd);
        byte[] wide = new byte[480 * 720];
        for (int y = 0; y < 480; y++) System.arraycopy(img, y * 700, wide, y * 720, 700);
        check("stride".equals(QrDecode.decode(wide, 700, 480, 720)), "row stride");
        System.err.println("QrTest: average decode " + time / runs / 1_000_000 + " ms per 1280x720 frame");
    }

    private static void garbage() {
        Random rnd = new Random(9);
        boolean ok = QrDecode.decode(null, 640, 480, 640) == null && QrDecode.decode(new byte[10], 640, 480, 640) == null
                && QrDecode.decode(new byte[100], 10, 10, 10) == null && QrDecode.decode(new byte[640 * 480], 640, 480, 600) == null
                && QrDecode.decode(new byte[640 * 480], -640, 480, 640) == null;
        for (int i = 0; i < 6; i++) {
            byte[] b = new byte[640 * 480];
            if (i < 4) rnd.nextBytes(b);
            else Arrays.fill(b, (byte) (i == 4 ? 0 : 255));
            ok &= QrDecode.decode(b, 640, 480, 640) == null;
        }
        check(ok, "garbage input gives null");
    }

    // ---------- PGM ----------

    static String decodePgm(byte[] f) {
        int[] pos = {0};
        if (!"P5".equals(token(f, pos))) return null;
        int w = Integer.parseInt(token(f, pos)), h = Integer.parseInt(token(f, pos)), max = Integer.parseInt(token(f, pos));
        pos[0]++; // single whitespace before the pixels
        if (max > 255 || f.length - pos[0] < w * h) return null;
        return QrDecode.decode(Arrays.copyOfRange(f, pos[0], pos[0] + w * h), w, h, w);
    }

    private static String token(byte[] f, int[] pos) {
        while (pos[0] < f.length) {
            if (f[pos[0]] == '#') while (pos[0] < f.length && f[pos[0]] != '\n') pos[0]++;
            else if (Character.isWhitespace(f[pos[0]])) pos[0]++;
            else break;
        }
        int start = pos[0];
        while (pos[0] < f.length && !Character.isWhitespace(f[pos[0]])) pos[0]++;
        return new String(f, start, pos[0] - start, StandardCharsets.US_ASCII);
    }
}
