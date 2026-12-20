// Guided tour, shown once per account at the first visit (and again from Settings → My settings).
// Each step points at a real element of the page; a step whose element is missing is shown in the middle.
import { put } from './api.js';
import { tr } from './i18n.js';
import { h } from './ui.js';

let running = false;

function steps(me) {
  const admin = me.user.is_admin;
  const discover = document.querySelector('.nav a[href="#/discover"]');
  return [
    { title: tr('Bienvenue sur Noxa, {name}', { name: me.user.display_name }),
      text: tr('Une petite visite en quelques étapes pour trouver vos repères. Vous pouvez la passer à tout moment.') },
    { el: '.nav', title: tr('Le menu'),
      text: tr('L’accueil, votre liste « À regarder » et vos bibliothèques. L’ordre des liens se change dans Paramètres → Accueil et menu.') },
    { el: 'label.search', title: tr('Rechercher'),
      text: tr('Un film, une série, un acteur : les résultats arrivent pendant que vous tapez.') },
    discover ? { el: discover, title: tr('Découvrir'),
      text: tr('Les sorties à venir, les tendances et les nouvelles saisons. Ce qui n’est pas encore sur le serveur peut y être demandé.') } : null,
    { el: '.user-btn', title: tr('Votre menu'),
      text: tr('Vos réglages (apparence, langues des sous-titres, import Trakt, Letterboxd et IMDb), l’historique et « Regarder ensemble ».') },
    { el: '.user-btn', title: tr('Votre TV et vos autres appareils'),
      text: tr('Dans ce menu, « Connecter un appareil » relie une TV ou une appli avec un simple code, sans taper de mot de passe à la télécommande.') },
    admin ? { title: tr('Votre serveur'),
      text: tr('En tant qu’administrateur, tout se règle dans Paramètres : les bibliothèques, les utilisateurs et les familles, la reprise de l’historique depuis Jellyfin ou Plex, les serveurs liés et le canal de mise à jour.'),
      link: ['#/admin/libraries', tr('Ouvrir les bibliothèques')] } : null,
    { title: tr('C’est parti !'), text: tr('Bon visionnage. La visite peut être revue dans Paramètres → Profil et sécurité.') },
  ].filter(Boolean);
}

function visible(el) {
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight ? r : null;
}

export function startTour(me, { save = true } = {}) {
  if (running || !me) return;
  running = true;
  const list = steps(me);
  let i = 0;
  const spot = h('div.tour-spot', { 'aria-hidden': 'true' });
  const title = h('h2.tour-title', { id: 'tour-title' });
  const text = h('p.tour-text');
  const count = h('span.tour-count.muted.small');
  const extra = h('div.tour-extra');
  const back = h('button.btn.small', { type: 'button', onclick: () => show(i - 1) }, tr('Précédent'));
  const next = h('button.btn.small.primary', { type: 'button', onclick: () => (i + 1 < list.length ? show(i + 1) : end()) });
  const skip = h('button.btn.small.tour-skip', { type: 'button', onclick: () => end() }, tr('Passer'));
  const bubble = h('div.tour-bubble', { role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'tour-title' },
    title, text, extra, h('div.tour-actions', count, h('span.grow'), skip, back, next));
  const layer = h('div.tour', spot, bubble);
  document.body.append(layer);

  const place = () => {
    const step = list[i];
    const el = typeof step.el === 'string' ? document.querySelector(step.el) : step.el;
    const r = visible(el);
    layer.classList.toggle('centered', !r);
    if (!r) { spot.removeAttribute('style'); bubble.removeAttribute('style'); return; }
    const pad = 6;
    Object.assign(spot.style, { left: `${r.left - pad}px`, top: `${r.top - pad}px`, width: `${r.width + pad * 2}px`, height: `${r.height + pad * 2}px` });
    const bw = Math.min(360, innerWidth - 24);
    const left = Math.max(12, Math.min(r.left + r.width / 2 - bw / 2, innerWidth - bw - 12));
    const below = r.bottom + pad + 12;
    const bh = bubble.offsetHeight || 180;
    const top = below + bh < innerHeight - 12 ? below : Math.max(12, r.top - pad - 12 - bh);
    Object.assign(bubble.style, { left: `${left}px`, top: `${top}px`, width: `${bw}px` });
  };
  function show(n) {
    i = Math.max(0, Math.min(n, list.length - 1));
    const step = list[i];
    title.textContent = step.title;
    text.textContent = step.text;
    extra.replaceChildren(step.link ? h('a.btn.small', { href: step.link[0], onclick: () => end() }, step.link[1]) : '');
    count.textContent = `${i + 1} / ${list.length}`;
    back.hidden = i === 0;
    skip.hidden = i === list.length - 1;
    next.textContent = i === 0 ? tr('Commencer') : i + 1 < list.length ? tr('Suivant') : tr('Terminer');
    place();
    requestAnimationFrame(place); // once the text is in: the bubble's real height
    next.focus({ preventScroll: true });
  }
  const onKey = (e) => {
    if (e.key === 'Escape') end();
    else if (e.key === 'ArrowRight') next.click();
    else if (e.key === 'ArrowLeft' && i > 0) show(i - 1);
  };
  function end() {
    if (!running) return;
    running = false;
    layer.remove();
    removeEventListener('resize', place);
    removeEventListener('scroll', place, true);
    removeEventListener('keydown', onKey);
    if (save && !me.prefs.tour_seen) {
      me.prefs.tour_seen = true;
      put('/api/me/prefs', { tour_seen: true }).catch(() => { me.prefs.tour_seen = false; });
    }
  }
  addEventListener('resize', place);
  addEventListener('scroll', place, true);
  addEventListener('keydown', onKey);
  show(0);
}

// first visit of an account: not for children's profiles, not while a video plays
export function maybeStartTour(me, page) {
  if (!me || me.prefs.tour_seen || (me.user && me.user.kids) || ['play', 'tv', 'offline', 'link'].includes(page)) return;
  setTimeout(() => { if (!document.body.classList.contains('playing')) startTour(me); }, 600);
}
