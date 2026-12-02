package app.ampi.companion;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.Set;

/** What one screen showed, with the owner's data covered (no Android in here: tested on the desktop). */
final class Seen {
    static final int MAX_NODES = 1500;

    record Node(int depth, String type, String id, String text, String about, boolean click, boolean enabled, boolean edit, String at) {}

    /** Words that stay readable; any other word becomes "aaa", any digit 9. */
    private static final Set<String> KEPT = Set.of(("order orders place total subtotal checkout check out pay payment payments method add change edit delivery deliver "
            + "pickup fee service items item basket cart confirm confirmation slide swipe hold continue next back close go to your the and now schedule "
            + "tip discount address summary view of for in send card google wolt promo code credits cancel "
            + "tilaa tilaus tilaukset tee vahvista yhteensä välisumma kassalle kassa maksa maksutapa toimitus toimitusmaksu palvelumaksu ostoskori nouto lisää muuta jatka takaisin osoite "
            + "заказ заказать заказы оформить сделать подтвердить итого всего сумма оплатить оплата способ оплаты доставка доставки корзина корзину добавить изменить адрес далее назад "
            + "к и за на в").split(" "));
    private static final List<String> ORDER = List.of("place order", "order now", "confirm order", "slide to order", "swipe to order", "hold to order", "send order", "pay",
            "tilaa", "vahvista tilaus", "tee tilaus", "maksa", "заказать", "оформить заказ", "сделать заказ", "подтвердить заказ", "оплатить");
    private static final List<String> TOTAL = List.of("total", "yhteensä", "итого", "всего");

    private Seen() {}

    static String cover(String s) {
        if (s == null) return "";
        var out = new StringBuilder();
        var word = new StringBuilder();
        for (int i = 0; i <= s.length(); ) {
            int cp = i < s.length() ? s.codePointAt(i) : -1;
            if (cp >= 0 && (Character.isLetter(cp) || Character.getType(cp) == Character.NON_SPACING_MARK)) {
                word.appendCodePoint(cp);
            } else {
                if (word.length() > 0) {
                    String w = word.toString();
                    out.append(KEPT.contains(w.toLowerCase(Locale.ROOT)) ? w : "a".repeat(Math.min(w.length(), 12)));
                    word.setLength(0);
                }
                if (cp >= 0) {
                    int type = Character.getType(cp);
                    if (Character.isDigit(cp)) out.append('9');
                    else if (cp == '@') out.append('.');
                    else if (cp < 32 || cp == 127) out.append(' ');
                    else if (cp < 127 || type == Character.CURRENCY_SYMBOL || cp == 0x2022) out.appendCodePoint(cp);
                    else out.append(Character.isSpaceChar(cp) ? ' ' : '?');
                }
            }
            i += cp < 0 ? 1 : Character.charCount(cp);
        }
        String t = out.toString().strip();
        return t.length() <= 120 ? t : t.substring(0, 120) + "...";
    }

    private static String words(Node n) {
        return (" " + n.text + " " + n.about + " ").toLowerCase(Locale.ROOT).replaceAll("[^\\p{L}]+", " ");
    }

    private static boolean says(Node n, List<String> phrases) {
        String w = words(n);
        for (String p : phrases) if (w.contains(" " + p + " ")) return true;
        return false;
    }

    /** A button whose own (or inner) text says it orders. */
    static boolean order(List<Node> nodes) {
        int in = -1;  // the depth of the clickable one we are in
        for (Node n : nodes) {
            if (in >= 0 && n.depth <= in) in = -1;
            if (n.click && in < 0) in = n.depth;
            if (in >= 0 && says(n, ORDER)) return true;
        }
        return false;
    }

    static boolean total(List<Node> nodes) {
        for (Node n : nodes) if (says(n, TOTAL)) return true;
        return false;
    }

    static boolean amount(List<Node> nodes) {
        for (Node n : nodes) if ((n.text + " " + n.about).matches("(?s).*(\\d+[.,]\\d\\d\\s*€|€\\s*\\d+[.,]\\d\\d).*")) return true;
        return false;
    }

    static String line(Node n) {
        var out = new ArrayList<String>();
        out.add(n.type.replaceAll(".*\\.", ""));
        // an id is the app's own name for it; one with digits or spaces may have the owner's data in it
        if (!n.id.isEmpty()) out.add("#" + (n.id.replaceAll(".*/", "").matches("[A-Za-z_.:-]{1,60}") ? n.id.replaceAll(".*/", "") : cover(n.id)));
        if (!n.text.isEmpty()) out.add('"' + cover(n.text) + '"');
        if (!n.about.isEmpty()) out.add("[" + cover(n.about) + "]");
        if (n.click) out.add("CLICK");
        if (n.edit) out.add("EDIT");
        if (!n.enabled) out.add("off");
        out.add(n.at);
        return "  ".repeat(Math.min(n.depth, 40)) + String.join(" ", out);
    }

    static String all(List<Node> nodes) {
        var out = new StringBuilder();
        for (Node n : nodes) out.append(line(n)).append('\n');
        return out.toString();
    }
}
