// "My family": an account outside the household creates profiles of its own (children). Only this account and
// its profiles see them in "Who's watching?"; they see at most the libraries of the account.
import { del, get, post, put } from '../api.js';
import { avatar, confirmDialog, field, h, modal, select, toast, toggle } from '../ui.js';
import { tr } from '../i18n.js';
import { AGE_LIMITS } from './admin/users.js';

async function memberForm(member) {
  const name = h('input', { value: member ? member.display_name : '', maxlength: 50 });
  const age = select(AGE_LIMITS, member && member.max_age != null ? String(member.max_age) : (member ? '' : '10'));
  const kids = toggle(tr('Interface enfant : grandes vignettes, menu simplifié'), member ? member.kids : true);
  const pin = h('input', { type: 'password', inputmode: 'numeric', maxlength: 8, autocomplete: 'off',
    placeholder: member && member.has_pin ? tr('Inchangé') : tr('4 à 8 chiffres, facultatif') });
  const err = h('p.form-error');
  return modal(member ? tr('Modifier {display_name}', { display_name: member.display_name }) : tr('Nouveau profil'), h('div.form',
    field(tr('Nom affiché'), name), field(tr('Restriction d’âge'), age), kids, field(tr('Code PIN'), pin),
    member && member.has_pin ? h('p.muted.small', tr('Laissez vide pour garder le code actuel.')) : null, err), [
    { label: tr('Annuler'), value: null },
    { label: member ? tr('Enregistrer') : tr('Créer le profil'), primary: true, handler: async () => {
      const body = { display_name: name.value.trim(), max_age: age.value ? Number(age.value) : null,
        kids: kids.querySelector('input').checked };
      if (pin.value) body.pin = pin.value;
      try {
        return member ? await put(`/api/me/family/${member.id}`, body) : await post('/api/me/family', body);
      } catch (e) { err.textContent = e.message; return false; }
    } },
  ]);
}

export function familyPanel(me, rerender) {
  if (!me.user.can_family && !(me.user.family && !me.user.managed)) return null;
  const list = h('div.family-list');
  const panel = h('section.panel', h('h2', tr('Ma famille')),
    h('p.muted.small', tr('Créez des profils pour les personnes de votre famille, par exemple un enfant. Ils apparaissent dans « Qui regarde ? » sur vos appareils, et seulement chez vous : ni l’administrateur ni les autres comptes ne les voient. Ils voient au plus vos bibliothèques.')),
    list,
    h('div.actions-row', h('button.btn.primary', { onclick: async () => {
      if (await memberForm(null)) { toast(tr('Profil créé'), 'ok'); rerender(); }
    } }, tr('Ajouter un profil'))));
  get('/api/me/family').then((members) => {
    list.replaceChildren(...(members.length ? members.map((m) => h('div.family-row',
      avatar(m, 36),
      h('div.grow', h('strong', m.display_name), h('div.muted.small',
        [m.max_age != null ? tr('≤ {max_age} ans', { max_age: m.max_age }) : tr('Aucune restriction'),
          m.has_pin ? tr('code PIN') : tr('sans code PIN')].join(' · '))),
      h('button.btn.small', { onclick: async () => { if (await memberForm(m)) { toast(tr('Profil mis à jour'), 'ok'); rerender(); } } }, tr('Modifier')),
      h('button.btn.small.danger', { onclick: async () => {
        if (!await confirmDialog(tr('Supprimer {display_name} ?', { display_name: m.display_name }),
          tr('Son historique, ses listes et ses réglages sont supprimés.'), tr('Supprimer'), true)) return;
        try { await del(`/api/me/family/${m.id}`); toast(tr('Profil supprimé'), 'ok'); rerender(); } catch (e) { toast(e.message, 'bad'); }
      } }, tr('Supprimer')))) : [h('p.muted.small', tr('Aucun profil pour le moment.'))]));
  }).catch((e) => list.replaceChildren(h('p.form-error.small', e.message)));
  return panel;
}
