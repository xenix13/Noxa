import { del, get, post } from '../api.js';
import { clear, confirmDialog, field, h, icon, modal, spinner, toast } from '../ui.js';
import { locale, tr } from '../i18n.js';
import { state } from '../app.js';

// Connecting a device with a code: the TV (or an app, Home Assistant…) shows a code and a QR code that leads here.
// The person signed in checks which device asks and accepts it; the device is then connected to this account.

const clean = (code) => String(code || '').replace(/[\s-]/g, '').toUpperCase();
const pretty = (code) => (code.length > 4 ? `${code.slice(0, 4)}-${code.slice(4)}` : code);

export async function renderLink(main, code, ctx) {
  document.title = `${tr('Connecter un appareil')} · Noxa`;
  const box = h('section.panel.link-panel');
  clear(main, h('div.page-head', h('h1', tr('Connecter un appareil'))), box);
  if (clean(code)) await check(box, clean(code), ctx);
  else ask(box, ctx);
}

function ask(box, ctx, error = '') {
  const input = h('input.link-code', { maxlength: 9, autocomplete: 'off', autocapitalize: 'characters', spellcheck: false,
    placeholder: 'ABCD-EFGH', 'aria-label': tr('Code affiché sur l’appareil') });
  input.addEventListener('input', () => {
    const c = clean(input.value).slice(0, 8);
    input.value = pretty(c);
  });
  const err = h('p.form-error', error);
  const go = h('button.btn.primary', { type: 'submit' }, tr('Continuer'));
  clear(box,
    h('p', tr('Sur la TV ou dans l’application, choisissez « Se connecter avec un code » : un code s’affiche. Saisissez-le ici, ou scannez le QR code affiché avec votre téléphone.')),
    h('form.link-form', { onsubmit: async (e) => {
      e.preventDefault();
      const c = clean(input.value);
      if (c.length < 8) { err.textContent = tr('Le code fait 8 caractères.'); return; }
      go.disabled = true;
      await check(box, c, ctx);
    } }, field(tr('Code affiché sur l’appareil'), input), err, h('div.actions-row', go)));
  input.focus();
}

async function check(box, code, ctx) {
  clear(box, spinner());
  let info;
  try { info = await get(`/api/link/${encodeURIComponent(code)}`); } catch (e) {
    if (ctx.isCurrent()) ask(box, ctx, e.message);
    return;
  }
  if (!ctx.isCurrent()) return;
  const me = state.me;
  const who = me.user.display_name || me.user.username;
  const decide = async (approve) => {
    box.querySelectorAll('button').forEach((b) => { b.disabled = true; });
    try {
      await post(`/api/link/${code}/${approve ? 'approve' : 'deny'}`);
    } catch (e) {
      toast(e.message, 'bad');
      ask(box, ctx, e.message);
      return;
    }
    clear(box, approve
      ? h('div.status-box.ok', h('p', tr('« {name} » est connecté à votre compte.', { name: info.name })),
        info.kind === 'device' ? h('p.small', tr('Le choix du profil se fait ensuite sur l’appareil.')) : null)
      : h('div.status-box', tr('Connexion refusée : l’appareil n’a pas accès à votre compte.')),
    h('div.actions-row', h('a.btn', { href: '#/settings/devices' }, tr('Voir mes appareils')), h('a.btn', { href: '#/' }, tr('Accueil'))));
  };
  clear(box,
    h('p', info.kind === 'api' ? tr('Un service demande une clé d’API pour accéder à votre compte :')
      : tr('Un appareil demande à se connecter à votre compte :')),
    h('dl.link-info',
      h('dt', tr('Nom')), h('dd', h('strong', info.name)),
      h('dt', tr('Code')), h('dd', h('code', info.display)),
      h('dt', tr('Adresse')), h('dd', info.ip),
      h('dt', tr('Compte')), h('dd', who)),
    h('p.muted.small', tr('N’acceptez que si cet appareil est devant vous : il pourra utiliser votre compte jusqu’à ce que vous le déconnectiez dans Paramètres → Appareils connectés.')),
    h('div.actions-row',
      h('button.btn.primary', { type: 'button', onclick: () => decide(true) }, tr('Accepter')),
      h('button.btn', { type: 'button', onclick: () => decide(false) }, tr('Refuser'))));
  box.querySelector('button').focus();
}

// ---------------------------------------------------------------- Settings → Devices

const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString(locale(), { dateStyle: 'medium', timeStyle: 'short' }) : '—');

/** Readable name of a session without its own name: browser and system from the User-Agent. */
export function describeAgent(ua) {
  ua = ua || '';
  if (/NoxaApp\/\S+ \(Android TV\)/.test(ua)) return tr('Appli TV');
  if (/NoxaApp\//.test(ua)) return tr('Appli Android');
  if (/Electron/.test(ua)) return tr('Appli de bureau');
  const os = /Windows/.test(ua) ? 'Windows' : /Android/.test(ua) ? 'Android' : /iPhone|iPad/.test(ua) ? 'iOS'
    : /Mac OS X/.test(ua) ? 'macOS' : /Linux/.test(ua) ? 'Linux' : '';
  const app = /Edg\//.test(ua) ? 'Edge' : /Firefox\//.test(ua) ? 'Firefox' : /OPR\//.test(ua) ? 'Opera'
    : /Chrome\//.test(ua) ? 'Chrome' : /Safari\//.test(ua) ? 'Safari' : '';
  return [app, os].filter(Boolean).join(' · ') || tr('Appareil inconnu');
}

export async function renderDevicesPage(body, onSelfSignOut) {
  clear(body, spinner());
  let d;
  try { d = await get('/api/me/devices'); } catch (e) { clear(body, h('p.form-error', e.message)); return; }
  const again = () => renderDevicesPage(body, onSelfSignOut);

  const sessions = h('div.device-list', d.sessions.map((s) => h('div.device-row',
    icon(s.via === 'code' || /\(Android TV\)/.test(s.user_agent || '') ? 'tv' : 'user'),
    h('div.device-text',
      h('strong', s.name || describeAgent(s.user_agent), s.current ? h('span.device-tag', tr('Cet appareil')) : null),
      h('span.muted.small', [s.name ? describeAgent(s.user_agent) : null, s.ip,
        tr('dernière activité : {date}', { date: when(s.last_seen) }), s.via === 'code' ? tr('connecté par code') : null]
        .filter(Boolean).join(' · '))),
    h('button.btn.small', { type: 'button', onclick: async () => {
      const ok = await confirmDialog(tr('Déconnecter cet appareil ?'), s.current
        ? tr('Vous serez déconnecté de Noxa sur cet appareil.')
        : tr('« {name} » devra se reconnecter pour accéder à votre compte.', { name: s.name || describeAgent(s.user_agent) }), tr('Déconnecter'));
      if (!ok) return;
      try { await del(`/api/me/sessions/${s.id}`); } catch (e) { toast(e.message, 'bad'); return; }
      if (s.current) { onSelfSignOut(); return; }
      toast(tr('Appareil déconnecté'), 'ok');
      again();
    } }, tr('Déconnecter')))));

  const keys = d.api_keys.length ? h('div.device-list', d.api_keys.map((k) => h('div.device-row', icon('link'),
    h('div.device-text', h('strong', k.name),
      h('span.muted.small', [`nxk_…${k.hint}`, tr('créée le {date}', { date: when(k.created_at) }),
        k.last_used ? tr('utilisée le {date}', { date: when(k.last_used) }) : tr('jamais utilisée')].join(' · '))),
    h('button.btn.small', { type: 'button', onclick: async () => {
      if (!await confirmDialog(tr('Supprimer la clé « {name} » ?', { name: k.name }), tr('Ce qui l’utilise n’aura plus accès à votre compte.'), tr('Supprimer'))) return;
      try { await del(`/api/me/apikeys/${k.id}`); } catch (e) { toast(e.message, 'bad'); return; }
      toast(tr('Clé supprimée'), 'ok');
      again();
    } }, tr('Supprimer'))))) : h('p.muted.small', tr('Aucune clé pour l’instant.'));

  const newKey = async () => {
    const name = h('input', { maxlength: 60, placeholder: tr('Ex. Home Assistant') });
    const err = h('p.form-error');
    let created = null;
    const ok = await modal(tr('Nouvelle clé d’API'), h('div.form', field(tr('Nom'), name, tr('Pour reconnaître ce qui utilise la clé.')), err),
      [{ label: tr('Annuler'), value: false }, { label: tr('Créer'), primary: true, handler: async () => {
        try { created = await post('/api/me/apikeys', { name: name.value }); return true; } catch (e) { err.textContent = e.message; return false; }
      } }]);
    if (!ok || !created) return;
    const out = h('input.mono', { value: created.key, readonly: true, onfocus: (e) => e.target.select() });
    await modal(tr('Clé « {name} » créée', { name: created.name }), h('div.form',
      h('p', tr('Copiez-la maintenant : elle ne sera plus affichée.')), out,
      h('p.muted.small', tr('À envoyer dans l’en-tête « Authorization: Bearer <clé> » (ou « X-Api-Key »). Elle agit avec les droits de votre profil.'))),
    [{ label: tr('Copier'), handler: async () => { try { await navigator.clipboard.writeText(created.key); toast(tr('Clé copiée'), 'ok'); } catch { out.select(); } return false; } },
      { label: tr('Terminé'), primary: true, value: true }]);
    again();
  };

  clear(body,
    h('section.panel', h('h2', tr('Connecter un appareil')),
      h('p.muted.small', tr('Pour une TV ou une application : choisissez « Se connecter avec un code » sur l’appareil, puis saisissez le code ici. Plus besoin de taper le mot de passe à la télécommande.')),
      h('div.actions-row', h('a.btn.primary', { href: '#/link' }, icon('tv'), tr('Saisir un code')))),
    h('section.panel', h('h2', tr('Appareils connectés')),
      h('p.muted.small', tr('Navigateurs, TV et applications connectés à ce profil. Déconnectez ceux que vous ne reconnaissez pas.')),
      sessions),
    h('section.panel', h('h2', tr('Clés d’API')),
      h('p.muted.small', tr('Pour un script, un tableau de bord ou une domotique : une clé donne accès à votre profil sans mot de passe. Elle ne permet pas de changer le mot de passe, la double authentification ni les clés.')),
      keys, h('div.actions-row', h('button.btn', { type: 'button', onclick: newKey }, tr('Nouvelle clé')))));
}
