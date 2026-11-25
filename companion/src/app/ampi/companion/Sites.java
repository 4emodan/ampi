package app.ampi.companion;

import java.net.URI;
import java.net.URISyntaxException;
import java.util.List;
import java.util.Map;

/** The sites whose sign-in page the app may open to connect an account (no Android in here: tested on the desktop). The server
 *  only names one of them. */
final class Sites {
    /** @param title for the owner  @param host where the page is, and stays  @param start its sign-in page
     *  @param parts hosts the page may load from (with everything below them)
     *  @param decline the cookie banner's button for "no more than necessary"
     *  @param field the email's field  @param button the one that sends it (CSS selectors) */
    record Site(String title, String host, String start, List<String> parts, String decline, String field, String button) {}

    private static final Map<String, Site> ALL = Map.of("wolt", new Site("Wolt", "wolt.com", "https://wolt.com/en/login",
            List.of("wolt.com", "hcaptcha.com", "unified-gateway.dashapi.com", "img.cdn4dd.com"), "use only necessary",
            "input#method-select-email", "button[data-test-id=\"StepMethodSelect.NextButton\"]"));

    private Sites() {}

    static Site get(String name) {
        return name == null ? null : ALL.get(name);
    }

    static boolean email(String s) {
        return s != null && s.length() <= 120 && s.matches("[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\\.[A-Za-z0-9-]+)+");
    }

    private static String host(String url) {
        try {
            URI u = new URI(url);
            boolean plain = "https".equalsIgnoreCase(u.getScheme()) && u.getRawUserInfo() == null && (u.getPort() == -1 || u.getPort() == 443);
            return plain && u.getHost() != null ? u.getHost().toLowerCase(java.util.Locale.ROOT) : "";
        } catch (URISyntaxException e) {
            return "";
        }
    }

    /** The page itself may be there. */
    static boolean page(Site s, String url) {
        return host(url).equals(s.host);
    }

    /** The page may load that. (The addresses of parts may have characters a URI doesn't: only what is before the path counts.) */
    static boolean part(Site s, String url) {
        if (url == null) return false;
        int at = url.indexOf("://");
        String front = at < 0 ? url : url.substring(0, end(url, at + 3));
        String h = host(front);
        for (String p : s.parts) if (h.equals(p) || h.endsWith("." + p)) return true;
        return false;
    }

    private static int end(String url, int from) {
        for (int i = from; i < url.length(); i++) if ("/?#\\".indexOf(url.charAt(i)) >= 0) return i;
        return url.length();
    }

    private static String here(Site s) {
        return "if(location.protocol!=='https:'||location.hostname!==" + js(s.host) + ")return 'elsewhere';";
    }

    /** Declines the cookie banner and fills in the email (when `fill`, and nobody wrote something there). Says how far it is:
     *  elsewhere, wait, filled, ready (the email is there, and its button). */
    static String script(Site s, String email, boolean fill) {
        return "(function(){" + here(s)
                + "for(const b of document.querySelectorAll('button'))if((b.textContent||'').trim().toLowerCase()===" + js(s.decline) + ")b.click();"
                + "const i=document.querySelector(" + js(s.field) + ");if(!i)return 'wait';"
                + (fill ? "if(i.value===''){Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(i," + js(email) + ");"
                + "i.dispatchEvent(new Event('input',{bubbles:true}));i.dispatchEvent(new Event('change',{bubbles:true}));return 'filled';}" : "")
                + "const b=document.querySelector(" + js(s.button) + ");"
                + "return i.value===" + js(email) + "&&b&&!b.disabled?'ready':'wait';})()";
    }

    static String press(Site s, String email) {
        return "(function(){" + here(s) + "const i=document.querySelector(" + js(s.field) + "),b=document.querySelector(" + js(s.button)
                + ");if(i&&b&&!b.disabled&&i.value===" + js(email) + ")b.click();})()";
    }

    static String js(String s) {
        var out = new StringBuilder("\"");
        for (char c : s.toCharArray()) {
            if (c == '"' || c == '\\' || c == '<' || c < 32 || c > 126) out.append(String.format("\\u%04x", (int) c));
            else out.append(c);
        }
        return out.append('"').toString();
    }
}
