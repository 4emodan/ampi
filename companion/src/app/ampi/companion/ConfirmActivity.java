package app.ampi.companion;

import android.app.Activity;
import android.hardware.biometrics.BiometricManager;
import android.hardware.biometrics.BiometricPrompt;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;

/** One approval, as the server describes it, with Approve (fingerprint or screen lock) and Reject. */
public final class ConfirmActivity extends Activity {
    private String token;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);  // no screenshots, no other apps' overlays over it
        getWindow().setHideOverlayWindows(true);
        token = getIntent().getStringExtra(Confirm.TOKEN);
        Confirm.Item item = Confirm.token(token) ? Confirm.get(token) : null;
        LinearLayout page = Ui.page(this);
        if (item == null) {
            Ui.title(page, "Nothing to confirm");
            Ui.body(page, "This request was already answered, or it expired.");
            Ui.button(page, "Close", false, v -> finish());
            return;
        }
        Ui.title(page, item.title);
        Ui.small(page, "Approve only if you asked for exactly this. It runs only after your fingerprint here.");
        LinearLayout card = Ui.card(page);
        Ui.body(card, item.text);
        Button yes = Ui.button(page, "Approve with fingerprint", true, v -> approve());
        Button no = Ui.button(page, "Reject", false, v -> {
            Confirm.decide(this, token, false);
            finish();
        });
        yes.setFilterTouchesWhenObscured(true);
        no.setFilterTouchesWhenObscured(true);
    }

    private void approve() {
        new BiometricPrompt.Builder(this).setTitle("Approve this request")
                .setAllowedAuthenticators(BiometricManager.Authenticators.BIOMETRIC_STRONG | BiometricManager.Authenticators.DEVICE_CREDENTIAL)
                .build().authenticate(new CancellationSignal(), getMainExecutor(), new BiometricPrompt.AuthenticationCallback() {
                    @Override
                    public void onAuthenticationSucceeded(BiometricPrompt.AuthenticationResult r) {
                        Confirm.decide(ConfirmActivity.this, token, true);
                        finish();
                    }
                });
    }
}
