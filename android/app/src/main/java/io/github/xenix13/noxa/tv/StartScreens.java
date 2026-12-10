package io.github.xenix13.noxa.tv;

import android.app.AlertDialog;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.StateListDrawable;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.HorizontalScrollView;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import com.google.zxing.BarcodeFormat;
import com.google.zxing.EncodeHintType;
import com.google.zxing.WriterException;
import com.google.zxing.common.BitMatrix;
import com.google.zxing.qrcode.QRCodeWriter;
import com.google.zxing.qrcode.decoder.ErrorCorrectionLevel;

import java.util.EnumMap;
import java.util.Map;

/** Start screens: waiting, server address, sign-in (with two-factor authentication), profiles. */
final class StartScreens {
    private StartScreens() {}

    /** Column centred on a dark background, with the logo on top. */
    static LinearLayout centered(Screen s, FrameLayout[] outer) {
        FrameLayout root = new FrameLayout(s.act);
        root.setBackgroundColor(Ui.BG);
        LinearLayout box = Ui.column(s.act);
        box.setGravity(Gravity.CENTER_HORIZONTAL);
        int pad = s.dp(32);
        box.setPadding(pad, pad, pad, pad);
        root.addView(box, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER));
        outer[0] = root;
        return box;
    }

    /** Name the TV gives itself to the server: shown in Settings -> Connected devices. */
    static String deviceName() {
        String model = Build.MODEL == null ? "" : Build.MODEL.trim();
        return model.isEmpty() ? Tr.t("Appli TV") : Tr.t("Appli TV") + " · " + model;
    }

    /** QR code drawn without blur: one pixel per module, then enlarged. */
    static Bitmap qr(String text, int size) {
        try {
            Map<EncodeHintType, Object> hints = new EnumMap<>(EncodeHintType.class);
            hints.put(EncodeHintType.MARGIN, 2);
            hints.put(EncodeHintType.ERROR_CORRECTION, ErrorCorrectionLevel.M);
            BitMatrix m = new QRCodeWriter().encode(text, BarcodeFormat.QR_CODE, 0, 0, hints);
            int w = m.getWidth(), h = m.getHeight();
            int[] px = new int[w * h];
            for (int y = 0; y < h; y++) {
                for (int x = 0; x < w; x++) px[y * w + x] = m.get(x, y) ? Color.BLACK : Color.WHITE;
            }
            Bitmap b = Bitmap.createBitmap(px, w, h, Bitmap.Config.ARGB_8888);
            return Bitmap.createScaledBitmap(b, size, size, false);
        } catch (WriterException | IllegalArgumentException e) {
            return null;
        }
    }

    static void logo(Screen s, LinearLayout box) {
        ImageView logo = new ImageView(s.act);
        logo.setImageResource(R.mipmap.ic_launcher);
        box.addView(logo, new LinearLayout.LayoutParams(s.dp(84), s.dp(84)));
    }

    /** Profile badge: picture when the profile has one, otherwise initial on its colour. */
    static FrameLayout avatar(Screen s, JSONObject u, int sizeDp) {
        FrameLayout f = new FrameLayout(s.act);
        GradientDrawable circle = new GradientDrawable();
        circle.setShape(GradientDrawable.OVAL);
        int color;
        try {
            color = Color.parseColor(u.optString("avatar_color", "#ffa43a"));
        } catch (IllegalArgumentException e) {
            color = Ui.ACCENT;
        }
        circle.setColor(color);
        f.setBackground(circle);
        f.setClipToOutline(true);
        String name = u.optString("display_name", u.optString("username", "?"));
        TextView initial = Ui.title(s.act, name.isEmpty() ? "?" : name.substring(0, 1).toUpperCase(), sizeDp * 0.42f);
        initial.setGravity(Gravity.CENTER);
        f.addView(initial, new FrameLayout.LayoutParams(-1, -1));
        String url = u.optString("avatar", "");
        if (!url.isEmpty() && !"null".equals(url)) {
            ImageView img = new ImageView(s.act);
            img.setScaleType(ImageView.ScaleType.CENTER_CROP);
            Images.load(img, url);
            f.addView(img, new FrameLayout.LayoutParams(-1, -1));
        }
        StateListDrawable ring = new StateListDrawable();
        GradientDrawable on = new GradientDrawable();
        on.setShape(GradientDrawable.OVAL);
        on.setStroke(s.dp(4), Ui.ACCENT);
        ring.addState(new int[]{android.R.attr.state_selected}, on);
        ring.addState(new int[]{}, new GradientDrawable());
        f.setForeground(ring);
        return f;
    }
}

/** Waiting (session check at launch). */
final class LoadingScreen extends Screen {
    private final String message;

    LoadingScreen(MainActivity act, String message) {
        super(act);
        this.message = message;
    }

    @Override
    View create() {
        FrameLayout[] root = new FrameLayout[1];
        LinearLayout box = StartScreens.centered(this, root);
        StartScreens.logo(this, box);
        ProgressBar p = new ProgressBar(act);
        box.addView(p, Ui.margins(act, 0, 24, 0, 12));
        TextView t = Ui.text(act, message, 16, Ui.MUTED);
        t.setGravity(Gravity.CENTER);
        box.addView(t);
        return root[0];
    }
}

/** Server address (first launch, or server unreachable). */
final class SetupScreen extends Screen {
    private final String error;

    SetupScreen(MainActivity act, String error) {
        super(act);
        this.error = error;
    }

    @Override
    View create() {
        FrameLayout[] root = new FrameLayout[1];
        LinearLayout box = StartScreens.centered(this, root);
        StartScreens.logo(this, box);
        TextView title = Ui.title(act, Tr.t("Adresse du serveur Noxa"), 26);
        title.setPadding(0, dp(16), 0, dp(6));
        box.addView(title);
        TextView hint = Ui.text(act, Tr.t("Exemple : https://noxa.mondomaine.fr ou 192.168.1.20:8420"), 15, Ui.MUTED);
        hint.setPadding(0, 0, 0, dp(18));
        box.addView(hint);

        EditText input = Ui.input(act, "https://…", false);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setImeOptions(EditorInfo.IME_ACTION_GO);
        input.setText(Api.server() == null ? "" : Api.server());
        box.addView(input, new LinearLayout.LayoutParams(dp(560), ViewGroup.LayoutParams.WRAP_CONTENT));

        TextView status = Ui.text(act, error == null ? "" : error, 16, Ui.ERROR);
        status.setGravity(Gravity.CENTER);
        status.setPadding(0, dp(12), 0, dp(12));
        box.addView(status, new LinearLayout.LayoutParams(dp(560), ViewGroup.LayoutParams.WRAP_CONTENT));

        Button go = Ui.button(act, Tr.t("Continuer"), true);
        box.addView(go);
        Runnable submit = () -> {
            String url = Api.normalize(input.getText().toString());
            if (url == null) {
                status.setText(Tr.t("Saisissez l'adresse du serveur."));
                return;
            }
            status.setTextColor(Ui.MUTED);
            status.setText(Tr.t("Connexion à ") + url + "…");
            go.setEnabled(false);
            Api.run(() -> Api.probe(url), err -> {
                go.setEnabled(true);
                if (err != null) {
                    status.setTextColor(Ui.ERROR);
                    status.setText(err);
                    return;
                }
                Api.setServer(url);
                act.start();
            }, null);
        };
        go.setOnClickListener(v -> submit.run());
        input.setOnEditorActionListener((v, id, ev) -> {
            submit.run();
            return true;
        });
        input.requestFocus();
        return root[0];
    }
}

/** Sign-in: username and password, then two-factor code when the account has it. */
final class LoginScreen extends Screen {
    private LinearLayout box;
    private TextView status;

    LoginScreen(MainActivity act) {
        super(act);
    }

    @Override
    View create() {
        FrameLayout[] root = new FrameLayout[1];
        box = StartScreens.centered(this, root);
        credentials();
        return root[0];
    }

    private void header(String title, String hint) {
        box.removeAllViews();
        StartScreens.logo(this, box);
        TextView t = Ui.title(act, title, 26);
        t.setPadding(0, dp(16), 0, dp(6));
        box.addView(t);
        TextView h = Ui.text(act, hint, 15, Ui.MUTED);
        h.setGravity(Gravity.CENTER);
        h.setPadding(0, 0, 0, dp(18));
        box.addView(h);
    }

    private TextView status() {
        status = Ui.text(act, "", 16, Ui.ERROR);
        status.setGravity(Gravity.CENTER);
        status.setPadding(0, dp(10), 0, dp(10));
        return status;
    }

    private void credentials() {
        header(Tr.t("Connexion"), Api.server());
        EditText user = Ui.input(act, Tr.t("Identifiant"), false);
        EditText pass = Ui.input(act, Tr.t("Mot de passe"), true);
        pass.setImeOptions(EditorInfo.IME_ACTION_GO);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(dp(460), ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.bottomMargin = dp(12);
        box.addView(user, lp);
        box.addView(pass, new LinearLayout.LayoutParams(dp(460), ViewGroup.LayoutParams.WRAP_CONTENT));
        box.addView(status(), new LinearLayout.LayoutParams(dp(460), ViewGroup.LayoutParams.WRAP_CONTENT));
        LinearLayout buttons = Ui.row(act);
        Button go = Ui.button(act, Tr.t("Se connecter"), true);
        Button withCode = Ui.button(act, Tr.t("Se connecter avec un code"), false);
        Button server = Ui.button(act, Tr.t("Changer de serveur"), false);
        buttons.addView(go, Ui.margins(act, 0, 0, 12, 0));
        buttons.addView(withCode, Ui.margins(act, 0, 0, 12, 0));
        buttons.addView(server);
        withCode.setOnClickListener(v -> act.reset(new CodeLoginScreen(act)));
        box.addView(buttons);
        Runnable submit = () -> {
            status.setText("");
            go.setEnabled(false);
            Api.send("POST", "/api/login", Api.json("username", user.getText().toString(), "password",
                    pass.getText().toString(), "device_name", StartScreens.deviceName()), r -> {
                go.setEnabled(true);
                if (r.optBoolean("two_factor")) secondFactor(r.optString("ticket"));
                else act.afterLogin(true);
            }, e -> {
                go.setEnabled(true);
                status.setText(e.getMessage());
            });
        };
        go.setOnClickListener(v -> submit.run());
        pass.setOnEditorActionListener((v, id, ev) -> {
            submit.run();
            return true;
        });
        server.setOnClickListener(v -> act.reset(new SetupScreen(act, null)));
        user.requestFocus();
    }

    private void secondFactor(String ticket) {
        header(Tr.t("Double authentification"), Tr.t("Saisissez le code à 6 chiffres de votre application d'authentification,\n")
                + Tr.t("ou l'un de vos codes de secours."));
        EditText code = Ui.input(act, Tr.t("Code"), false);
        code.setImeOptions(EditorInfo.IME_ACTION_GO);
        code.setGravity(Gravity.CENTER);
        code.setTextSize(24);
        box.addView(code, new LinearLayout.LayoutParams(dp(320), ViewGroup.LayoutParams.WRAP_CONTENT));
        box.addView(status(), new LinearLayout.LayoutParams(dp(460), ViewGroup.LayoutParams.WRAP_CONTENT));
        LinearLayout buttons = Ui.row(act);
        Button go = Ui.button(act, Tr.t("Valider"), true);
        Button back = Ui.button(act, Tr.t("Retour"), false);
        buttons.addView(go, Ui.margins(act, 0, 0, 12, 0));
        buttons.addView(back);
        box.addView(buttons);
        Runnable submit = () -> {
            go.setEnabled(false);
            Api.send("POST", "/api/login/2fa", Api.json("ticket", ticket, "code", code.getText().toString().replace(" ", ""),
                    "device_name", StartScreens.deviceName()), r -> {
                go.setEnabled(true);
                if (r.optBoolean("recovery_used")) {
                    Ui.toast(act, Tr.t("Code de secours utilisé. Il en reste ") + r.optInt("recovery_left") + ".");
                }
                act.afterLogin(true);
            }, e -> {
                go.setEnabled(true);
                status.setText(e.getMessage());
                if (e.code == 401 && (e.getMessage().startsWith("Délai") || e.getMessage().startsWith("Timed out"))) credentials();
            });
        };
        go.setOnClickListener(v -> submit.run());
        code.setOnEditorActionListener((v, id, ev) -> {
            submit.run();
            return true;
        });
        back.setOnClickListener(v -> credentials());
        code.requestFocus();
    }
}

/**
 * Sign-in with a code (default): the TV shows a code and a QR code; a person already signed in opens
 * <server>/link on a phone or a computer and accepts. No password typed with the remote.
 */
final class CodeLoginScreen extends Screen {
    private final Handler handler = new Handler(Looper.getMainLooper());
    private TextView code, status;
    private ImageView qr;
    private String secret;
    private long interval = 3000;
    private boolean stopped;

    CodeLoginScreen(MainActivity act) {
        super(act);
    }

    @Override
    View create() {
        FrameLayout[] root = new FrameLayout[1];
        LinearLayout box = StartScreens.centered(this, root);
        StartScreens.logo(this, box);
        TextView t = Ui.title(act, Tr.t("Se connecter avec un code"), 26);
        t.setPadding(0, dp(16), 0, dp(18));
        box.addView(t);

        LinearLayout row = Ui.row(act);
        row.setGravity(Gravity.CENTER_VERTICAL);
        LinearLayout left = Ui.column(act);
        left.addView(Ui.text(act, Tr.t("Sur votre téléphone ou votre ordinateur, ouvrez :"), 17, Ui.MUTED));
        TextView url = Ui.title(act, Api.server() + "/link", 22);
        url.setTextColor(Ui.ACCENT);
        url.setPadding(0, dp(4), 0, dp(14));
        left.addView(url);
        left.addView(Ui.text(act, Tr.t("puis saisissez ce code :"), 17, Ui.MUTED));
        code = Ui.title(act, "····-····", 48);
        code.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
        code.setLetterSpacing(0.08f);
        code.setPadding(0, dp(6), 0, dp(10));
        left.addView(code);
        left.addView(Ui.text(act, Tr.t("Ou scannez le QR code avec l'appareil photo du téléphone."), 15, Ui.MUTED));
        row.addView(left, new LinearLayout.LayoutParams(dp(520), ViewGroup.LayoutParams.WRAP_CONTENT));
        qr = new ImageView(act);
        qr.setBackgroundColor(Color.WHITE);
        row.addView(qr, Ui.margins(act, 32, 0, 0, 0));
        box.addView(row);

        status = Ui.text(act, "", 16, Ui.MUTED);
        status.setGravity(Gravity.CENTER);
        status.setPadding(0, dp(18), 0, dp(14));
        box.addView(status, new LinearLayout.LayoutParams(dp(760), ViewGroup.LayoutParams.WRAP_CONTENT));

        LinearLayout buttons = Ui.row(act);
        Button again = Ui.button(act, Tr.t("Nouveau code"), false);
        Button password = Ui.button(act, Tr.t("Identifiant et mot de passe"), false);
        Button server = Ui.button(act, Tr.t("Changer de serveur"), false);
        buttons.addView(again, Ui.margins(act, 0, 0, 12, 0));
        buttons.addView(password, Ui.margins(act, 0, 0, 12, 0));
        buttons.addView(server);
        box.addView(buttons);
        again.setOnClickListener(v -> ask());
        password.setOnClickListener(v -> act.reset(new LoginScreen(act)));
        server.setOnClickListener(v -> act.reset(new SetupScreen(act, null)));
        password.requestFocus();
        ask();
        return root[0];
    }

    /** New code: shown with its QR code, then the server is asked every few seconds whether it was accepted. */
    private void ask() {
        handler.removeCallbacksAndMessages(null);
        secret = null;
        status.setTextColor(Ui.MUTED);
        status.setText(Tr.t("Demande d'un code…"));
        Api.send("POST", "/api/link/start", Api.json("name", StartScreens.deviceName(), "kind", "device"), r -> {
            if (stopped) return;
            secret = r.optString("secret");
            interval = Math.max(2, r.optInt("interval", 3)) * 1000L;
            code.setText(r.optString("display"));
            Bitmap b = StartScreens.qr(Api.server() + r.optString("path"), dp(220));
            qr.setImageBitmap(b);
            qr.setVisibility(b == null ? View.GONE : View.VISIBLE);
            status.setText(Tr.t("En attente de validation… (le code change toutes les 10 minutes)"));
            handler.postDelayed(this::poll, interval);
        }, e -> {
            if (stopped) return;
            if (e.code == 404 || e.code == 405) {
                act.reset(new LoginScreen(act));  // server older than 5.0: no sign-in with a code
                return;
            }
            status.setTextColor(Ui.ERROR);
            status.setText(e.getMessage());
            handler.postDelayed(this::ask, 15000);
        });
    }

    private void poll() {
        if (stopped || secret == null) return;
        String asked = secret;
        Api.send("POST", "/api/link/poll", Api.json("secret", asked), r -> {
            if (stopped || !asked.equals(secret)) return;
            String state = r.optString("status");
            if ("approved".equals(state)) {
                stopped = true;
                act.afterLogin(true);
            } else if ("denied".equals(state)) {
                Ui.toast(act, Tr.t("Connexion refusée. Un nouveau code s'affiche."));
                ask();
            } else {
                handler.postDelayed(this::poll, interval);
            }
        }, e -> {
            if (stopped || !asked.equals(secret)) return;
            if (e.code == 410) ask();  // code expired: a new one
            else handler.postDelayed(this::poll, interval * 2);  // network hiccup: asked again a little later
        });
    }

    @Override
    void onDestroy() {
        stopped = true;
        handler.removeCallbacksAndMessages(null);
    }
}

/** "Who's watching?": the household's profiles, with PIN code, password or two-factor code when needed. */
final class ProfilesScreen extends Screen {
    private final JSONArray profiles;

    ProfilesScreen(MainActivity act, JSONArray profiles) {
        super(act);
        this.profiles = profiles;
    }

    @Override
    View create() {
        FrameLayout root = new FrameLayout(act);
        root.setBackgroundColor(Ui.BG);
        LinearLayout box = Ui.column(act);
        box.setGravity(Gravity.CENTER_HORIZONTAL);
        TextView t = Ui.title(act, Tr.t("Qui regarde ?"), 34);
        t.setPadding(0, 0, 0, dp(36));
        box.addView(t);
        HorizontalScrollView scroll = new HorizontalScrollView(act);
        scroll.setHorizontalScrollBarEnabled(false);
        scroll.setClipChildren(false);
        LinearLayout row = Ui.row(act);
        row.setPadding(dp(24), dp(16), dp(24), dp(16));
        row.setClipChildren(false);
        row.setClipToPadding(false);  // the selected badge, enlarged, spills into the margin: not clipped
        View first = null, current = null;
        for (int i = 0; i < profiles.length(); i++) {
            JSONObject p = profiles.optJSONObject(i);
            if (p == null) continue;
            View tile = tile(p);
            row.addView(tile, Ui.margins(act, 18, 0, 18, 0));
            if (first == null) first = tile;
            if (p.optBoolean("current")) current = tile;
        }
        scroll.addView(row);
        box.addView(scroll);
        root.addView(box, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER));
        View focus = current != null ? current : first;
        if (focus != null) focus.post(focus::requestFocus);
        return root;
    }

    private View tile(JSONObject p) {
        LinearLayout tile = Ui.column(act);
        tile.setGravity(Gravity.CENTER_HORIZONTAL);
        tile.setFocusable(true);
        tile.setClipChildren(false);
        tile.setClipToPadding(false);
        tile.setPadding(0, dp(8), 0, 0);
        FrameLayout av = StartScreens.avatar(this, p, 128);
        tile.addView(av, new LinearLayout.LayoutParams(dp(128), dp(128)));
        TextView name = Ui.oneLine(Ui.text(act, p.optString("display_name"), 18, Ui.MUTED));
        name.setGravity(Gravity.CENTER);
        name.setPadding(0, dp(12), 0, 0);
        tile.addView(name, new LinearLayout.LayoutParams(dp(150), ViewGroup.LayoutParams.WRAP_CONTENT));
        tile.setOnFocusChangeListener((v, has) -> {
            av.animate().scaleX(has ? 1.08f : 1f).scaleY(has ? 1.08f : 1f).setDuration(140).start();
            av.setSelected(has);
            name.setTextColor(has ? Ui.TEXT : Ui.MUTED);
            name.setTypeface(has ? Typeface.DEFAULT_BOLD : Typeface.DEFAULT);
        });
        tile.setOnClickListener(v -> choose(p));
        return tile;
    }

    private void choose(JSONObject p) {
        if (p.optBoolean("current")) {
            act.openBrowse();
            return;
        }
        String needs = p.optString("needs", "none");
        boolean code = p.optBoolean("needs_code");
        if ("none".equals(needs) && !code) {
            switchTo(p, Api.json());
            return;
        }
        LinearLayout form = Ui.column(act);
        form.setPadding(dp(24), dp(12), dp(24), 0);
        EditText secret = null;
        if (!"none".equals(needs)) {
            secret = Ui.input(act, "pin".equals(needs) ? Tr.t("Code PIN") : Tr.t("Mot de passe"), true);
            if ("pin".equals(needs)) {
                secret.setInputType(InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_VARIATION_PASSWORD);
            }
            form.addView(secret, Ui.margins(act, 0, 0, 0, 12));
        }
        EditText otp = null;
        if (code) {
            otp = Ui.input(act, Tr.t("Code de double authentification"), false);
            form.addView(otp);
        }
        final EditText s = secret, o = otp;
        AlertDialog d = Ui.dialog(act).setTitle(p.optString("display_name")).setView(form)
                .setPositiveButton(Tr.t("Valider"), (dlg, w) -> {
                    JSONObject body = Api.json();
                    try {
                        if (s != null) body.put("pin".equals(needs) ? "pin" : "password", s.getText().toString());
                        if (o != null) body.put("code", o.getText().toString().replace(" ", ""));
                    } catch (org.json.JSONException ignored) {
                        // literal keys
                    }
                    switchTo(p, body);
                })
                .setNegativeButton(Tr.t("Annuler"), null).create();
        d.show();
        View focus = s != null ? s : o;
        if (focus != null) focus.requestFocus();
    }

    private void switchTo(JSONObject p, JSONObject body) {
        Api.send("POST", "/api/profiles/" + p.optString("id") + "/switch", body, r -> act.openBrowse(),
                e -> Ui.toast(act, e.getMessage()));
    }
}
