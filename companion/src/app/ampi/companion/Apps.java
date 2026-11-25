package app.ampi.companion;

import java.util.Map;

/** The other apps a notification from Ampi may open, and where in them (no Android in here: tested on the desktop). */
final class Apps {
    /** @param id Android's name of it  @param links what it may be opened with */
    record Other(String title, String id, String links) {}

    private static final Map<String, Other> ALL = Map.of("wolt", new Other("Wolt", "com.wolt.android", "https://wolt\\.com/[A-Za-z0-9/_%.~-]{1,300}"));

    private Apps() {}

    static Other get(String name) {
        return name == null ? null : ALL.get(name);
    }

    /** "" = only the app itself. */
    static boolean link(Other o, String url) {
        return url != null && (url.isEmpty() || url.matches(o.links) && !url.contains("..") && url.indexOf("//", 8) < 0);
    }
}
