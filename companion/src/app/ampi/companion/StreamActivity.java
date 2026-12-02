package app.ampi.companion;

import android.app.Activity;
import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Insets;
import android.graphics.Paint;
import android.graphics.RectF;
import android.os.Bundle;
import android.os.SystemClock;
import android.view.MotionEvent;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONArray;

/**
 * The check, live: the picture of that screen, and what the owner does on it goes back as touches (a tap, a drag, a press
 * held down). Done and Give up end it. No screenshots of this screen, and no other app's window over it.
 */
public final class StreamActivity extends Activity implements StreamSession.Screen {
    private StreamSession session;
    private Picture picture;
    private TextView status, note;
    private Button done, giveUp;
    private final Runnable tick = this::tick;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE | WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        getWindow().setHideOverlayWindows(true);
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setBackgroundColor(Ui.background(this));
        int side = Ui.dp(this, 12);
        col.setOnApplyWindowInsetsListener((v, insets) -> {
            Insets i = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            v.setPadding(side + i.left, i.top + Ui.dp(this, 8), side + i.right, i.bottom + Ui.dp(this, 8));
            return WindowInsets.CONSUMED;
        });
        setContentView(col);
        session = StreamSession.current();
        String site = session != null ? session.site : "";
        TextView head = Ui.add(col, session == null ? "Nothing to solve" : "A check on " + site, 18, Ui.text(this));
        head.setTypeface(android.graphics.Typeface.create("sans-serif-medium", android.graphics.Typeface.NORMAL));
        status = Ui.small(col, session == null ? "This check is over." : "Waiting for the picture…");
        note = Ui.small(col, "");
        picture = new Picture(this);
        picture.setFilterTouchesWhenObscured(true);
        col.addView(picture, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1));
        LinearLayout row = Ui.row(col);
        giveUp = Ui.button(row, "Give up", false, v -> end("give_up"));
        done = Ui.button(row, "Done", true, v -> end("done"));
        giveUp.setFilterTouchesWhenObscured(true);
        done.setFilterTouchesWhenObscured(true);
        if (session == null) {
            done.setEnabled(false);
            giveUp.setText("Close");
            giveUp.setOnClickListener(v -> finish());
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (session != null) session.attach(this);
        tick();
    }

    @Override
    protected void onPause() {
        super.onPause();
        status.removeCallbacks(tick);
        if (session != null) session.attach(null);
    }

    private void end(String how) {
        if (session != null) session.finish(how);
        finish();
    }

    private void tick() {
        if (session == null) return;
        long left = Math.max(0, session.until - SystemClock.elapsedRealtime()) / 1000;
        String title = session.title();
        String who = session.source.equals("headless") ? "Ampi's browser" : "Ampi's phone";
        status.setText((title.isEmpty() ? "" : "“" + title + "” · ") + who + " · " + left + " s left. Solve it here, then Done.");
        status.postDelayed(tick, 1000);
    }

    @Override
    public void picture(Bitmap b, int w, int h) {
        picture.show(b, w, h);
    }

    @Override
    public void note(String text) {
        note.setText(text);
    }

    @Override
    public void ended(String why) {
        status.removeCallbacks(tick);
        String said = switch (why) {
            case "done" -> "Done: Ampi goes on.";
            case "give_up" -> "You gave up on it.";
            case "timeout" -> "The time ran out.";
            case "cancelled" -> "Ampi stopped it.";
            default -> why.startsWith("left") ? "That screen changed: it isn't the check any more." : "The connection ended.";
        };
        status.setText(said);
        picture.setEnabled(false);
        done.setEnabled(false);
        giveUp.setText("Close");
        giveUp.setOnClickListener(v -> finish());
    }

    /** The picture, fitted in; touches on it are turned into the source's own pixels. Moves go in small batches. */
    private final class Picture extends View {
        private static final long BATCH_MS = 50;
        private final Paint paint = new Paint(Paint.FILTER_BITMAP_FLAG);
        private final RectF where = new RectF();
        private Bitmap bitmap;
        private int srcW, srcH;
        private boolean held;
        private JSONArray batch = new JSONArray();
        private long batchAt, lastT;

        Picture(Context c) {
            super(c);
        }

        void show(Bitmap b, int w, int h) {
            bitmap = b;
            srcW = w;
            srcH = h;
            invalidate();
        }

        @Override
        protected void onDraw(Canvas canvas) {
            if (bitmap == null) return;
            float s = Math.min(getWidth() / (float) bitmap.getWidth(), getHeight() / (float) bitmap.getHeight());
            float bw = bitmap.getWidth() * s, bh = bitmap.getHeight() * s;
            float left = (getWidth() - bw) / 2, top = (getHeight() - bh) / 2;
            where.set(left, top, left + bw, top + bh);
            canvas.drawBitmap(bitmap, null, where, paint);
        }

        private int sx(float x) {
            return Math.round((x - where.left) / where.width() * srcW);
        }

        private int sy(float y) {
            return Math.round((y - where.top) / where.height() * srcH);
        }

        @Override
        public boolean onTouchEvent(MotionEvent e) {
            if (session == null || bitmap == null || !isEnabled() || where.isEmpty()) return false;
            if (e.getPointerCount() > 1 && e.getActionMasked() != MotionEvent.ACTION_CANCEL) return true;  // one finger
            switch (e.getActionMasked()) {
                case MotionEvent.ACTION_DOWN -> {
                    if (!where.contains(e.getX(), e.getY())) return false;
                    held = true;
                    batch = new JSONArray();
                    batchAt = lastT = e.getEventTime();
                    session.down(sx(e.getX()), sy(e.getY()));
                }
                case MotionEvent.ACTION_MOVE -> {
                    if (!held) return true;
                    for (int i = 0; i < e.getHistorySize(); i++) add(e.getHistoricalX(i), e.getHistoricalY(i), e.getHistoricalEventTime(i));
                    add(e.getX(), e.getY(), e.getEventTime());
                    if (e.getEventTime() - batchAt >= BATCH_MS) flush(e.getEventTime());
                }
                case MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    if (!held) return true;
                    add(e.getX(), e.getY(), e.getEventTime());
                    flush(e.getEventTime());
                    held = false;
                    session.up();
                    performClick();
                }
                default -> { }
            }
            return true;
        }

        @Override
        public boolean performClick() {
            return super.performClick();
        }

        private void add(float x, float y, long t) {
            float cx = Math.max(where.left, Math.min(where.right, x)), cy = Math.max(where.top, Math.min(where.bottom, y));
            batch.put(new JSONArray().put(sx(cx)).put(sy(cy)).put(Math.max(1, t - lastT)));
            lastT = t;
            if (batch.length() >= 90) flush(t);
        }

        private void flush(long t) {
            batchAt = t;
            if (batch.length() == 0) return;
            session.move(batch);
            batch = new JSONArray();
        }
    }
}
