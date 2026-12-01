package app.ampi.companion;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;

/**
 * A small QR code reader for camera frames: model 2, versions 1-20, all EC levels and masks,
 * numeric, alphanumeric and byte segments (text read as UTF-8). Written from ISO/IEC 18004.
 * Steps: local threshold, finder patterns, version and alignment pattern, perspective sampling,
 * then format info, unmasking, Reed-Solomon and segment parsing.
 */
final class QrDecode {
    private QrDecode() {}

    static final int MAX_VERSION = 20;

    /** Text of a QR code in an 8-bit grayscale image, or null. Never throws. */
    static String decode(byte[] luma, int width, int height, int rowStride) {
        try {
            if (luma == null || width < 21 || height < 21 || rowStride < width
                    || (long) width * height > 50_000_000L
                    || (long) (height - 1) * rowStride + width > luma.length) return null;
            Bin img = new Bin(binarize(luma, width, height, rowStride), width, height);
            String s = scan(img);
            if (s != null) return s;
            // Maybe light on dark (e.g. a terminal with a dark background): try once inverted.
            boolean[] d = img.d;
            for (int i = 0; i < d.length; i++) d[i] = !d[i];
            return scan(img);
        } catch (RuntimeException e) {
            return null;
        }
    }

    // ===================== Thresholding =====================

    /** Binary image, true = dark. */
    static final class Bin {
        final boolean[] d;
        final int w, h;
        Bin(boolean[] d, int w, int h) { this.d = d; this.w = w; this.h = h; }
        boolean in(int x, int y) { return x >= 0 && y >= 0 && x < w && y < h; }
        boolean at(int x, int y) { return d[y * w + x]; }
    }

    /** Local threshold: per 8x8 block a black level, smoothed over the 5x5 neighbouring blocks. */
    static boolean[] binarize(byte[] y, int w, int h, int stride) {
        final int B = 8;
        int bw = (w + B - 1) / B, bh = (h + B - 1) / B;
        int[] level = new int[bw * bh];
        for (int by = 0; by < bh; by++) {
            for (int bx = 0; bx < bw; bx++) {
                int x0 = bx * B, y0 = by * B, x1 = Math.min(x0 + B, w), y1 = Math.min(y0 + B, h);
                int min = 255, max = 0, sum = 0;
                for (int yy = y0; yy < y1; yy++) {
                    int o = yy * stride;
                    for (int xx = x0; xx < x1; xx++) {
                        int v = y[o + xx] & 0xff;
                        sum += v;
                        if (v < min) min = v;
                        if (v > max) max = v;
                    }
                }
                int lv;
                if (max - min > 24) {
                    lv = sum / ((x1 - x0) * (y1 - y0));
                } else {
                    // Flat block: light, unless darker than the level of the blocks above and to the left.
                    lv = min / 2;
                    if (bx > 0 && by > 0) {
                        int nb = (level[(by - 1) * bw + bx] + 2 * level[by * bw + bx - 1]
                                + level[(by - 1) * bw + bx - 1]) / 4;
                        if (min < nb) lv = nb;
                    }
                }
                level[by * bw + bx] = lv;
            }
        }
        boolean[] out = new boolean[w * h];
        for (int by = 0; by < bh; by++) {
            for (int bx = 0; bx < bw; bx++) {
                int sum = 0, cnt = 0;
                for (int j = Math.max(0, by - 2); j <= Math.min(bh - 1, by + 2); j++)
                    for (int i = Math.max(0, bx - 2); i <= Math.min(bw - 1, bx + 2); i++) {
                        sum += level[j * bw + i];
                        cnt++;
                    }
                int t = sum / cnt;
                int x0 = bx * B, y0 = by * B, x1 = Math.min(x0 + B, w), y1 = Math.min(y0 + B, h);
                for (int yy = y0; yy < y1; yy++)
                    for (int xx = x0; xx < x1; xx++) out[yy * w + xx] = (y[yy * stride + xx] & 0xff) <= t;
            }
        }
        return out;
    }

    // ===================== Finder patterns =====================

    /** Finder candidate: centre, module size, number of hits. */
    static final class Finder {
        double x, y, m;
        int n = 1;
        Finder(double x, double y, double m) { this.x = x; this.y = y; this.m = m; }
    }

    static boolean ratioOk(int[] r, double tol) {
        int total = r[0] + r[1] + r[2] + r[3] + r[4];
        if (total < 7) return false;
        double m = total / 7.0, t = m * tol;
        return Math.abs(r[0] - m) < t && Math.abs(r[1] - m) < t && Math.abs(r[2] - 3 * m) < 3 * t
                && Math.abs(r[3] - m) < t && Math.abs(r[4] - m) < t;
    }

    /** Scans rows for dark-light-dark-light-dark runs in 1:1:3:1:1 and confirms them. */
    static ArrayList<Finder> findFinders(Bin img) {
        ArrayList<Finder> found = new ArrayList<>();
        int step = img.h > 300 ? 2 : 1;
        int[] r = new int[5];
        for (int y = 0; y < img.h; y += step) {
            r[0] = r[1] = r[2] = r[3] = r[4] = 0;
            int row = y * img.w, run = 0;
            boolean cur = img.d[row];
            for (int x = 0; x <= img.w; x++) {
                boolean dk = x < img.w ? img.d[row + x] : !cur;
                if (dk == cur) { run++; continue; }
                r[0] = r[1]; r[1] = r[2]; r[2] = r[3]; r[3] = r[4]; r[4] = run;
                if (cur && r[0] > 0 && ratioOk(r, 0.6)) confirm(img, r, x, y, found);
                cur = dk;
                run = 1;
            }
        }
        return found;
    }

    /** Checks a horizontal hit vertically, horizontally again and diagonally; records the centre. */
    private static void confirm(Bin img, int[] r, int xEnd, int y, ArrayList<Finder> found) {
        int ht = r[0] + r[1] + r[2] + r[3] + r[4];
        double cx = xEnd - r[4] - r[3] - r[2] / 2.0;
        double[] v = cross(img, (int) cx, y, 0, 1, ht, 0.7);
        if (v == null || Math.abs(v[1] - ht) > 0.5 * ht) return;
        double cy = y + 0.5 + v[0];
        double[] hz = cross(img, (int) cx, (int) cy, 1, 0, ht, 0.7);
        if (hz == null) return;
        cx = (int) cx + 0.5 + hz[0];
        if (cross(img, (int) cx, (int) cy, 1, 1, ht, 0.8) == null) return;
        double m = (hz[1] + v[1]) / 14.0;
        for (Finder f : found) {
            if (Math.abs(f.x - cx) <= 2 * f.m && Math.abs(f.y - cy) <= 2 * f.m && Math.abs(f.m - m) <= Math.max(1, f.m / 2)) {
                f.x = (f.x * f.n + cx) / (f.n + 1);
                f.y = (f.y * f.n + cy) / (f.n + 1);
                f.m = (f.m * f.n + m) / (f.n + 1);
                f.n++;
                return;
            }
        }
        found.add(new Finder(cx, cy, m));
    }

    /**
     * Counts the five runs through (x0,y0) along (dx,dy). Returns {centre offset from the start pixel
     * along the line, total length in steps}, or null if the runs are not 1:1:3:1:1.
     */
    static double[] cross(Bin img, int x0, int y0, int dx, int dy, int maxRun, double tol) {
        if (!img.in(x0, y0) || !img.at(x0, y0)) return null;
        int[] c = new int[5];
        int back = 0, fwd = 0, x = x0, y = y0;
        while (img.in(x, y) && img.at(x, y)) { back++; x -= dx; y -= dy; if (back > maxRun) return null; }
        while (img.in(x, y) && !img.at(x, y)) { c[1]++; x -= dx; y -= dy; if (c[1] > maxRun) return null; }
        while (img.in(x, y) && img.at(x, y)) { c[0]++; x -= dx; y -= dy; if (c[0] > maxRun) return null; }
        x = x0 + dx; y = y0 + dy;
        while (img.in(x, y) && img.at(x, y)) { fwd++; x += dx; y += dy; if (fwd > maxRun) return null; }
        while (img.in(x, y) && !img.at(x, y)) { c[3]++; x += dx; y += dy; if (c[3] > maxRun) return null; }
        while (img.in(x, y) && img.at(x, y)) { c[4]++; x += dx; y += dy; if (c[4] > maxRun) return null; }
        c[2] = back + fwd;
        if (!ratioOk(c, tol)) return null;
        // Average the centre of the middle run and of the whole pattern.
        double mid = (fwd - back + 1) / 2.0;
        double all = (fwd + c[3] + c[4] - back - c[1] - c[0] + 1) / 2.0;
        return new double[] {(mid + all) / 2, c[0] + c[1] + c[2] + c[3] + c[4]};
    }

    // ===================== Locating the code =====================

    private static String scan(Bin img) {
        ArrayList<Finder> fs = findFinders(img);
        if (fs.size() < 3) return null;
        fs.sort((a, b) -> b.n - a.n);
        int k = Math.min(fs.size(), 16);
        // Rank triples by how close they are to an isosceles right triangle.
        ArrayList<double[]> tri = new ArrayList<>();
        for (int a = 0; a < k; a++) for (int b = a + 1; b < k; b++) for (int c = b + 1; c < k; c++) {
            Finder A = fs.get(a), B = fs.get(b), C = fs.get(c);
            double mMin = Math.min(A.m, Math.min(B.m, C.m)), mMax = Math.max(A.m, Math.max(B.m, C.m));
            if (mMax > 1.8 * mMin) continue;
            double[] s = {d2(A, B), d2(A, C), d2(B, C)};
            java.util.Arrays.sort(s);
            double mAvg = (A.m + B.m + C.m) / 3;
            if (s[0] < 100 * mAvg * mAvg) continue;
            double err = Math.abs(s[0] - s[1]) / s[2] + Math.abs(s[0] + s[1] - s[2]) / s[2];
            if (err > 0.6) continue;
            // Real finders are hit by several scan rows; noise specks mostly once or twice.
            tri.add(new double[] {err + 1.0 / Math.min(A.n, Math.min(B.n, C.n)), a, b, c});
        }
        tri.sort((p, q) -> Double.compare(p[0], q[0]));
        for (int i = 0; i < tri.size() && i < 6; i++) {
            double[] t = tri.get(i);
            String s = tryTriple(img, fs.get((int) t[1]), fs.get((int) t[2]), fs.get((int) t[3]));
            if (s != null) return s;
        }
        return null;
    }

    private static double d2(Finder a, Finder b) {
        return (a.x - b.x) * (a.x - b.x) + (a.y - b.y) * (a.y - b.y);
    }

    private static String tryTriple(Bin img, Finder a, Finder b, Finder c) {
        // Top-left is the corner with the right angle, i.e. opposite the longest side.
        Finder tl, tr, bl;
        double ab = d2(a, b), ac = d2(a, c), bc = d2(b, c);
        if (bc >= ab && bc >= ac) { tl = a; tr = b; bl = c; }
        else if (ac >= ab) { tl = b; tr = a; bl = c; }
        else { tl = c; tr = a; bl = b; }
        // In image coordinates (y down) top-right -> bottom-left turns clockwise around top-left.
        if ((tr.x - tl.x) * (bl.y - tl.y) - (tr.y - tl.y) * (bl.x - tl.x) < 0) { Finder t = tr; tr = bl; bl = t; }
        double mx = moduleAlong(img, tl, tr), my = moduleAlong(img, tl, bl);
        double dim = (Math.sqrt(d2(tl, tr)) / mx + Math.sqrt(d2(tl, bl)) / my) / 2 + 7;
        int v0 = (int) Math.round((dim - 17) / 4);
        for (int v : new int[] {v0, v0 - 1, v0 + 1}) {
            if (v < 1 || v > MAX_VERSION) continue;
            String s = tryVersion(img, tl, tr, bl, v, true);
            if (s != null) return s;
        }
        return null;
    }

    /** Module size measured along the line between two finder centres (7 modules across each finder). */
    private static double moduleAlong(Bin img, Finder p, Finder q) {
        double len = Math.sqrt(d2(p, q)), ux = (q.x - p.x) / len, uy = (q.y - p.y) / len;
        double lim = 10 * Math.max(p.m, q.m);
        double a = edge(img, p.x, p.y, ux, uy, lim), b = edge(img, p.x, p.y, -ux, -uy, lim);
        double c = edge(img, q.x, q.y, -ux, -uy, lim), d = edge(img, q.x, q.y, ux, uy, lim);
        if (a < 0 || b < 0 || c < 0 || d < 0) return (p.m + q.m) / 2;
        return (a + b + c + d) / 14;
    }

    /** Distance from a finder centre to the outer edge of its dark ring (3.5 modules), or -1. */
    private static double edge(Bin img, double x, double y, double ux, double uy, double lim) {
        int state = 0;
        for (int t = 0; t < lim; t++) {
            int px = (int) Math.floor(x + ux * t), py = (int) Math.floor(y + uy * t);
            if (!img.in(px, py)) return -1;
            boolean dk = img.at(px, py);
            if (t == 0 && !dk) return -1;
            if (state == 0 && !dk) state = 1;
            else if (state == 1 && dk) state = 2;
            else if (state == 2 && !dk) return t - 0.5;
        }
        return -1;
    }

    private static String tryVersion(Bin img, Finder tl, Finder tr, Finder bl, int v, boolean checkVersion) {
        int n = 17 + 4 * v;
        double[] dst = {tl.x, tl.y, tr.x, tr.y, 0, 0, bl.x, bl.y};
        boolean[][] g = null;
        if (v >= 2) {
            double[] al = findAlignment(img, tl, tr, bl, n);
            if (al != null) {
                dst[4] = al[0];
                dst[5] = al[1];
                g = sample(img, new double[] {3.5, 3.5, n - 3.5, 3.5, n - 6.5, n - 6.5, 3.5, n - 3.5}, dst, n);
            }
        }
        String s = g == null ? null : finish(img, tl, tr, bl, v, g, checkVersion);
        if (s != null) return s;
        // Fall back to the fourth corner of the parallelogram.
        dst[4] = tr.x + bl.x - tl.x;
        dst[5] = tr.y + bl.y - tl.y;
        g = sample(img, new double[] {3.5, 3.5, n - 3.5, 3.5, n - 3.5, n - 3.5, 3.5, n - 3.5}, dst, n);
        return g == null ? null : finish(img, tl, tr, bl, v, g, checkVersion);
    }

    private static String finish(Bin img, Finder tl, Finder tr, Finder bl, int v, boolean[][] g, boolean checkVersion) {
        if (v >= 7 && checkVersion) {
            int n = g.length, c1 = 0, c2 = 0;
            for (int k = 17; k >= 0; k--) {
                c1 = c1 << 1 | bit(g, n - 11 + k % 3, k / 3);
                c2 = c2 << 1 | bit(g, k / 3, n - 11 + k % 3);
            }
            int rv = decodeVersion(c1, c2);
            if (rv > 0 && rv != v) return rv <= MAX_VERSION ? tryVersion(img, tl, tr, bl, rv, false) : null;
        }
        return decodeMatrix(g);
    }

    /** Looks for the bottom-right alignment pattern near its expected place; returns its centre or null. */
    private static double[] findAlignment(Bin img, Finder tl, Finder tr, Finder bl, int n) {
        double ux = (tr.x - tl.x) / (n - 7), uy = (tr.y - tl.y) / (n - 7);
        double vx = (bl.x - tl.x) / (n - 7), vy = (bl.y - tl.y) / (n - 7);
        double ex = tl.x + (ux + vx) * (n - 10), ey = tl.y + (uy + vy) * (n - 10);
        double mod = Math.sqrt(Math.sqrt((ux * ux + uy * uy) * (vx * vx + vy * vy)));
        double step = Math.max(1, mod / 3);
        int best = -1;
        double bx = 0, by = 0, bd = 0;
        // Widen the search when perspective moves it further from the estimate.
        for (int r : new int[] {5, 10, 16}) {
            if (best >= 23) break;
            double rad = r * mod;
            best = -1;
            for (double dy = -rad; dy <= rad; dy += step) {
                for (double dx = -rad; dx <= rad; dx += step) {
                    int s = alignScore(img, ex + dx, ey + dy, ux, uy, vx, vy);
                    double dd = dx * dx + dy * dy;
                    if (s > best || (s == best && dd < bd)) { best = s; bx = ex + dx; by = ey + dy; bd = dd; }
                }
            }
        }
        if (best < 23) return null;
        // Refine: centroid of the equally good spots around the best one.
        double sx = 0, sy = 0;
        int cnt = 0;
        for (double dy = -mod; dy <= mod; dy += step / 2) {
            for (double dx = -mod; dx <= mod; dx += step / 2) {
                if (alignScore(img, bx + dx, by + dy, ux, uy, vx, vy) == best) { sx += bx + dx; sy += by + dy; cnt++; }
            }
        }
        return cnt == 0 ? new double[] {bx, by} : new double[] {sx / cnt, sy / cnt};
    }

    /** How many of the 25 module centres of a 5x5 alignment pattern match at (x,y). */
    private static int alignScore(Bin img, double x, double y, double ux, double uy, double vx, double vy) {
        int s = 0;
        for (int j = -2; j <= 2; j++) {
            for (int i = -2; i <= 2; i++) {
                int px = (int) Math.floor(x + i * ux + j * vx), py = (int) Math.floor(y + i * uy + j * vy);
                if (!img.in(px, py)) return -1;
                boolean want = Math.max(Math.abs(i), Math.abs(j)) != 1;
                if (img.at(px, py) == want) s++;
            }
        }
        return s;
    }

    /** Samples module centres through the perspective map taking module coords src to image coords dst. */
    private static boolean[][] sample(Bin img, double[] src, double[] dst, int n) {
        double[] h = quadToQuad(src, dst);
        boolean[][] g = new boolean[n][n];
        double[] p = new double[2];
        for (int y = 0; y < n; y++) {
            for (int x = 0; x < n; x++) {
                map(h, x + 0.5, y + 0.5, p);
                if (!(p[0] > -2 && p[1] > -2 && p[0] < img.w + 2 && p[1] < img.h + 2)) return null;
                int px = Math.min(img.w - 1, Math.max(0, (int) Math.floor(p[0])));
                int py = Math.min(img.h - 1, Math.max(0, (int) Math.floor(p[1])));
                g[y][x] = img.at(px, py);
            }
        }
        return g;
    }

    // ===================== Perspective transform =====================
    // 3x3 matrices in row-vector form: [x y w] = [u v 1] * M, stored row by row.

    static double[] quadToQuad(double[] src, double[] dst) {
        return times(adjoint(squareToQuad(src)), squareToQuad(dst));
    }

    /** Maps the unit square (0,0),(1,0),(1,1),(0,1) to the quad p[0..7] (Heckbert's formula). */
    static double[] squareToQuad(double[] p) {
        double x0 = p[0], y0 = p[1], x1 = p[2], y1 = p[3], x2 = p[4], y2 = p[5], x3 = p[6], y3 = p[7];
        double dx3 = x0 - x1 + x2 - x3, dy3 = y0 - y1 + y2 - y3;
        if (dx3 == 0 && dy3 == 0) return new double[] {x1 - x0, y1 - y0, 0, x2 - x1, y2 - y1, 0, x0, y0, 1};
        double dx1 = x1 - x2, dx2 = x3 - x2, dy1 = y1 - y2, dy2 = y3 - y2, den = dx1 * dy2 - dx2 * dy1;
        double a13 = (dx3 * dy2 - dx2 * dy3) / den, a23 = (dx1 * dy3 - dx3 * dy1) / den;
        return new double[] {x1 - x0 + a13 * x1, y1 - y0 + a13 * y1, a13, x3 - x0 + a23 * x3, y3 - y0 + a23 * y3, a23, x0, y0, 1};
    }

    static double[] adjoint(double[] m) {
        double a = m[0], b = m[1], c = m[2], d = m[3], e = m[4], f = m[5], g = m[6], h = m[7], i = m[8];
        return new double[] {e * i - f * h, c * h - b * i, b * f - c * e, f * g - d * i, a * i - c * g,
                c * d - a * f, d * h - e * g, b * g - a * h, a * e - b * d};
    }

    static double[] times(double[] a, double[] b) {
        double[] r = new double[9];
        for (int i = 0; i < 3; i++)
            for (int j = 0; j < 3; j++)
                r[i * 3 + j] = a[i * 3] * b[j] + a[i * 3 + 1] * b[3 + j] + a[i * 3 + 2] * b[6 + j];
        return r;
    }

    static void map(double[] m, double u, double v, double[] out) {
        double w = u * m[2] + v * m[5] + m[8];
        out[0] = (u * m[0] + v * m[3] + m[6]) / w;
        out[1] = (u * m[1] + v * m[4] + m[7]) / w;
    }

    // ===================== Tables =====================

    /** Per version 1..20, per level L, M, Q, H: EC codewords per block, blocks and data codewords in group 1, then group 2. */
    private static final int[][] EC = {
        {7, 1, 19, 0, 0, 10, 1, 16, 0, 0, 13, 1, 13, 0, 0, 17, 1, 9, 0, 0},
        {10, 1, 34, 0, 0, 16, 1, 28, 0, 0, 22, 1, 22, 0, 0, 28, 1, 16, 0, 0},
        {15, 1, 55, 0, 0, 26, 1, 44, 0, 0, 18, 2, 17, 0, 0, 22, 2, 13, 0, 0},
        {20, 1, 80, 0, 0, 18, 2, 32, 0, 0, 26, 2, 24, 0, 0, 16, 4, 9, 0, 0},
        {26, 1, 108, 0, 0, 24, 2, 43, 0, 0, 18, 2, 15, 2, 16, 22, 2, 11, 2, 12},
        {18, 2, 68, 0, 0, 16, 4, 27, 0, 0, 24, 4, 19, 0, 0, 28, 4, 15, 0, 0},
        {20, 2, 78, 0, 0, 18, 4, 31, 0, 0, 18, 2, 14, 4, 15, 26, 4, 13, 1, 14},
        {24, 2, 97, 0, 0, 22, 2, 38, 2, 39, 22, 4, 18, 2, 19, 26, 4, 14, 2, 15},
        {30, 2, 116, 0, 0, 22, 3, 36, 2, 37, 20, 4, 16, 4, 17, 24, 4, 12, 4, 13},
        {18, 2, 68, 2, 69, 26, 4, 43, 1, 44, 24, 6, 19, 2, 20, 28, 6, 15, 2, 16},
        {20, 4, 81, 0, 0, 30, 1, 50, 4, 51, 28, 4, 22, 4, 23, 24, 3, 12, 8, 13},
        {24, 2, 92, 2, 93, 22, 6, 36, 2, 37, 26, 4, 20, 6, 21, 28, 7, 14, 4, 15},
        {26, 4, 107, 0, 0, 22, 8, 37, 1, 38, 24, 8, 20, 4, 21, 22, 12, 11, 4, 12},
        {30, 3, 115, 1, 116, 24, 4, 40, 5, 41, 20, 11, 16, 5, 17, 24, 11, 12, 5, 13},
        {22, 5, 87, 1, 88, 24, 5, 41, 5, 42, 30, 5, 24, 7, 25, 24, 11, 12, 7, 13},
        {24, 5, 98, 1, 99, 28, 7, 45, 3, 46, 24, 15, 19, 2, 20, 30, 3, 15, 13, 16},
        {28, 1, 107, 5, 108, 28, 10, 46, 1, 47, 28, 1, 22, 15, 23, 28, 2, 14, 17, 15},
        {30, 5, 120, 1, 121, 26, 9, 43, 4, 44, 28, 17, 22, 1, 23, 28, 2, 14, 19, 15},
        {28, 3, 113, 4, 114, 26, 3, 44, 11, 45, 26, 17, 21, 4, 22, 26, 9, 13, 16, 14},
        {28, 3, 107, 5, 108, 26, 3, 41, 13, 42, 30, 15, 24, 5, 25, 28, 15, 15, 10, 16},
    };

    /** Alignment pattern centre coordinates for versions 1..20. */
    static final int[][] ALIGN = {
        {}, {6, 18}, {6, 22}, {6, 26}, {6, 30}, {6, 34}, {6, 22, 38}, {6, 24, 42}, {6, 26, 46}, {6, 28, 50},
        {6, 30, 54}, {6, 32, 58}, {6, 34, 62}, {6, 26, 46, 66}, {6, 26, 48, 70}, {6, 26, 50, 74},
        {6, 30, 54, 78}, {6, 30, 56, 82}, {6, 30, 58, 86}, {6, 34, 62, 90},
    };

    /** {EC codewords per block, group 1 blocks, data per block, group 2 blocks, data per block}; level 0..3 = L, M, Q, H. */
    static int[] ecInfo(int version, int level) {
        int[] r = new int[5];
        System.arraycopy(EC[version - 1], level * 5, r, 0, 5);
        return r;
    }

    /** 15-bit format words indexed by (EC indicator << 3 | mask), with the 101010000010010 mask applied. */
    static final int[] FORMAT = new int[32];
    /** 18-bit version words indexed by version (7..40). */
    static final int[] VERSION = new int[41];
    static {
        for (int d = 0; d < 32; d++) FORMAT[d] = (d << 10 | bchRemainder(d << 10, 0x537, 10)) ^ 0x5412;
        for (int v = 7; v <= 40; v++) VERSION[v] = v << 12 | bchRemainder(v << 12, 0x1F25, 12);
    }

    private static int bchRemainder(int value, int poly, int deg) {
        for (int i = 31 - Integer.numberOfLeadingZeros(value); i >= deg; i--)
            if ((value >> i & 1) != 0) value ^= poly << (i - deg);
        return value;
    }

    /** Best format data (EC indicator << 3 | mask) for two read copies, within 3 bit errors; else -1. */
    static int decodeFormat(int c1, int c2) {
        int best = -1, bestD = 4;
        for (int d = 0; d < 32; d++) {
            int dist = Math.min(Integer.bitCount(FORMAT[d] ^ c1), Integer.bitCount(FORMAT[d] ^ c2));
            if (dist < bestD) { bestD = dist; best = d; }
        }
        return best;
    }

    /** Best version (7..40) for two read copies of the version info, within 3 bit errors; else -1. */
    static int decodeVersion(int c1, int c2) {
        int best = -1, bestD = 4;
        for (int v = 7; v <= 40; v++) {
            int dist = Math.min(Integer.bitCount(VERSION[v] ^ c1), Integer.bitCount(VERSION[v] ^ c2));
            if (dist < bestD) { bestD = dist; best = v; }
        }
        return best;
    }

    /** Modules taken by finders, separators, timing, alignment, format and version info (indexed [y][x]). */
    static boolean[][] functionMask(int v) {
        int n = 17 + 4 * v;
        boolean[][] f = new boolean[n][n];
        fill(f, 0, 0, 9, 9);
        fill(f, n - 8, 0, 8, 9);
        fill(f, 0, n - 8, 9, 8);
        for (int i = 0; i < n; i++) f[6][i] = f[i][6] = true;
        int[] al = ALIGN[v - 1];
        for (int cy : al) for (int cx : al) {
            if ((cx == 6 && cy == 6) || (cx == 6 && cy == n - 7) || (cx == n - 7 && cy == 6)) continue;
            fill(f, cx - 2, cy - 2, 5, 5);
        }
        if (v >= 7) {
            fill(f, n - 11, 0, 3, 6);
            fill(f, 0, n - 11, 6, 3);
        }
        return f;
    }

    private static void fill(boolean[][] f, int x, int y, int w, int h) {
        for (int j = y; j < y + h; j++) for (int i = x; i < x + w; i++) f[j][i] = true;
    }

    static boolean maskBit(int mask, int i, int j) { // i = row, j = column
        switch (mask) {
            case 0: return (i + j) % 2 == 0;
            case 1: return i % 2 == 0;
            case 2: return j % 3 == 0;
            case 3: return (i + j) % 3 == 0;
            case 4: return (i / 2 + j / 3) % 2 == 0;
            case 5: return i * j % 2 + i * j % 3 == 0;
            case 6: return (i * j % 2 + i * j % 3) % 2 == 0;
            default: return ((i + j) % 2 + i * j % 3) % 2 == 0;
        }
    }

    private static int bit(boolean[][] m, int x, int y) { return m[y][x] ? 1 : 0; }

    // ===================== Matrix decoding =====================

    /** Decodes an already sampled module grid (true = dark, [y][x]); null if unreadable. */
    static String decodeMatrix(boolean[][] modules) {
        try {
            return readMatrix(modules);
        } catch (RuntimeException e) {
            return null;
        }
    }

    private static String readMatrix(boolean[][] m) {
        int n = m.length;
        if (n < 21 || (n - 17) % 4 != 0) return null;
        int v = (n - 17) / 4;
        if (v > MAX_VERSION) return null;
        for (boolean[] row : m) if (row == null || row.length != n) return null;

        // Format info: copy 1 around the top-left finder, copy 2 split between the other two.
        int c1 = 0, c2 = 0;
        for (int i = 0; i <= 5; i++) c1 = c1 << 1 | bit(m, i, 8);
        c1 = c1 << 1 | bit(m, 7, 8);
        c1 = c1 << 1 | bit(m, 8, 8);
        c1 = c1 << 1 | bit(m, 8, 7);
        for (int j = 5; j >= 0; j--) c1 = c1 << 1 | bit(m, 8, j);
        for (int j = n - 1; j >= n - 7; j--) c2 = c2 << 1 | bit(m, 8, j);
        for (int i = n - 8; i < n; i++) c2 = c2 << 1 | bit(m, i, 8);
        int f = decodeFormat(c1, c2);
        if (f < 0) return null;
        int level = (f >> 3) ^ 1, mask = f & 7; // indicator 01=L 00=M 11=Q 10=H

        // Codewords: two-module columns from the right, zigzagging up and down, skipping column 6.
        int[] e = ecInfo(v, level);
        int ec = e[0], g1 = e[1], d1 = e[2], g2 = e[3], d2 = e[4];
        int total = (g1 + g2) * ec + g1 * d1 + g2 * d2;
        int[] cw = new int[total];
        boolean[][] fn = functionMask(v);
        int idx = 0, cur = 0, nb = 0;
        boolean up = true;
        for (int x = n - 1; x > 0; x -= 2) {
            if (x == 6) x = 5;
            for (int k = 0; k < n; k++) {
                int y = up ? n - 1 - k : k;
                for (int c = 0; c < 2; c++) {
                    int xx = x - c;
                    if (fn[y][xx]) continue;
                    cur = cur << 1 | (m[y][xx] ^ maskBit(mask, y, xx) ? 1 : 0);
                    if (++nb == 8) {
                        if (idx < total) cw[idx++] = cur;
                        cur = 0;
                        nb = 0;
                    }
                }
            }
            up = !up;
        }
        if (idx != total) return null;

        // De-interleave into blocks and correct each.
        int nBlocks = g1 + g2;
        int[][] blocks = new int[nBlocks][];
        for (int b = 0; b < nBlocks; b++) blocks[b] = new int[(b < g1 ? d1 : d2) + ec];
        int p = 0;
        for (int i = 0; i < Math.max(d1, d2); i++)
            for (int b = 0; b < nBlocks; b++) if (i < (b < g1 ? d1 : d2)) blocks[b][i] = cw[p++];
        for (int i = 0; i < ec; i++)
            for (int b = 0; b < nBlocks; b++) blocks[b][(b < g1 ? d1 : d2) + i] = cw[p++];
        int[] data = new int[g1 * d1 + g2 * d2];
        int q = 0;
        for (int b = 0; b < nBlocks; b++) {
            if (!rsCorrect(blocks[b], ec)) return null;
            int dl = b < g1 ? d1 : d2;
            System.arraycopy(blocks[b], 0, data, q, dl);
            q += dl;
        }
        return segments(data, v);
    }

    private static final String ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:";

    /** Parses the data bit stream: numeric, alphanumeric, byte and ECI 26 (UTF-8) segments. */
    private static String segments(int[] data, int v) {
        Bits r = new Bits(data);
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        while (r.avail() >= 4) {
            int mode = r.read(4);
            if (mode == 0) break;
            if (mode == 7) { // ECI: accept UTF-8 only
                int a = r.read(8);
                int eci = (a & 0x80) == 0 ? a : (a & 0xC0) == 0x80 ? (a & 0x3F) << 8 | r.read(8) : (a & 0x1F) << 16 | r.read(16);
                if (eci != 26) return null;
                continue;
            }
            int sizeClass = v <= 9 ? 0 : v <= 26 ? 1 : 2;
            int count;
            if (mode == 1) {
                count = r.read(new int[] {10, 12, 14}[sizeClass]);
                for (; count >= 3; count -= 3) digits(out, r.read(10), 3, 1000);
                if (count == 2) digits(out, r.read(7), 2, 100);
                else if (count == 1) digits(out, r.read(4), 1, 10);
            } else if (mode == 2) {
                count = r.read(new int[] {9, 11, 13}[sizeClass]);
                for (; count >= 2; count -= 2) {
                    int x = r.read(11);
                    if (x >= 45 * 45) return null;
                    out.write(ALNUM.charAt(x / 45));
                    out.write(ALNUM.charAt(x % 45));
                }
                if (count == 1) {
                    int x = r.read(6);
                    if (x >= 45) return null;
                    out.write(ALNUM.charAt(x));
                }
            } else if (mode == 4) {
                count = r.read(sizeClass == 0 ? 8 : 16);
                for (int i = 0; i < count; i++) out.write(r.read(8));
            } else {
                return null; // kanji, structured append, FNC1: not supported
            }
        }
        return new String(out.toByteArray(), StandardCharsets.UTF_8);
    }

    private static void digits(ByteArrayOutputStream out, int value, int len, int limit) {
        if (value >= limit) throw new IllegalStateException("bad numeric group");
        String s = Integer.toString(value);
        for (int i = s.length(); i < len; i++) out.write('0');
        for (int i = 0; i < s.length(); i++) out.write(s.charAt(i));
    }

    /** MSB-first bit reader over codeword bytes. */
    private static final class Bits {
        final int[] b;
        int pos;
        Bits(int[] b) { this.b = b; }
        int avail() { return b.length * 8 - pos; }
        int read(int n) {
            if (n > avail()) throw new IllegalStateException("out of data");
            int v = 0;
            for (int i = 0; i < n; i++, pos++) v = v << 1 | (b[pos >> 3] >> (7 - (pos & 7)) & 1);
            return v;
        }
    }

    // ===================== GF(256) and Reed-Solomon =====================

    static final int[] EXP = new int[512], LOG = new int[256];
    static {
        int x = 1;
        for (int i = 0; i < 255; i++) {
            EXP[i] = x;
            LOG[x] = i;
            x <<= 1;
            if (x >= 256) x ^= 0x11D;
        }
        for (int i = 255; i < 512; i++) EXP[i] = EXP[i - 255];
    }

    static int mul(int a, int b) { return a == 0 || b == 0 ? 0 : EXP[LOG[a] + LOG[b]]; }

    static int div(int a, int b) {
        if (b == 0) throw new ArithmeticException("divide by zero in GF(256)");
        return a == 0 ? 0 : EXP[LOG[a] + 255 - LOG[b]];
    }

    /** Evaluates a polynomial given low degree first. */
    private static int eval(int[] p, int deg, int x) {
        int v = 0;
        for (int i = deg; i >= 0; i--) v = mul(v, x) ^ p[i];
        return v;
    }

    /**
     * Corrects a block in place (cw[0] is the highest power; generator roots alpha^0..alpha^(nec-1)).
     * Returns false if there are more errors than nec/2 can fix (as far as can be detected).
     */
    static boolean rsCorrect(int[] cw, int nec) {
        int n = cw.length;
        if (n > 255 || nec <= 0 || nec >= n) return false;
        int[] s = new int[nec];
        boolean bad = false;
        for (int i = 0; i < nec; i++) {
            int v = 0;
            for (int c : cw) v = mul(v, EXP[i]) ^ c;
            s[i] = v;
            bad |= v != 0;
        }
        if (!bad) return true;
        // Berlekamp-Massey: error locator C(x) of degree L.
        int[] C = new int[nec + 1], B = new int[nec + 1];
        C[0] = B[0] = 1;
        int L = 0, shift = 1, lastD = 1;
        for (int k = 0; k < nec; k++) {
            int d = s[k];
            for (int i = 1; i <= L; i++) d ^= mul(C[i], s[k - i]);
            if (d == 0) { shift++; continue; }
            int coef = div(d, lastD);
            int[] T = 2 * L <= k ? C.clone() : null;
            for (int i = 0; i + shift <= nec; i++) C[i + shift] ^= mul(coef, B[i]);
            if (T != null) {
                L = k + 1 - L;
                B = T;
                lastD = d;
                shift = 1;
            } else {
                shift++;
            }
        }
        if (2 * L > nec) return false;
        // Error evaluator: omega = S * C mod x^nec.
        int[] om = new int[nec];
        for (int i = 0; i < nec; i++) for (int j = 0; j <= Math.min(i, L); j++) om[i] ^= mul(s[i - j], C[j]);
        // Chien search over the block positions, Forney for the magnitudes.
        int found = 0;
        for (int p = 0; p < n; p++) {
            int e = n - 1 - p, xinv = EXP[(255 - e) % 255];
            if (eval(C, L, xinv) != 0) continue;
            int den = 0;
            for (int i = 1; i <= L; i += 2) den ^= mul(C[i], i == 1 ? 1 : EXP[LOG[xinv] * (i - 1) % 255]);
            if (den == 0) return false;
            cw[p] ^= mul(EXP[e], div(eval(om, nec - 1, xinv), den));
            found++;
        }
        if (found != L) return false;
        for (int i = 0; i < nec; i++) {
            int v = 0;
            for (int c : cw) v = mul(v, EXP[i]) ^ c;
            if (v != 0) return false;
        }
        return true;
    }
}
