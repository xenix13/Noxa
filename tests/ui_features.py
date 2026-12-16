"""Browser run of the new features (Playwright) + screenshots: chapter thumbnails, scheduled tasks,
live TV, "Watch together".

python3 tests/ui_features.py <screenshot_folder> <test_video.webm>
"""
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_api import STATIC, TMDB, Client, media_root, wait_scan  # noqa: E402,F401
from tests.ui_smoke_stub import STUB, serve_webm  # noqa: E402

from playwright.sync_api import sync_playwright  # noqa: E402

from noxa.api import Ctx, build_app  # noqa: E402
from noxa.web import Server, make_handler  # noqa: E402

out = sys.argv[1] if len(sys.argv) > 1 else "captures"
webm = sys.argv[2]
os.makedirs(out, exist_ok=True)
work = tempfile.mkdtemp()
media = os.path.join(work, "media")
shutil.copytree(media_root(), media)
from noxa import scanner  # noqa: E402
scanner.RECENT_SECONDS = 0
ctx = Ctx(os.path.join(work, "data"), STATIC)
server = Server(("127.0.0.1", 0), make_handler(build_app(ctx)))
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_address[1]}"
ctx.tasks.start()
admin = Client(base)
assert admin.call("POST", "/api/setup", {"username": "alex", "password": "motdepasse1", "display_name": "Alex"},
                  headers={"X-Setup-Code": ctx.setup_code})[0] == 200
admin.call("PUT", "/api/admin/settings", {"tmdb_key": TMDB.key})
for name, kind, sub in (("Films", "movie", "films"), ("Séries", "show", "series"), ("Animes", "show", "animes")):
    wait_scan(admin)
    admin.call("POST", "/api/admin/libraries", {"name": name, "kind": kind, "paths": [os.path.join(media, sub)]})
wait_scan(admin)
admin.call("POST", "/api/admin/users", {"username": "lea", "password": "motdepasse2", "display_name": "Léa",
                                        "avatar_color": "#4c9aff"})
lea = Client(base)
lea.call("POST", "/api/login", {"username": "lea", "password": "motdepasse2"})

# live TV: local M3U list (test video files) + XMLTV guide
films = os.path.join(media, "films")
mp4 = os.path.join(films, "Le Grand Voyage (2019)", "Le Grand Voyage (2019).mp4")
now = time.time()


def t(sec):
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(sec))


chans = [("tf", "Voyage TV", "Généralistes"), ("fr2", "Deux", "Généralistes"), ("arte", "Culture+", "Généralistes"),
         ("info", "Info 24", "Info"), ("sport", "Sport Max", "Sport"), ("ciné", "Ciné Club", "Cinéma"),
         ("kids", "Petits Loups", "Jeunesse"), ("docs", "Planète Docs", "Découverte")]
shows = ["Le journal", "La météo", "Série policière", "Documentaire animalier", "Magazine", "Film : Le Grand Voyage",
         "Dessins animés", "Débat", "Football : finale", "Jeu télévisé"]
xml = ['<?xml version="1.0" encoding="UTF-8"?><tv>']
for i, (cid, name, _) in enumerate(chans):
    xml.append(f'<channel id="{cid}"><display-name>{name}</display-name></channel>')
    start = now - 1500 - i * 300
    for k in range(10):
        dur = 1800 + ((i * 7 + k * 13) % 5) * 900
        xml.append(f'<programme start="{t(start)}" stop="{t(start + dur)}" channel="{cid}"><title>{shows[(i + k) % len(shows)]}</title>'
                   f'<desc>Résumé de l’émission numéro {k + 1}.</desc><category>Divers</category></programme>')
        start += dur
xml.append("</tv>")
with open(os.path.join(work, "guide.xml"), "w", encoding="utf-8") as f:
    f.write("".join(xml))
with open(os.path.join(work, "tv.m3u"), "w", encoding="utf-8") as f:
    f.write(f'#EXTM3U url-tvg="{os.path.join(work, "guide.xml")}"\n')
    for n, (cid, name, grp) in enumerate(chans, 1):
        f.write(f'#EXTINF:-1 tvg-id="{cid}" tvg-chno="{n}" group-title="{grp}",{name}\n{mp4}\n')
st, r = admin.call("POST", "/api/admin/live/sources", {"name": "Box TV", "m3u_url": os.path.join(work, "tv.m3u")})
assert st == 200 and r["sources"][0]["channels"] == 8, r

errors, failures = [], []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print("ÉCHEC :", msg)


def cookies(client):
    return [{"name": c.name, "value": c.value, "url": base} for c in client.jar]


def browser_ctx(browser, client, mobile=False):
    bctx = browser.new_context(viewport={"width": 390, "height": 844} if mobile else {"width": 1440, "height": 900},
                               bypass_csp=True, device_scale_factor=2 if mobile else 1)
    bctx.route("**/vendor/hls.min.js", lambda r: r.fulfill(status=200, content_type="text/javascript", body=STUB))
    bctx.route("**/__test.webm", serve_webm(webm))
    bctx.add_cookies(cookies(client))
    page = bctx.new_page()
    page.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))
    page.on("console", lambda m: errors.append(f"[{m.type}] {m.text}") if m.type == "error" and "404" not in m.text
            and "Failed to load resource" not in m.text else None)
    page.on("response", lambda r: errors.append(f"[{r.status}] {r.url}") if r.status >= 500 else None)
    return bctx, page


kaze = ctx.db.one("SELECT id FROM items WHERE key LIKE '%Kaze no Michi - 01%'")["id"]
voyage = ctx.db.one("SELECT id FROM items WHERE type='movie' AND title='Le Grand Voyage'")["id"]

with sync_playwright() as pw:
    # PW_CHROMIUM: path of a Chromium already installed (when Playwright's own download is missing)
    exe = os.environ.get("PW_CHROMIUM")
    browser = pw.chromium.launch(executable_path=exe, args=["--no-sandbox"]) if exe else pw.chromium.launch()
    bctx, page = browser_ctx(browser, admin)

    # --- installable web app: Chrome must report no problem (manifest, icons, service worker)
    page.goto(base + "/#/")
    page.wait_for_selector(".topbar")
    page.evaluate("navigator.serviceWorker.ready")
    cdp = bctx.new_cdp_session(page)
    errs = cdp.send("Page.getInstallabilityErrors").get("installabilityErrors")
    check(errs == [], f"application installable ({errs})")
    check(cdp.send("Page.getAppManifest").get("errors") == [], "manifeste sans erreur")

    # --- Seerr: more than the connection to Seerr
    page.goto(base + "/#/admin/requests")
    page.wait_for_selector("text=Clé d’API de Seerr")
    check(page.locator("text=Relier Seerr").count() == 0, "section « Relier Seerr à Noxa » retirée")
    page.screenshot(path=f"{out}/01-admin-seerr.png", full_page=True)

    # --- chapters: title page and player
    page.goto(base + f"/#/item/{kaze}")
    page.wait_for_selector(".block:has-text('Chapitres') .chapter-card")
    check(page.locator(".block .chapter-card").count() == 5, "chapitres sur la fiche")
    page.wait_for_function("[...document.querySelectorAll('.chapter-card img')].every((i) => i.complete && i.naturalWidth)", timeout=60000)
    page.locator(".block:has-text('Chapitres')").scroll_into_view_if_needed()
    page.screenshot(path=f"{out}/02-fiche-chapitres.png")
    page.click(".block .chapter-card:has-text('Partie A')")
    try:
        page.wait_for_function("document.querySelector('video') && document.querySelector('video').currentTime > 39", timeout=60000)
    except Exception:
        page.screenshot(path=f"{out}/debug.png")
        print(page.evaluate("(() => { const v = document.querySelector('video'); return v ? [v.currentTime, v.paused, v.src, v.readyState, location.hash] : null; })()"))
        raise
    check(True, "lecture depuis un chapitre de la fiche")
    page.mouse.move(700, 420)
    page.click("button[aria-label='Chapitres']")
    page.wait_for_selector(".chapter-panel .chapter-card.on")
    page.wait_for_timeout(500)
    check(page.inner_text(".chapter-card.on .chapter-name") in ("Opening", "Partie A"), "chapitre en cours en surbrillance")
    page.locator(".chapter-panel .chapter-card:has-text('Ending')").focus()
    page.screenshot(path=f"{out}/03-lecteur-chapitres.png")
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("Enter")
    page.wait_for_function("document.querySelector('.chapter-panel').hidden")
    page.wait_for_timeout(500)
    tnow = page.evaluate("document.querySelector('video').currentTime")
    check(40 <= tnow < 50, f"saut au chapitre choisi au clavier (Partie A) : {tnow}")

    # --- end of episode: configurable countdown (5 s by default), can be cancelled
    ep1 = page.evaluate("location.hash")
    page.evaluate("document.querySelector('video').dispatchEvent(new Event('ended'))")
    page.wait_for_selector(".next-card.end:not([hidden])")
    check("dans 5 s" in page.inner_text(".next-card.end") or "dans 4 s" in page.inner_text(".next-card.end"),
          "compte à rebours de 5 s à la fin de l'épisode")
    page.screenshot(path=f"{out}/03b-fin-episode.png")
    page.click(".next-card.end >> text=Annuler")
    page.wait_for_timeout(6500)
    check(page.evaluate("location.hash") == ep1 and "dans" not in page.inner_text(".next-card"),
          "« Annuler » arrête le compte à rebours")
    page.click(".next-card >> text=Fermer")
    page.evaluate("document.querySelector('video').dispatchEvent(new Event('ended'))")
    page.wait_for_function(f"location.hash !== {ep1!r}", timeout=9000)
    check("/play/" in page.evaluate("location.hash"), "épisode suivant lancé à la fin du compte à rebours")

    # --- mini player: playback continues during navigation
    ep2 = page.evaluate("location.hash")
    page.wait_for_function("document.querySelector('video') && document.querySelector('video').currentTime > 1", timeout=60000)
    page.mouse.move(700, 420)
    page.click("button[aria-label='Réduire le lecteur']")
    page.wait_for_selector("#mini-dock .player.mini")
    page.goto(base + "/#/search")
    page.wait_for_timeout(300)
    t1 = page.evaluate("document.querySelector('#mini-dock video').currentTime")
    page.wait_for_timeout(2000)
    t2 = page.evaluate("document.querySelector('#mini-dock video').currentTime")
    check(t2 > t1 and page.locator("#app .player").count() == 0, f"lecture continue en réduit ({t1:.1f} -> {t2:.1f})")
    page.screenshot(path=f"{out}/03c-lecteur-reduit.png")
    page.hover("#mini-dock .player")
    page.click("button[aria-label='Agrandir le lecteur']")
    page.wait_for_selector("#app .player:not(.mini)")
    t3 = page.evaluate("document.querySelector('video').currentTime")
    check(page.evaluate("location.hash") == ep2 and t3 >= t2 and page.locator("video").count() == 1,
          f"agrandi sans recharger ({t3:.1f})")
    page.mouse.move(700, 420)
    page.click("button[aria-label='Réduire le lecteur']")
    page.wait_for_selector("#mini-dock .player.mini")
    page.hover("#mini-dock .player")
    page.click("button[aria-label='Fermer le lecteur']")
    page.wait_for_function("!document.querySelector('#mini-dock .player')")
    check(True, "fermeture du lecteur réduit")

    # --- "mark as watched" from Continue and Up next, then "Undo"
    ctx.db.run("UPDATE items SET duration_ms=7200000 WHERE id=?", (voyage,))  # test files: 12 s
    st, p = lea.call("POST", "/api/play", {"id": voyage})
    lea.call("POST", "/api/progress", {"id": voyage, "position": 600000, "duration": 7200000, "stream": p["stream"],
                                       "state": "playing"})
    lea.call("POST", "/api/stop", {"stream": p["stream"]})
    lctx, lpage = browser_ctx(browser, lea)
    lpage.goto(base + "/#/")
    slot = ".wide-row .card-slot:has-text('Le Grand Voyage')"
    lpage.wait_for_selector(slot)
    lpage.hover(slot)
    lpage.screenshot(path=f"{out}/03d-marquer-vu.png")
    lpage.click(f"{slot} button.card-watch")
    lpage.wait_for_selector(".toast:has-text('marqué comme vu')")
    lpage.wait_for_function(f"!document.querySelector(\".wide-row .card-slot a[href*='/play/{voyage}']\")")
    check(lea.call("GET", f"/api/items/{voyage}")[1]["watched"], "film marqué vu depuis l'accueil")
    lpage.click(".toast-action")
    lpage.wait_for_selector(slot)
    d = lea.call("GET", f"/api/items/{voyage}")[1]
    check(not d["watched"] and d["position"] == 600000, f"« Annuler » remet la reprise ({d['watched']}, {d['position']})")
    lctx.close()

    # --- order of the home page and of the top bar (Settings → Home / Top bar)
    lctx, lpage = browser_ctx(browser, lea)
    lpage.goto(base + "/#/settings")
    lpage.wait_for_selector(".settings-nav")
    check(lpage.locator(".settings-group-title").all_inner_texts() == ["MON COMPTE"] or
          [t.lower() for t in lpage.locator(".settings-group-title").all_inner_texts()] == ["mon compte"],
          "un simple utilisateur ne voit que « Mon compte »")
    lpage.goto(base + "/#/settings/layout")  # a sub-tab of "Appearance" since the settings were grouped
    lpage.wait_for_selector(".layout-list")
    home_list = ".panel:has(h2:text-is('Accueil')) .layout-list"
    up = f"{home_list} button[aria-label='Monter Films']"
    while lpage.is_enabled(up):  # up to the top of the list
        lpage.click(up)
        lpage.wait_for_timeout(250)
    lpage.click(f"{home_list} .layout-item[data-key='watchlist'] .toggle")
    nav_list = ".panel:has(h2:text-is('Barre du haut')) .layout-list"
    lpage.click(f"{nav_list} .layout-item[data-key='watchlist'] .toggle")
    lpage.wait_for_timeout(400)
    lpage.click(f"{nav_list} button[aria-label='Monter TV en direct']")
    lpage.wait_for_timeout(400)
    links = lpage.eval_on_selector_all("header .nav .nav-link", "els => els.map((e) => e.textContent)")
    check("À regarder" not in links and links.index("TV en direct") < links.index("Animes"),
          f"barre du haut réordonnée sans recharger : {links}")
    lpage.locator(".panel:has(h2:text-is('Accueil'))").scroll_into_view_if_needed()
    lpage.screenshot(path=f"{out}/03e-reglages-ordre.png")
    lpage.goto(base + "/#/")
    lpage.wait_for_selector(".row-title")
    rows = lpage.eval_on_selector_all(".content .row-title", "els => els.map((e) => e.textContent)")
    # animations: once played, everything is visible (no row or picture left transparent)
    lpage.wait_for_timeout(1500)
    stuck = lpage.evaluate("""[...document.querySelectorAll('.content .row, .content .card, .content img')]
      .filter((e) => e.getBoundingClientRect().top < innerHeight && getComputedStyle(e).opacity !== '1').length""")
    check(stuck == 0, f"animations terminées : {stuck} éléments encore transparents")
    check(rows and rows[0].startswith("Ajoutés récemment · Films") and "À regarder" not in rows, f"accueil réordonné : {rows}")
    lea.call("PUT", "/api/me/prefs", {"home_order": [], "home_hidden": [], "nav_order": [], "nav_hidden": []})
    # --- title page: similar titles (genres, director, actors)
    lpage.goto(base + f"/#/item/{voyage}")
    lpage.wait_for_selector("section.block h2:text-is('Films similaires')")
    check(lpage.locator("section.block:has(h2:text-is('Films similaires')) .card:has-text('Brume')").count() == 1,
          "Brume dans les films similaires au Grand Voyage")
    lctx.close()

    # --- scheduled tasks
    # --- Settings: grouped menu, one page per topic, search, old addresses
    page.goto(base + "/#/admin")
    page.wait_for_selector(".settings-head h2:text-is('Vue d’ensemble')")
    groups = [t.lower() for t in page.locator(".settings-group-title").all_inner_texts()]
    check(groups == ["mon compte", "serveur", "médiathèque", "lecture et diffusion"], f"groupes du menu : {groups}")
    page.screenshot(path=f"{out}/40-parametres-vue-ensemble.png")
    for sec, needle in (("users", ".user-row"), ("update", "#update"), ("libraries", ".user-row"), ("shares", ".settings-body > *"),
                        ("metadata", "text=Clé TMDB et langue"), ("detection", "text=Webhook Radarr / Sonarr"),
                        ("requests", "text=Clé d’API de Seerr"), ("transcoding", "text=Carte graphique"),
                        ("subtitles", "text=Son 5.1 / 7.1"), ("downloads", "text=Visionnage hors ligne"), ("live", "text=Sources de chaînes")):
        page.goto(base + f"/#/admin/{sec}")
        page.wait_for_selector(needle)
        page.wait_for_timeout(400)
        page.screenshot(path=f"{out}/41-parametres-{sec}.png")
    for sec in ("profile", "playback", "appearance"):
        page.goto(base + f"/#/settings/{sec}")
        page.wait_for_selector(".settings-body .panel")
        page.wait_for_timeout(400)
        page.screenshot(path=f"{out}/42-parametres-{sec}.png")
    # profile picture: picked, cropped, shown in the top bar; no more "Administration" link in the menu
    pic = os.path.join(work, "photo.png")
    import subprocess as _sp
    _sp.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=640x480", "-frames:v", "1", "-y", pic], check=True)
    page.goto(base + "/#/settings/profile")
    page.wait_for_selector("text=Choisir une photo")
    page.set_input_files(".avatar-actions input[type=file]", pic)
    page.wait_for_selector(".user-btn .avatar img")
    page.wait_for_selector("text=Retirer la photo")
    check(page.evaluate("document.querySelector('.user-btn .avatar img').naturalWidth") == 256, "photo de profil recadrée en 256 px")
    page.wait_for_timeout(400)
    page.screenshot(path=f"{out}/46-photo-profil.png")
    page.click(".user-btn")
    menu_links = page.locator(".user-menu:not(.notif-menu)").inner_text()
    check("Administration" not in menu_links and "Paramètres" in menu_links, f"menu du profil : {menu_links!r}")
    page.keyboard.press("Escape")
    page.click("text=Retirer la photo")
    page.wait_for_selector("text=Choisir une photo")
    check(page.locator(".user-btn .avatar img").count() == 0, "photo retirée")
    page.goto(base + "/#/admin/settings")  # ancienne adresse
    page.wait_for_selector(".settings-head h2")
    head = page.inner_text(".settings-head h2")
    check(head == "Métadonnées et demandes", f"ancienne adresse #/admin/settings : {head}")
    page.fill(".settings-search", "carte graphique")
    visible = [t for t in page.locator(".settings-link:visible").all_inner_texts()]
    check(visible == ["Conversion et son"], f"recherche « carte graphique » : {visible}")
    page.fill(".settings-search", "radarr")
    visible = sorted(page.locator(".settings-link:visible").all_inner_texts())
    check(visible == ["Bibliothèques", "Métadonnées et demandes"], f"recherche « radarr » : {visible}")
    page.wait_for_timeout(400)
    page.screenshot(path=f"{out}/43-parametres-recherche.png")
    page.press(".settings-search", "Enter")
    page.wait_for_timeout(600)
    head = page.inner_text(".settings-head h2")
    check(head == visible[0], f"Entrée ouvre le premier résultat : {head}")

    page.goto(base + "/#/admin/tasks")
    page.wait_for_selector(".task-row")
    n_tasks = page.locator(".task-row").count()
    check(n_tasks >= 7, f"tâches planifiées ({n_tasks})")
    page.screenshot(path=f"{out}/04-taches.png", full_page=True)
    page.click(".task-row:has-text('Détecter les intros') button:has-text('Réglages')")
    page.wait_for_selector(".modal:has-text('Planification')")
    page.screenshot(path=f"{out}/05-tache-reglages.png")
    page.select_option(".modal select >> nth=0", "weekly")
    page.locator(".modal input[type=time]").fill("02:30")
    page.click(".modal button.primary")
    page.wait_for_selector(".task-row:has-text('Détecter les intros') :text('Chaque dimanche à 02:30')")
    page.click(".task-row:has-text('Extraire les images') button:has-text('Lancer')")
    page.wait_for_selector(".task-row:has-text('Extraire les images') :text('Terminée')", timeout=60000)
    page.screenshot(path=f"{out}/06-tache-terminee.png", full_page=True)

    # --- live TV
    page.goto(base + "/#/admin/live")
    page.wait_for_selector(".user-row:has-text('Box TV')")
    page.screenshot(path=f"{out}/07-admin-tv.png", full_page=True)
    page.goto(base + "/#/live")
    page.wait_for_selector(".ch-card")
    check("TV en direct" in page.locator(".nav-link").all_inner_texts(), "onglet TV en direct")
    check(page.locator(".ch-card").count() == 8, "8 chaînes")
    page.locator(".ch-card:has-text('Deux') .fav").click()
    page.wait_for_selector(".ch-card:has-text('Deux') .fav.on")
    page.screenshot(path=f"{out}/08-tv-chaines.png")
    page.goto(base + "/#/live?view=guide")
    page.wait_for_selector(".guide-prog.live")
    page.screenshot(path=f"{out}/09-tv-guide.png")
    page.locator(".guide-prog.live").first.click()
    page.wait_for_selector(".modal button:has-text('Regarder')")
    page.screenshot(path=f"{out}/10-tv-programme.png")
    page.click(".modal button:has-text('Regarder')")
    page.wait_for_selector(".live-player")
    page.wait_for_function("document.querySelector('video') && document.querySelector('video').currentTime > 1", timeout=60000)
    page.mouse.move(700, 420)
    page.wait_for_timeout(300)
    page.screenshot(path=f"{out}/11-tv-lecteur.png")
    page.keyboard.press("l")
    page.wait_for_selector(".live-side-item.on")
    page.wait_for_timeout(300)
    page.screenshot(path=f"{out}/12-tv-zapping.png")
    page.keyboard.press("Escape")
    page.keyboard.press("ArrowUp")
    page.wait_for_function("location.hash !== '' && document.querySelector('.player-title strong') && document.querySelector('.player-title strong').textContent.includes('2 · Deux')", timeout=30000)
    check(True, "chaîne suivante")
    page.goto(base + "/#/")

    # --- watch together: Alex creates a group, Léa joins it
    page.goto(base + f"/#/item/{voyage}")
    page.click(".detail-actions button[aria-label='Regarder ensemble']")
    page.wait_for_selector(".modal:has-text('Regarder ensemble')")
    page.fill(".modal input", "Soirée cinéma")
    page.screenshot(path=f"{out}/13-ensemble-creer.png")
    page.click(".modal button:has-text('Créer et lancer')")
    page.wait_for_function("location.hash.includes('group=')")
    page.wait_for_function("document.querySelector('video') && document.querySelector('video').currentTime > 1", timeout=60000)
    bctx2, page2 = browser_ctx(browser, lea)
    page2.goto(base + "/#/")
    page2.wait_for_selector(".group-card:has-text('Soirée cinéma')")
    check(page2.locator(".group-pill").count() == 1, "raccourci « Alex regarde » dans la barre")
    page2.screenshot(path=f"{out}/14-ensemble-accueil.png")
    page2.click(".group-card a:has-text('Rejoindre')")
    page2.wait_for_function("location.hash.includes('group=')")
    page2.wait_for_function("document.querySelector('video') && document.querySelector('video').currentTime > 1", timeout=60000)
    page2.wait_for_timeout(1500)
    t1, t2 = page.evaluate("document.querySelector('video').currentTime"), page2.evaluate("document.querySelector('video').currentTime")
    g = next(iter(ctx.together.groups.values()))
    check(abs(t1 - t2) < 2.5, f"positions synchronisées ({t1:.1f} / {t2:.1f}, serveur {g.position_now() / 1000:.1f}, "
          f"{'lecture' if g.playing else 'pause'}, attente {g.waiting})")
    # Alex pauses: Léa is paused too
    page.mouse.move(700, 420)
    page.keyboard.press(" ")
    page2.wait_for_function("document.querySelector('video').paused", timeout=10000)
    page2.wait_for_selector(".toast:has-text('Alex a mis en pause')")
    page2.mouse.move(700, 420)
    page2.screenshot(path=f"{out}/15-ensemble-pause.png")
    # Léa jumps further: Alex follows
    page2.keyboard.press(" ")
    page.wait_for_function("!document.querySelector('video').paused", timeout=10000)
    page2.keyboard.press("ArrowRight")
    page2.keyboard.press("ArrowRight")
    for _ in range(12):  # the group realigns within a few seconds at most
        page2.wait_for_timeout(500)
        t1, t2 = page.evaluate("document.querySelector('video').currentTime"), page2.evaluate("document.querySelector('video').currentTime")
        if abs(t1 - t2) < 1 and t2 > 18:
            break
    check(abs(t1 - t2) < 1 and t2 > 18, f"saut partagé ({t1:.1f} / {t2:.1f})")
    # realignment: once aligned, both players stay together, without jumps or oscillation
    gaps, jumps = [], 0
    for _ in range(10):
        page2.wait_for_timeout(500)
        gaps.append(abs(page2.evaluate("document.querySelector('video').currentTime")
                        - page.evaluate("document.querySelector('video').currentTime")))
        jumps += page2.evaluate("document.querySelector('video').seeking")
    probe = "(() => { const v = document.querySelector('video'); return [v.currentTime, v.paused, v.seeking, v.readyState, v.playbackRate]; })()"
    check(max(gaps) < 0.5 and jumps == 0, f"lecteurs stables après recalage (écarts {[round(g, 2) for g in gaps]}, sauts {jumps}, "
          f"Alex {page.evaluate(probe)}, Léa {page2.evaluate(probe)})")
    page.mouse.move(700, 420)
    page.click("button[aria-label='Regarder ensemble']")
    page.wait_for_selector(".group-member:has-text('Léa')")
    page.screenshot(path=f"{out}/16-ensemble-membres.png")
    page.keyboard.press("Escape")
    bctx2.close()

    # --- group created in advance from the top bar: room, live list, start for everyone
    page.goto(base + "/#/")
    page.click("button.group-new")
    page.wait_for_selector(".modal:has-text('Créer un groupe')")
    page.fill(".modal input", "Vendredi soir")
    page.click(".modal button:has-text('Créer le groupe')")
    page.wait_for_selector(".lobby-title:has-text('Vendredi soir')")
    bctx4, page4 = browser_ctx(browser, lea)
    page4.goto(base + "/#/together")
    page4.wait_for_selector(".group-card:has-text('Vendredi soir')")
    page4.click(".group-card:has-text('Vendredi soir') a:has-text('Rejoindre le salon')")
    page4.wait_for_selector(".lobby-title:has-text('Vendredi soir')")
    page.wait_for_selector(".lobby-member:has-text('Léa')", timeout=10000)  # arrival visible on Alex's side without reloading
    check(page.locator(".topbar .group-pill.mine").count() == 1, "raccourci « ton groupe » dans la barre du haut")
    page.screenshot(path=f"{out}/16b-ensemble-salon.png")
    page.goto(base + f"/#/item/{voyage}")
    page.click(".detail-actions button[aria-label='Regarder ensemble']")
    page.click(".modal button:has-text('Lancer dans « Vendredi soir »')")
    page.wait_for_function("location.hash.includes('group=')")
    page4.wait_for_function("location.hash.includes('group=')", timeout=10000)  # Léa leaves the room on her own
    page4.wait_for_function("document.querySelector('video') && document.querySelector('video').currentTime > 1", timeout=60000)
    check(True, "lecture lancée pour le salon")
    page.goto(base + "/#/")
    bctx4.close()

    # --- remote / keyboard / gamepad: arrows, OK, back; in the player, down = controls, B = back
    bctx6, page6 = browser_ctx(browser, admin)
    page6.goto(base + "/#/library/" + str(ctx.db.scalar("SELECT id FROM libraries WHERE name='Films'")))
    page6.wait_for_selector(".card")
    for _ in range(5):
        page6.keyboard.press("ArrowDown"); page6.wait_for_timeout(120)
        if page6.evaluate("document.activeElement.classList.contains('card')"):
            break
    for _ in range(4):
        page6.keyboard.press("ArrowLeft"); page6.wait_for_timeout(80)
    c1 = page6.evaluate("document.activeElement.getAttribute('href')")
    page6.keyboard.press("ArrowRight"); page6.wait_for_timeout(150)
    c2 = page6.evaluate("document.activeElement.getAttribute('href')")
    check(bool(c1 and c2 and c1 != c2), f"flèches : d'une carte à l'autre ({c1} -> {c2})")
    page6.keyboard.press("Enter"); page6.wait_for_selector(".detail-actions")
    page6.keyboard.press("Backspace"); page6.wait_for_timeout(400)
    check("#/library/" in page6.evaluate("location.hash"), "OK ouvre, Retour revient")
    page6.evaluate("""(() => { const pad = { index: 0, axes: [0, 0], buttons: Array.from({ length: 17 }, () => ({ pressed: false })) };
      window.__pad = pad; navigator.getGamepads = () => [pad]; window.dispatchEvent(new Event('gamepadconnected')); })()""")

    def tap(btn):
        page6.evaluate(f"window.__pad.buttons[{btn}].pressed = true"); page6.wait_for_timeout(120)
        page6.evaluate(f"window.__pad.buttons[{btn}].pressed = false"); page6.wait_for_timeout(150)
    page6.goto(base + f"/#/play/{voyage}")
    page6.wait_for_function("document.querySelector('video') && document.querySelector('video').currentTime > 1", timeout=60000)
    tap(13)
    check(page6.evaluate("document.activeElement.getAttribute('aria-label')") == "Lecture/Pause", "manette : bas montre les commandes")
    tap(1); tap(1)
    page6.wait_for_timeout(500)
    check("/play/" not in page6.evaluate("location.hash"), "manette : B cache les commandes puis quitte le lecteur")
    bctx6.close()

    # --- download to watch offline: title page -> downloads -> network cut -> playback -> position sent back
    polar = ctx.db.one("SELECT id FROM items WHERE type='movie' AND title='Nuit polaire'")["id"]
    bctx5, page5 = browser_ctx(browser, admin)
    page5.goto(base + f"/#/item/{polar}")
    page5.click(".detail-actions button[aria-label='Télécharger pour regarder hors ligne']")
    page5.click(".modal button:has-text('Télécharger')")
    page5.goto(base + "/#/downloads")
    page5.wait_for_selector(".dl-row a:has-text('Lire')", timeout=120000)
    check(not ctx.downloads.jobs, "copie du serveur effacée une fois récupérée")
    bctx5.set_offline(True)
    page5.goto(base + "/")
    page5.wait_for_selector(".offline-banner", timeout=15000)
    page5.screenshot(path=f"{out}/16c-hors-ligne.png")
    try:
        page5.click(".dl-row a.dl-thumb")
        page5.wait_for_function("document.querySelector('video') && document.querySelector('video').currentTime > 2", timeout=30000)
        page5.evaluate("(() => { const v = document.querySelector('video'); v.currentTime = 40; })()")
        page5.wait_for_timeout(1200)
        page5.evaluate("document.querySelector('video').pause()")
        page5.wait_for_timeout(600)
        bctx5.set_offline(False)
        page5.evaluate("window.dispatchEvent(new Event('online'))")
        page5.goto(base + "/#/")
        for _ in range(30):
            row = ctx.db.one("SELECT position_ms FROM progress WHERE user_id=1 AND rating_key=?", (str(polar),))
            if row and row["position_ms"] > 39000:
                break
            time.sleep(0.5)
        check(row and row["position_ms"] > 39000, f"lecture hors ligne puis position renvoyée au serveur ({row and row['position_ms']})")
    except Exception as e:  # e.g. a Chromium build without H.264: the downloaded file is H.264
        check(False, f"lecture hors ligne : {str(e).splitlines()[0]}")
    bctx5.close()

    # --- personalisation: subtitles, anti-spoiler, pins, opinions, avatars, start page, device,
    #     interface enfant, notifications, bilan
    pctx, pp = browser_ctx(browser, lea)
    kaze_show = ctx.db.one("SELECT show_id FROM items WHERE id=?", (kaze,))["show_id"]
    lea.call("POST", f"/api/items/{kaze}/watched", {"watched": True})  # followed show, next episodes "new"
    pp.goto(base + "/#/settings/playback")
    pp.wait_for_selector(".sub-preview .sub-line")
    pp.select_option(".panel:has(h2:text-is('Apparence des sous-titres')) select >> nth=0", "serif")
    pp.wait_for_function("getComputedStyle(document.querySelector('.sub-preview .sub-line')).fontFamily.includes('Georgia')")
    pp.click(".panel:has(h2:text-is('Apparence des sous-titres')) .swatch >> nth=2")
    pp.wait_for_timeout(300)
    check(lea.call("GET", "/api/me")[1]["prefs"]["sub_font"] == "serif", "police des sous-titres enregistrée")
    pp.click("label:has-text('Anti-spoiler')")
    pp.wait_for_function("document.documentElement.classList.contains('no-spoilers')")
    pp.screenshot(path=f"{out}/50-sous-titres-style.png", full_page=True)
    pp.goto(base + f"/#/item/{kaze_show}")
    pp.wait_for_selector(".episode")
    blurred = pp.evaluate("[...document.querySelectorAll('.episode:not(.watched) .episode-summary')].every((e) => getComputedStyle(e).filter.includes('blur'))")
    check(blurred, "résumés des épisodes non vus masqués")
    pp.wait_for_timeout(500)
    pp.screenshot(path=f"{out}/51-anti-spoiler.png")
    # avis
    pp.click(".detail-actions button[aria-label='J’aime']")
    pp.wait_for_selector(".detail-actions button[aria-label='J’aime'].on")
    check(lea.call("GET", f"/api/items/{kaze_show}")[1]["opinion"] == 1, "j'aime enregistré")
    # pin a genre on the home page
    films = next(l for l in lea.call("GET", "/api/me")[1]["libraries"] if l["title"] == "Films")
    genre = lea.call("GET", f"/api/libraries/{films['id']}/genres")[1][0]["title"]
    import urllib.parse as _up
    pp.goto(base + f"/#/library/{films['id']}?genre={_up.quote(genre)}")
    pp.click(".pin-btn")
    pp.wait_for_selector(".pin-btn:has-text('Retirer de l’accueil')")
    pp.goto(base + "/#/")
    pp.wait_for_selector(f".row-title:has-text('{genre} · Films')")
    check(True, "rangée épinglée sur l'accueil")
    # notifications: the followed show has new episodes
    pp.wait_for_selector(".notif-badge:not([hidden])")
    pp.click(".notif-btn")
    pp.wait_for_selector(".notif-item")
    pp.wait_for_timeout(300)
    pp.screenshot(path=f"{out}/52-notifications.png")
    pp.wait_for_selector(".notif-badge[hidden]", state="attached")
    pp.keyboard.press("Escape")
    pp.mouse.click(5, 300)
    # bilan
    pp.goto(base + "/#/history")
    pp.wait_for_selector(".recap .stat")
    pp.wait_for_timeout(400)
    pp.screenshot(path=f"{out}/53-bilan.png", full_page=True)
    # predefined avatars
    pp.goto(base + "/#/settings/profile")
    pp.click("button:has-text('Avatars')")
    pp.wait_for_selector(".preset-grid .preset")
    pp.click(".avatar-tabs .tab:has-text('Personnages')")
    pp.click(".preset-grid .preset >> nth=2")
    pp.click(".avatar-side .swatch >> nth=4")
    pp.wait_for_timeout(300)
    pp.screenshot(path=f"{out}/54-avatars.png")
    pp.click(".modal button:has-text('Utiliser cet avatar')")
    pp.wait_for_selector(".user-btn .avatar img")
    check(pp.locator(".modal-overlay").count() == 0, "fenêtre des avatars fermée")
    # start page and device
    pp.goto(base + "/#/settings/layout")
    pp.select_option(".panel:has(h2:text-is('Page d’ouverture')) select", "watchlist")
    pp.wait_for_timeout(300)
    pp.goto(base + "/#/settings/device")
    pp.select_option(".panel:has(h2:text-is('Lecture sur cet appareil')) select >> nth=0", "480p")
    pp.select_option(".panel:has(h2:text-is('Affichage et navigation')) select >> nth=0", "reduced")
    check(pp.evaluate("document.documentElement.classList.contains('reduce-motion')"), "animations réduites sur cet appareil")
    pp.screenshot(path=f"{out}/55-appareil.png")
    pp.goto(base + "/")
    pp.reload()
    pp.wait_for_function("location.hash === '#/watchlist'")
    check(True, "page d'ouverture appliquée")
    pctx.close()
    lea.call("PUT", "/api/me/prefs", {"start_page": "home", "home_pins": [], "home_order": [], "hide_spoilers": False,
                                      "sub_font": "sans", "sub_color": "#ffffff"})
    # interface enfant
    st, kid = admin.call("POST", "/api/admin/users", {"username": "mini", "display_name": "Mini", "password": "motdepasse5",
                                                      "kids": True, "max_age": 7})
    kc = Client(base)
    kc.call("POST", "/api/login", {"username": "mini", "password": "motdepasse5"})
    kctx, kp = browser_ctx(browser, kc)
    kp.goto(base + "/#/")
    kp.wait_for_selector("header .nav")
    links = kp.eval_on_selector_all("header .nav .nav-link", "els => els.map((e) => e.textContent)")
    check(kp.evaluate("document.documentElement.classList.contains('kids')") and "Découvrir" not in links
          and "TV en direct" not in links and kp.locator(".group-new").is_hidden(), f"interface enfant : {links}")
    kp.wait_for_timeout(500)
    kp.screenshot(path=f"{out}/56-interface-enfant.png")
    kctx.close()

    # --- two-factor authentication: guided activation, two-step sign-in, reset by the admin
    from noxa import twofa
    admin.call("POST", "/api/admin/users", {"username": "deux", "password": "motdepasse7", "display_name": "Deux"})
    dc = Client(base)
    dc.call("POST", "/api/login", {"username": "deux", "password": "motdepasse7"})
    tctx, tp = browser_ctx(browser, dc)
    tp.goto(base + "/#/settings/profile")
    tp.click(".panel:has(h2:text-is('Double authentification')) button:has-text('Activer')")
    tp.fill(".modal input[type=password]", "motdepasse7")
    tp.click(".modal button:has-text('Continuer')")
    tp.wait_for_selector(".modal svg.qr")
    tp.wait_for_timeout(300)
    tp.screenshot(path=f"{out}/57-2fa-qr.png")
    pending = ctx.db.one("SELECT totp_pending FROM users WHERE username='deux'")["totp_pending"]
    tp.fill(".modal input[autocomplete=one-time-code]", twofa.code_at(pending, int(time.time() // 30)))
    tp.click(".modal button:has-text('Activer')")
    tp.wait_for_selector(".modal .recovery-codes li")
    codes = tp.eval_on_selector_all(".recovery-codes code", "els => els.map((e) => e.textContent)")
    check(len(codes) == 10, f"10 codes de secours affichés ({len(codes)})")
    tp.screenshot(path=f"{out}/58-2fa-codes.png")
    tp.click(".modal button:has-text('J’ai enregistré mes codes')")
    tp.wait_for_selector(".status-box.ok:has-text('Activée')")
    tctx.close()
    # sign-in: password, then recovery code
    lctx2 = browser.new_context(viewport={"width": 1440, "height": 900}, bypass_csp=True)
    lp2 = lctx2.new_page()
    lp2.goto(base + "/#/login")
    lp2.fill("input[name=username]", "deux")
    lp2.fill("input[name=password]", "motdepasse7")
    lp2.click("button[type=submit]")
    lp2.wait_for_selector("input[name=code]")
    lp2.screenshot(path=f"{out}/59-2fa-connexion.png")
    lp2.fill("input[name=code]", "0000-0000")
    lp2.click("button[type=submit]")
    # "Code incorrect" (or "Incorrect code" in an English browser)
    lp2.wait_for_function("[...document.querySelectorAll('.form-error')].some((e) => /Code incorrect|Incorrect code/.test(e.textContent))")
    lp2.fill("input[name=code]", codes[0])
    lp2.click("button[type=submit]")
    lp2.wait_for_selector(".profile-tile, .topbar")  # "Who's watching?" then the home page
    check(True, "connexion avec un code de secours")
    lctx2.close()
    # reset by the administrator
    actx, ap = browser_ctx(browser, admin)
    ap.goto(base + "/#/admin/users")
    ap.click(".user-row:has-text('Deux') button:has-text('Modifier')")
    ap.click(".modal .twofa-admin button:has-text('Réinitialiser')")
    ap.click(".modal-overlay:last-child button:has-text('Réinitialiser')")
    ap.wait_for_selector(".twofa-admin:has-text('désactivée')")
    check(not ctx.db.one("SELECT totp_enabled FROM users WHERE username='deux'")["totp_enabled"], "double authentification réinitialisée par l'admin")
    actx.close()

    # --- update: indicator for administrators, progress, waiting for the restart, reload
    import json as _json
    from noxa import __version__ as cur_version
    ctx.note_latest({"latest": "999.0"})
    bctx6 = browser.new_context(viewport={"width": 1440, "height": 900}, bypass_csp=True)
    bctx6.add_cookies(cookies(admin))
    page6 = bctx6.new_page()
    page6.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))
    page6.goto(base + "/#/")
    page6.wait_for_selector(".update-btn")
    check("999.0" in (page6.get_attribute(".update-btn", "title") or ""), "indicateur de mise à jour dans la barre du haut")
    bctx_lea, page_lea = browser_ctx(browser, lea)
    page_lea.goto(base + "/#/")
    page_lea.wait_for_selector(".topbar")
    check(page_lea.locator(".update-btn").count() == 0, "pas d'indicateur pour un simple utilisateur")
    page_lea.goto(base + "/#/admin/update")
    page_lea.wait_for_selector(".hero-title, .row-title, .empty")
    check("#/admin" not in page_lea.url, "un simple utilisateur est renvoyé hors de l'administration")
    bctx_lea.close()
    plan = {"n": 0, "started": False}
    steps = [dict(running=True, done=False, percent=25, step="Téléchargement de la nouvelle version"),
             dict(running=True, done=False, percent=80, step="Redémarrage de Noxa"), "down", "down"]

    def fake_update(route):
        if route.request.method == "POST":
            plan["started"] = True
            return route.fulfill(status=200, content_type="application/json", body='{"started": true}')
        st = steps[min(max(plan["n"] - 1, 0), len(steps) - 1)] if plan["started"] else dict(running=False, done=True, ok=True)
        body = dict(current=cur_version, latest="999.0", available=True, source="xenix13/Noxa (main)", changes=[],
                    can_update=True, log=["==> Paquets système"], **(st if isinstance(st, dict) else {}))
        route.fulfill(status=200, content_type="application/json", body=_json.dumps(body))

    def fake_status(route):
        if not plan["started"]:
            return route.continue_()
        plan["n"] += 1
        st = steps[plan["n"] - 1] if plan["n"] <= len(steps) else "new"
        if st == "down":
            return route.fulfill(status=502, content_type="text/html", body="<h1>502 Bad Gateway</h1>")
        version = "999.0" if st == "new" else cur_version
        route.fulfill(status=200, content_type="application/json",
                      body=_json.dumps({"setup": False, "libraries": 3, "ffmpeg": True, "version": version}))
    page6.route("**/api/admin/update*", fake_update)
    page6.route("**/api/status", fake_status)
    page6.click(".update-btn")
    page6.wait_for_selector("#update button.btn.primary")
    page6.click("#update button:has-text('Rechercher une mise à jour')")
    page6.wait_for_selector(".toast:has-text('Noxa 999.0 est disponible')")
    page6.click("#update button.btn.primary")
    page6.click(".modal button.btn.primary")
    page6.wait_for_selector(".update-overlay")
    page6.wait_for_function("document.querySelector('.update-pct').textContent === '25 %'", timeout=10000)
    page6.screenshot(path=f"{out}/30-mise-a-jour.png")
    page6.wait_for_function("document.querySelector('.update-step').textContent.includes('Redémarrage')", timeout=10000)
    with page6.expect_navigation(timeout=20000):
        pass  # Noxa "999.0" answers: the page reloads by itself
    page6.wait_for_selector(".topbar")
    check(page6.locator(".update-overlay").count() == 0, "rechargement automatique après la mise à jour")
    ctx.note_latest({})
    # page reloaded while the proxy answers 502: waiting screen that reconnects by itself
    page6.unroute("**/api/admin/update*")
    page6.unroute("**/api/status")
    down = {"n": 2}

    def flaky(route):
        if down["n"] > 0:
            down["n"] -= 1
            return route.fulfill(status=502, body="Bad Gateway")
        route.continue_()
    page6.route("**/api/status", flaky)
    page6.reload()
    page6.wait_for_selector(".restart-box")
    page6.wait_for_selector(".topbar", timeout=15000)
    check(down["n"] == 0, "écran « Noxa redémarre » puis reconnexion automatique")
    bctx6.close()

    # --- mobile
    bctx3, page3 = browser_ctx(browser, admin, mobile=True)
    page3.goto(base + "/#/admin")
    page3.wait_for_selector(".settings-link")
    check(page3.locator(".settings-content").is_hidden(), "téléphone : d'abord le menu des paramètres")
    page3.screenshot(path=f"{out}/44-mobile-parametres-menu.png", full_page=True)
    page3.click(".settings-link:has-text('Conversion et son')")
    page3.wait_for_selector("text=Carte graphique")
    check(page3.locator(".settings-nav").is_hidden() and page3.locator(".settings-back").is_visible(),
          "téléphone : la page choisie, avec un retour vers le menu")
    page3.wait_for_timeout(400)
    page3.screenshot(path=f"{out}/45-mobile-parametres-page.png", full_page=True)
    sw = page3.evaluate("document.documentElement.scrollWidth")
    check(sw <= 390, f"paramètres sans défilement horizontal sur téléphone ({sw})")
    page3.click(".settings-back")
    page3.wait_for_selector(".settings-nav:visible")
    bctx3.close()
    bctx3, page3 = browser_ctx(browser, lea, mobile=True)
    page3.goto(base + "/#/live")
    page3.wait_for_selector(".ch-card")
    page3.screenshot(path=f"{out}/17-mobile-tv.png")
    page3.goto(base + f"/#/item/{kaze}")
    page3.wait_for_selector(".block .chapter-card")
    page3.locator(".block:has-text('Chapitres')").scroll_into_view_if_needed()
    page3.wait_for_timeout(500)
    page3.screenshot(path=f"{out}/18-mobile-chapitres.png")
    bctx3.close()
    browser.close()

ctx.tasks.stop()
ctx.live.stop_all()
print("Erreurs console :", errors or "aucune")
print("Échecs :", failures or "aucun")
server.shutdown()
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if failures or errors else 0)
