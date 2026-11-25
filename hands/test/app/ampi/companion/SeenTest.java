package app.ampi.companion;

import java.util.List;

public final class SeenTest {
    static void eq(Object want, Object got) {
        if (!want.equals(got)) throw new AssertionError("want " + want + " got " + got);
    }

    static Seen.Node n(int depth, String text, boolean click) {
        return new Seen.Node(depth, "android.widget.TextView", "x:id/cta", text, "", click, true, false, "0,0,1,1");
    }

    public static void main(String[] a) {
        eq("Place order \u20ac 99.99", Seen.cover("Place order \u20ac 12.50"));
        eq("aaaaaaa 99 a 9", Seen.cover("Example 12 b 4"));
        eq("aa.aaaa.aaa", Seen.cover("me@mail.net"));
        eq("\u2022\u2022\u2022\u2022 9999", Seen.cover("\u2022\u2022\u2022\u2022 4321"));
        eq(" ".isBlank(), Seen.cover("\u202e").isBlank() || Seen.cover("\u202e").equals("?"));
        eq(true, Seen.order(List.of(n(0, "", false), n(1, "", true), n(2, "Place order", false))));
        eq(false, Seen.order(List.of(n(0, "", true), n(0, "Place order", false))));
        eq(false, Seen.order(List.of(n(0, "Your orders", true), n(0, "Reorder", true), n(0, "PayPal", true))));
        eq(true, Seen.order(List.of(n(0, "Tilaa 12,50 \u20ac", true))));
        eq(true, Seen.total(List.of(n(0, "Total", false))));
        eq(false, Seen.total(List.of(n(0, "Subtotal", false))));
        eq(true, Seen.amount(List.of(n(0, "12,50 \u20ac", false))));
        eq("TextView #cta \"Total\" 0,0,1,1", Seen.line(n(0, "Total", false)));

        eq(false, Recording.add(List.of(n(0, "Total", false)), 5));
        Recording.start(0);
        eq(true, Recording.add(List.of(n(0, "Total", false)), 5));
        eq(false, Recording.add(List.of(n(0, "Total", false)), 6));
        eq(true, Recording.verdict().contains("Order button: NOT seen"));
        eq(false, Recording.add(List.of(n(0, "Pay", true)), Recording.MAX_MS));
        Recording.clear();
        eq(0, Recording.count());
        System.out.println("ok");
    }
}
