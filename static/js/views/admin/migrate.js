// Admin page: coming from Jellyfin or Plex (each person's history brought over once).
import { get, post } from '../../api.js';
import { tr } from '../../i18n.js';
import { clear, field, h, select, spinner, toast } from '../../ui.js';

export async function migratePage(body) {
  const kind = select([['jellyfin', 'Jellyfin'], ['plex', 'Plex']], 'jellyfin');
  const url = h('input', { placeholder: 'http://192.168.1.20:8096', autocomplete: 'off' });
  const token = h('input', { type: 'password', autocomplete: 'off' });
  const tokenHint = h('span');
  const hints = {
    jellyfin: tr('Clé d’API Jellyfin : Tableau de bord → Clés API → +. Elle donne l’historique de tous les utilisateurs.'),
    plex: tr('Jeton Plex d’un compte (support.plex.tv : « Finding an authentication token »). Il donne l’historique de ce compte seulement : recommencez avec le jeton de chaque personne.'),
  };
  const paintHint = () => {
    tokenHint.textContent = hints[kind.value];
    url.placeholder = kind.value === 'plex' ? 'http://192.168.1.20:32400' : 'http://192.168.1.20:8096';
  };
  kind.addEventListener('change', paintHint);
  paintHint();
  const people = h('div');
  const status = h('div');
  const err = h('p.form-error');
  const creds = () => ({ kind: kind.value, url: url.value.trim(), token: token.value.trim() });

  const showResult = (s) => {
    if (s.running) {
      clear(status, h('div.status-box', spinner(), ' ', tr('Import en cours… {done}/{total}', { done: s.done, total: s.total }),
        s.message ? ` · ${s.message}` : ''));
      setTimeout(async () => { if (body.isConnected) showResult(await get('/api/admin/migrate')); }, 1500);
      return;
    }
    if (!s.results) { clear(status); return; }
    clear(status, s.error ? h('p.form-error', s.error) : null, h('div.status-box.ok',
      h('strong', tr('Import terminé')),
      h('ul.small', s.results.map((r) => h('li', r.error
        ? tr('{from} → {to} : {error}', r)
        : tr('{from} → {to} : {watched} vu(s), {resumed} reprise(s), {liked} favori(s), {rated} note(s) ; {unmatched} titre(s) absent(s) de ce serveur', r))))));
  };

  const connect = async () => {
    err.textContent = '';
    clear(people, spinner());
    try {
      const d = await post('/api/admin/migrate/connect', creds());
      const options = [['', tr('Ne pas importer')], ...d.accounts.map((a) => [String(a.id), `${a.name} (${a.username})`])];
      const rows = d.users.map((u) => ({ u, pick: select(options, u.suggested ? String(u.suggested) : '', { 'aria-label': u.name }) }));
      clear(people, h('section.panel', h('h2', tr('Personnes de « {server} »', { server: d.server })),
        h('p.muted.small', tr('Choisissez le compte Noxa qui reçoit l’historique de chacune. Les comptes du même nom sont proposés d’office.')),
        h('div.peer-libs', rows.map((r) => h('div.peer-lib', h('div.grow', h('strong', r.u.name)), r.pick))),
        h('div.actions-row', h('button.btn.primary', { onclick: async (e) => {
          const mapping = rows.filter((r) => r.pick.value).map((r) => ({ from: r.u.id, name: r.u.name, account: Number(r.pick.value) }));
          if (!mapping.length) { toast(tr('Choisissez au moins un compte Noxa'), 'bad'); return; }
          const btn = e.currentTarget;
          btn.disabled = true;
          try { showResult(await post('/api/admin/migrate/run', { ...creds(), mapping })); } catch (ex) { toast(ex.message, 'bad'); }
          btn.disabled = false;
        } }, tr('Importer l’historique')))));
    } catch (e) { clear(people); err.textContent = e.message; }
  };

  clear(body,
    h('section.panel', h('h2', tr('Venir de Jellyfin ou Plex')),
      h('p.muted.small', tr('Noxa reprend l’historique de chacun sur votre ancien serveur : films et épisodes vus (avec leur date), reprises en cours, favoris Jellyfin (« J’aime » ici) et notes Plex. Les titres sont reconnus par leurs identifiants TMDB et IMDb. Rien n’est modifié sur l’ancien serveur, rien de ce qui existe déjà sur Noxa n’est écrasé, et la clé n’est pas enregistrée.')),
      h('div.form',
        h('div.grid2', field(tr('Serveur'), kind), field(tr('Adresse'), url)),
        field(tr('Clé'), token, tokenHint),
        err,
        h('div.actions-row', h('button.btn', { onclick: connect }, tr('Se connecter'))))),
    people, status);
  showResult(await get('/api/admin/migrate'));
}
