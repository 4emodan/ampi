package app.ampi.companion;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;

/** The screens seen since the owner pressed Start: in memory only, covered. */
final class Recording {
    static final long MAX_MS = 10 * 60_000;
    private static final int MAX_SCREENS = 60, MAX_CHARS = 3_000_000;

    private static long until;
    private static int chars, full;
    private static boolean order, total, amount;
    private static final LinkedHashMap<String, String> screens = new LinkedHashMap<>();
    private static final List<String> shots = new ArrayList<>();

    private Recording() {}

    static synchronized void start(long now) {
        screens.clear();
        shots.clear();
        chars = full = 0;
        order = total = amount = false;
        until = now + MAX_MS;
    }

    static synchronized void stop() {
        until = 0;
    }

    static synchronized void clear() {
        start(0);
        until = 0;
    }

    static synchronized boolean on(long now) {
        return now < until;
    }

    static synchronized int count() {
        return screens.size();
    }

    /** True when it is a new screen. */
    static synchronized boolean add(List<Seen.Node> nodes, long now) {
        if (!on(now)) return false;
        order |= Seen.order(nodes);
        total |= Seen.total(nodes);
        amount |= Seen.amount(nodes);
        String text = Seen.all(nodes), key = text.replaceAll("-?\\d+,-?\\d+,-?\\d+,-?\\d+", "");
        if (screens.containsKey(key)) return false;
        if (screens.size() >= MAX_SCREENS || chars + text.length() > MAX_CHARS) {
            full++;
            return false;
        }
        chars += text.length();
        screens.put(key, text);
        shots.add("not tried");
        return true;
    }

    static synchronized void shot(int screen, String said) {
        if (screen >= 0 && screen < shots.size()) shots.set(screen, said);
    }

    static synchronized String verdict() {
        if (screens.isEmpty()) return "No screen was seen.";
        return "Order button: " + (order ? "visible" : "NOT seen") + "\nWord \"total\": " + (total ? "visible" : "NOT seen")
                + "\nAn amount in euros: " + (amount ? "visible" : "NOT seen") + "\nScreens: " + screens.size() + (full > 0 ? " (then full)" : "");
    }

    static synchronized String report(String about) {
        var out = new StringBuilder("Ampi Hub test\n" + about + "\n" + verdict() + "\nNames, words and numbers are covered: aaa, 9.\n");
        int i = 0;
        for (String s : screens.values()) {
            out.append("\n=== screen ").append(i + 1).append(", screenshot: ").append(shots.get(i)).append('\n').append(s);
            i++;
        }
        return out.toString();
    }
}
