package app.ampi.device;

import android.app.Activity;
import android.os.Bundle;
import android.view.Gravity;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

/** "Is this the code the server shows?": only the owner's tap here pins the sign-in service (Ampi never acts in this app;
 * its words are this app's own). */
public final class VaultActivity extends Activity {
    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(android.view.WindowManager.LayoutParams.FLAG_SECURE);
        String code;
        try {
            code = Vault.code(this, "pending");
        } catch (java.security.GeneralSecurityException e) {
            code = "";
        }
        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setGravity(Gravity.CENTER);
        page.setPadding(64, 64, 64, 64);
        TextView t = new TextView(this);
        t.setTextSize(18);
        page.addView(t);
        if (code.isEmpty()) {
            t.setText("Nothing to confirm.");
        } else {
            t.setText((Vault.replacing(this) ? "Replace the sign-in service Ampi's phone trusts?\n\n"
                    : "Let the sign-in service type your saved logins into apps on this phone?\n\n")
                    + "Only if the server shows exactly this code:");
            TextView c = new TextView(this);
            c.setText(code);
            c.setTextSize(30);
            c.setTypeface(android.graphics.Typeface.MONOSPACE);
            c.setPadding(0, 32, 0, 32);
            page.addView(c);
            Button yes = new Button(this);
            yes.setText("It matches");
            yes.setFilterTouchesWhenObscured(true);
            yes.setOnClickListener(v -> {
                Vault.confirm(this, true);
                finish();
            });
            page.addView(yes);
        }
        Button no = new Button(this);
        no.setText(code.isEmpty() ? "Close" : "It doesn't match");
        no.setOnClickListener(v -> {
            Vault.confirm(this, false);
            finish();
        });
        page.addView(no);
        setContentView(page);
    }
}
