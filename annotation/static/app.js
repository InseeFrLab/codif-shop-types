/*
 * Application d'annotation : page unique, sans dépendance.
 *
 * RÈGLES
 *   - Adresses toujours relatives (api('api/...')) : la page passe par le proxy de code-server
 *     (/proxy/<port>/), qui retire ce préfixe.
 *   - Les textes du fichier (libellés, extraits de pages web...) ne passent que par textContent
 *     (fonction el) : jamais d'innerHTML avec des données.
 *   - Les enregistrements partent un par un (file d'envoi) : deux clics rapprochés ne peuvent pas
 *     arriver au serveur dans le désordre.
 *
 * SECTIONS
 *   1. Configuration   2. État   3. Serveur (api)   4. Outils   5. Accueil   6. File des lignes
 *   7. Détail   8. Annotation   9. Nomenclature   10. Clavier   11. Dialogues   12. Démarrage
 */
'use strict';

// ---------------------------------------------------------------------------------------------
// 1. Configuration
// ---------------------------------------------------------------------------------------------
const RECHERCHES = {
  google: q => 'https://www.google.com/search?hl=fr&gl=fr&q=' + encodeURIComponent(q),
  maps: q => 'https://www.google.com/maps/search/?api=1&query=' + encodeURIComponent(q),
};
const COMMENTAIRES_RAPIDES = ['homonymes', 'commune incohérente', 'libellé illisible', 'plusieurs activités', 'enseigne introuvable'];
const DRAPEAUX = {
  erreur: 'Erreur du LLM',
  abstention_99: '99 posé par le LLM (abstention)',
  confiance_basse: 'Confiance basse',
  code_parent: 'Code de regroupement (LLM)',
  sans_recherche: 'LLM sans recherche web',
  coherence: 'Libellés équivalents aux codes différents',
  tier_B: 'Règle regex de tier B (à relire)',
  frontiere: 'Frontière floue de la nomenclature',
  code_inconnu: 'Code absent de la nomenclature',
  regles_modifiees: 'Règles modifiées depuis le run',
};
const PRIORITAIRES = ['erreur', 'abstention_99', 'confiance_basse', 'code_parent', 'sans_recherche', 'coherence'];
const METHODES = { regex: 'regex', llm: 'LLM', error: 'erreur', pending: 'en attente' };
const CHARGEMENT = Array.from(crypto.getRandomValues(new Uint8Array(6)), b => b.toString(16).padStart(2, '0')).join('');

// ---------------------------------------------------------------------------------------------
// 2. État
// ---------------------------------------------------------------------------------------------
const etat = {
  serveur: null,            // réponse de api/etat
  fichier: null,            // description du fichier ouvert
  lignes: [],               // résumés des lignes (api/ouvrir)
  annotations: {},          // {i: enregistrement}
  nmcl: null,               // {codes, parCode, frontieres}
  vue: [],                  // indices des lignes affichées (filtres et tri), figée jusqu'au prochain changement de filtre
  courante: null,           // indice de la ligne affichée
  detail: null,             // détail de la ligne courante
  details: new Map(),       // cache des détails
  filtres: { texte: '', methode: '', confiance: '', verdict: '', drapeau: '', tri: 'fichier' },
  annotateur: '',
  seq: 0,
  confirmees: {},           // {i: dernier enregistrement accepté par le serveur}
  minuterieLigne: null,     // ligne du commentaire en attente d'enregistrement
  envois: new Map(),        // {i: état à envoyer}
  envoiEnCours: false,
  echecs: new Set(),
  rechercheFaite: new Set(),
  ouverts: new Set(),       // nœuds ouverts dans l'arbre de la nomenclature
  nmclActif: -1,            // résultat sélectionné au clavier dans la recherche de nomenclature
  avance: localStorage.getItem('avance') !== 'non',
  minuterieCommentaire: null,
};

// ---------------------------------------------------------------------------------------------
// 3. Serveur
// ---------------------------------------------------------------------------------------------
async function api(chemin, opts = {}) {
  if (chemin.startsWith('/') || /^[a-z]+:/i.test(chemin)) throw new Error('adresse non relative : ' + chemin);
  const init = { method: opts.corps !== undefined || opts.brut !== undefined ? 'POST' : 'GET', headers: {} };
  if (init.method === 'POST') {
    init.headers['X-Requested-With'] = 'annotation';
    if (opts.brut !== undefined) init.body = opts.brut;
    else { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(opts.corps || {}); }
  }
  const rep = await fetch(chemin, init);
  let donnees = null;
  try { donnees = await rep.json(); } catch (e) { donnees = { erreur: 'réponse illisible du serveur (' + rep.status + ')' }; }
  if (!rep.ok) {
    const err = new Error(donnees.erreur || ('erreur ' + rep.status));
    err.statut = rep.status; err.donnees = donnees;
    throw err;
  }
  return donnees;
}

function q(params) { return new URLSearchParams(params).toString(); }

// ---------------------------------------------------------------------------------------------
// 4. Outils
// ---------------------------------------------------------------------------------------------
function el(tag, attrs, ...enfants) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'href') { if (/^https?:\/\//i.test(v)) e.href = v; }
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const c of enfants.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    e.append(c instanceof Node ? c : String(c));
  }
  return e;
}
const $ = id => document.getElementById(id);
const vider = (n, ...enfants) => { n.replaceChildren(...enfants.flat(Infinity).filter(x => x !== null && x !== undefined && x !== false)); return n; };
const sansAccents = s => String(s || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
const mots = s => sansAccents(s).split(/[^a-z0-9]+/).filter(m => m.length >= 2);

/** Texte avec les mots donnés surlignés (<mark>), construit sans innerHTML. */
function surligner(texte, aSurligner) {
  texte = String(texte || '');
  const cibles = new Set(aSurligner);
  if (!cibles.size) return [texte];
  const out = [];
  let dernier = 0;
  for (const m of texte.matchAll(/[\p{L}\p{N}]+/gu)) {
    if (cibles.has(sansAccents(m[0]))) {
      out.push(texte.slice(dernier, m.index), el('mark', null, m[0]));
      dernier = m.index + m[0].length;
    }
  }
  out.push(texte.slice(dernier));
  return out;
}

function badge(texte, classe, titre) { return el('span', { class: 'badge ' + (classe || ''), title: titre }, texte); }
function bandeau(texte, erreur) { $('bandeaux').append(el('div', { class: 'bandeau' + (erreur ? ' erreur' : '') }, texte)); }
function erreur(e) { bandeau(e.message || String(e), true); setTimeout(() => $('bandeaux').firstChild && $('bandeaux').firstChild.remove(), 9000); }
function enSaisie(cible) { return cible && (cible.tagName === 'INPUT' || cible.tagName === 'TEXTAREA' || cible.tagName === 'SELECT'); }
function libelleCode(code) { return (etat.nmcl && etat.nmcl.parCode[code] && etat.nmcl.parCode[code].libelle) || ''; }

function ouvrirRecherche(url) {
  window.open(url, '_blank', 'noopener,noreferrer');
  if (etat.courante !== null) etat.rechercheFaite.add(etat.courante);
}

// ---------------------------------------------------------------------------------------------
// 5. Accueil
// ---------------------------------------------------------------------------------------------
async function afficherAccueil(rafraichir) {
  $('travail').hidden = true; $('accueil').hidden = false;
  vider($('entete-fichier')); vider($('entete-progression')); vider($('entete-enregistrement')); vider($('entete-actions'));
  history.replaceState(null, '', location.pathname);
  const acc = vider($('accueil'), el('p', { class: 'gris' }, 'Chargement de la liste des runs…'));
  let liste;
  try { liste = await api('api/fichiers?' + q(rafraichir ? { rafraichir: 1 } : {})); }
  catch (e) { liste = { runs: [], imports: [], avertissements: [e.message] }; }

  const nom = el('input', { type: 'text', value: etat.annotateur, placeholder: 'Prénom Nom' });
  nom.addEventListener('change', () => { etat.annotateur = nom.value.trim(); localStorage.setItem('annotateur', etat.annotateur); });

  const lignesRuns = liste.runs.map(r => el('tr', { class: r.sortie ? '' : 'en-cours' },
    el('td', null, r.date || ''), el('td', { class: 'mono petit' }, r.run_id), el('td', null, r.nom || '(pas encore de sortie : run en cours)'),
    el('td', null, r.n_lignes ?? ''), el('td', null, r.websearch === false ? 'sans recherche' : (r.fournisseur || '')),
    el('td', null, r.recherche_forcee === true ? 'oui' : r.recherche_forcee === false ? 'non' : ''),
    el('td', null, r.n_annotations ? r.n_annotations + ' annotée(s)' : ''),
    el('td', null, r.sortie ? el('button', { class: 'principal', onclick: () => ouvrir({ chemin: r.sortie }) }, 'Annoter') : '')));

  const depot = el('label', { class: 'depot' }, 'Déposer ici un fichier codé (.parquet), ou cliquer pour le choisir sur l’ordinateur',
    el('input', { type: 'file', accept: '.parquet', hidden: true, onchange: ev => ev.target.files[0] && importer(ev.target.files[0]) }));
  depot.addEventListener('dragover', ev => { ev.preventDefault(); depot.classList.add('survol'); });
  depot.addEventListener('dragleave', () => depot.classList.remove('survol'));
  depot.addEventListener('drop', ev => { ev.preventDefault(); depot.classList.remove('survol'); if (ev.dataTransfer.files[0]) importer(ev.dataTransfer.files[0]); });

  const chemin = el('input', { type: 'text', placeholder: 's3://projet-budget-famille/data/shop-types-classification/runs/<run>/<nom>_coded.parquet' });
  const ouvrirChemin = () => chemin.value.trim() && ouvrir({ chemin: chemin.value.trim() });
  chemin.addEventListener('keydown', ev => { if (ev.key === 'Enter') ouvrirChemin(); });

  vider(acc,
    etat.serveur && !etat.serveur.s3_ok ? el('div', { class: 'note alerte' }, etat.serveur.message_s3) : null,
    liste.avertissements.map(a => el('div', { class: 'note alerte' }, a)),
    el('h2', null, 'Annotateur'),
    el('div', { class: 'ligne-champ' }, nom),
    el('h2', null, 'Runs ', el('button', { onclick: () => afficherAccueil(true), title: 'Relire la liste' }, 'Rafraîchir')),
    liste.runs.length ? el('table', null,
      el('thead', null, el('tr', null, ['Date', 'Run', 'Fichier codé', 'Lignes', 'Recherche', 'Forcée', 'Local', ''].map(t => el('th', null, t)))),
      el('tbody', null, lignesRuns)) : el('p', { class: 'gris' }, 'Aucun run trouvé dans ' + (etat.serveur ? etat.serveur.runs_dirs.join(', ') : '') + '.'),
    liste.imports.length ? [el('h2', null, 'Fichiers déjà ouverts ou importés'),
      el('table', null, el('tbody', null, liste.imports.map(f => el('tr', null,
        el('td', { class: 'mono petit' }, f.cle), el('td', null, f.n_annotations ? f.n_annotations + ' annotée(s)' : ''),
        el('td', null, el('button', { onclick: () => ouvrir({ chemin: f.chemin }) }, 'Annoter'))))))] : null,
    el('h2', null, 'Importer un fichier de l’ordinateur'), depot,
    el('h2', null, 'Ouvrir un chemin (s3:// ou local)'),
    el('div', { class: 'ligne-champ' }, chemin, el('button', { onclick: ouvrirChemin }, 'Ouvrir')),
    el('p', { class: 'petit gris' }, 'Chaque annotation est enregistrée tout de suite dans data/annotations/ (jamais versionné). ',
      'Le S3 n’est écrit que par le bouton « Exporter vers le S3 ».'));
}

async function importer(fichier) {
  bandeau('Envoi de ' + fichier.name + '…');
  try {
    const rep = await api('api/importer?' + q({ nom: fichier.name }), { brut: fichier });
    $('bandeaux').replaceChildren();
    demarrerTravail(rep);
  } catch (e) { $('bandeaux').replaceChildren(); erreur(e); }
}

async function ouvrir(corps) {
  if (!etat.annotateur) { erreur(new Error('Indiquer d’abord le nom de l’annotateur.')); return; }
  bandeau('Ouverture du fichier…');
  try {
    const rep = await api('api/ouvrir', { corps });
    $('bandeaux').replaceChildren();
    demarrerTravail(rep);
  } catch (e) {
    $('bandeaux').replaceChildren();
    if (e.statut === 422 && e.donnees.colonnes) return choisirColonnes(corps, e.donnees);
    erreur(e);
  }
}

function choisirColonnes(corps, donnees) {
  const options = () => donnees.colonnes.map(c => el('option', { value: c }, c));
  const lib = el('select', null, options()), com = el('select', null, options());
  boite('Colonnes du libellé et de la commune', el('p', null, donnees.erreur),
    el('p', null, 'Libellé : ', lib, '  Commune : ', com),
    el('div', { class: 'boutons' }, el('button', { class: 'principal', onclick: () => { fermerBoite(); ouvrir({ ...corps, col_label: lib.value, col_city: com.value }); } }, 'Ouvrir')));
}

// ---------------------------------------------------------------------------------------------
// 6. File des lignes
// ---------------------------------------------------------------------------------------------
async function demarrerTravail(ouverture) {
  etat.fichier = ouverture.fichier;
  etat.lignes = ouverture.lignes;
  etat.annotations = Object.fromEntries(Object.entries(ouverture.annotations).map(([k, v]) => [Number(k), v]));
  etat.confirmees = { ...etat.annotations };
  etat.details.clear(); etat.echecs.clear(); etat.rechercheFaite.clear();
  localStorage.setItem('dernier', JSON.stringify({ chemin: etat.fichier.source, cle: etat.fichier.cle }));
  try {
    const n = await api('api/nomenclature');
    etat.nmcl = { ...n, parCode: Object.fromEntries(n.codes.map(c => [c.code, c])) };
  } catch (e) { erreur(e); return; }
  $('accueil').hidden = true; $('travail').hidden = false;
  vider($('bandeaux'),
    [...etat.fichier.avertissements, etat.fichier.orphelins ? etat.fichier.orphelins + ' annotation(s) ne correspondent plus à aucune ligne (orphelines, non exportées).' : null]
      .filter(Boolean).map(a => el('div', { class: 'bandeau' }, a)));
  dessinerEntete();
  dessinerFiltres();
  calculerVue();
  const depuisAdresse = Number(location.hash.slice(1));
  const premiere = Number.isInteger(depuisAdresse) && location.hash && etat.lignes[depuisAdresse] ? depuisAdresse
    : (etat.vue.find(i => !aVerdict(i)) ?? etat.vue[0] ?? null);
  if (premiere !== null) allerA(premiere);
}

function aVerdict(i) { const a = etat.annotations[i]; return !!(a && a.verdict && !a.perimee); }

function dessinerEntete() {
  const f = etat.fichier, ri = f.run_info || {};
  vider($('entete-fichier'),
    el('span', { class: 'mono', title: f.source }, f.run_id ? f.run_id + ' · ' : '', f.source.split('/').pop()),
    ri.search_provider ? badge(ri.websearch === false ? 'sans recherche' : ri.search_provider) : null,
    ri.complete === false ? badge('run incomplet', 'basse') : null,
    badge(etat.annotateur, '', 'Annotateur (changer à l’accueil)'));
  vider($('entete-actions'),
    el('button', { onclick: () => afficherAccueil(), title: 'Revenir à la liste des runs' }, 'Changer de fichier'),
    f.importe ? null : el('button', { onclick: recharger, title: 'Recopier le fichier depuis sa source (après un --resume du run)' }, 'Recharger'),
    el('button', { onclick: dialogueBilan, title: 'B' }, 'Bilan'),
    el('button', { onclick: dialogueTelecharger }, 'Télécharger'),
    el('button', { onclick: dialogueExport }, 'Exporter vers le S3'),
    el('button', { onclick: dialogueAide, title: '?' }, '?'));
  dessinerProgression();
}

function dessinerProgression() {
  const c = { juste: 0, faux: 0, doute: 0, completer: 0, perimees: 0 };
  for (const a of Object.values(etat.annotations)) {
    if (!a.verdict) continue;
    if (a.perimee) { c.perimees++; continue; }
    c[a.verdict]++;
    if (a.verdict === 'faux' && !a.code_attendu) c.completer++;
  }
  const n = c.juste + c.faux + c.doute;
  vider($('entete-progression'),
    el('strong', null, n + '/' + etat.lignes.length), ' annotées · ',
    el('span', { class: 'marque juste' }, '✓'), c.juste, ' ', el('span', { class: 'marque faux' }, '✗'), c.faux, ' ',
    el('span', { class: 'marque doute' }, '?'), c.doute,
    c.completer ? ' · ' + c.completer + ' à compléter' : '', c.perimees ? ' · ' + c.perimees + ' périmée(s)' : '');
}

function dessinerFiltres() {
  const f = etat.filtres;
  const select = (cle, options, titre) => {
    const s = el('select', { title: titre }, options.map(([v, t]) => el('option', { value: v }, t)));
    s.value = f[cle];
    s.addEventListener('change', () => { f[cle] = s.value; calculerVue(); s.blur(); });  // rend la main aux raccourcis
    return s;
  };
  const texte = el('input', { type: 'search', placeholder: 'Chercher (libellé, commune, code, justification)', value: f.texte });
  texte.addEventListener('input', () => { f.texte = texte.value; calculerVue(); });
  vider($('file-filtres'), texte,
    select('tri', [['fichier', 'Ordre du fichier (conseillé)'], ['priorite', 'Priorité de relecture']], 'Ordre de la file'),
    select('verdict', [['', 'Tous verdicts'], ['non', 'Non annotées'], ['juste', 'Juste'], ['faux', 'Faux'], ['doute', 'Doute'],
      ['completer', 'Faux à compléter'], ['perimee', 'Périmées']], 'Verdict'),
    select('methode', [['', 'Toutes méthodes'], ...Object.entries(METHODES)], 'Méthode du pipeline'),
    select('confiance', [['', 'Toutes confiances'], ['haute', 'Confiance haute'], ['moyenne', 'Confiance moyenne'], ['basse', 'Confiance basse'], ['aucune', 'Sans confiance']], 'Confiance du LLM'),
    select('drapeau', [['', 'Tous drapeaux'], ['prioritaires', 'À relire en priorité'], ...Object.entries(DRAPEAUX)], 'Drapeau de relecture'));
}

/** Ordre de la file : « fichier » si l'échantillon est parcouru dans l'ordre, sans autre filtre que « non annotées ». */
function ordreCourant() {
  const f = etat.filtres;
  return f.tri === 'fichier' && !f.texte && !f.methode && !f.confiance && !f.drapeau && (f.verdict === '' || f.verdict === 'non') ? 'fichier' : 'cible';
}

function calculerVue() {
  const f = etat.filtres, cherche = mots(f.texte);
  etat.vue = etat.lignes.filter(l => {
    const a = etat.annotations[l.i];
    if (cherche.length) { const t = sansAccents(l.texte); if (!cherche.every(m => t.includes(m))) return false; }
    if (f.methode && l.method !== f.methode) return false;
    if (f.confiance && (f.confiance === 'aucune' ? !!l.confiance : l.confiance !== f.confiance)) return false;
    if (f.drapeau === 'prioritaires' ? !l.drapeaux.some(d => PRIORITAIRES.includes(d)) : f.drapeau && !l.drapeaux.includes(f.drapeau)) return false;
    if (f.verdict === 'non' && aVerdict(l.i)) return false;
    if (['juste', 'faux', 'doute'].includes(f.verdict) && !(aVerdict(l.i) && a.verdict === f.verdict)) return false;
    if (f.verdict === 'completer' && !(aVerdict(l.i) && a.verdict === 'faux' && !a.code_attendu)) return false;
    if (f.verdict === 'perimee' && !(a && a.verdict && a.perimee)) return false;
    return true;
  }).map(l => l.i);
  if (f.tri === 'priorite') etat.vue.sort((x, y) => etat.lignes[x].priorite - etat.lignes[y].priorite || x - y);
  dessinerListe();
}

function elementListe(i) {
  const l = etat.lignes[i], a = etat.annotations[i];
  const v = a && a.verdict && !a.perimee ? a.verdict : '';
  return el('li', { class: (v ? 'v-' + v : '') + (i === etat.courante ? ' courante' : ''), 'data-i': i, onclick: () => allerA(i) },
    el('div', { class: 'lib' }, el('span', { class: 'marque ' + v }, { juste: '✓', faux: '✗', doute: '?' }[v] || (a && a.perimee ? '!' : '·')),
      l.libelle || '(vide)', l.commune ? el('span', { class: 'gris' }, ' · ' + l.commune) : null),
    el('div', { class: 'petit' }, badge(l.code || '—', ''), badge(METHODES[l.method] || l.method || '?', l.method),
      l.confiance ? badge(l.confiance, l.confiance) : null,
      l.drapeaux.filter(d => d !== 'regles_modifiees').map(d => badge('⚑', 'drapeau', DRAPEAUX[d]))));
}

function dessinerListe() {
  const MAX = 2000;
  vider($('file-compte'), etat.vue.length + ' ligne(s)' + (etat.vue.length > MAX ? ' (les ' + MAX + ' premières affichées : affiner les filtres)' : ''),
    ordreCourant() === 'cible' ? ' · relecture ciblée' : '');
  vider($('file-liste'), etat.vue.slice(0, MAX).map(elementListe));
  majListeCourante();
}

function majListe(i) {
  const ancien = $('file-liste').querySelector('li[data-i="' + i + '"]');
  if (ancien) ancien.replaceWith(elementListe(i));
}

function majListeCourante() {
  for (const li of $('file-liste').querySelectorAll('li.courante')) li.classList.remove('courante');
  const li = $('file-liste').querySelector('li[data-i="' + etat.courante + '"]');
  if (li) { li.classList.add('courante'); li.scrollIntoView({ block: 'nearest' }); }
}

function suivante(pas, nonAnnotee) {
  const pos = etat.vue.indexOf(etat.courante);
  for (let k = pos + pas; k >= 0 && k < etat.vue.length; k += pas) {
    if (!nonAnnotee || !aVerdict(etat.vue[k])) return allerA(etat.vue[k]);
  }
  if (pos === -1 && etat.vue.length) return allerA(etat.vue[0]);
}

async function recharger() {
  if (!confirm('Recopier le fichier depuis sa source ? Les annotations dont le code a changé deviendront « périmées ».')) return;
  try { demarrerTravail(await api('api/recharger', { corps: { cle: etat.fichier.cle } })); } catch (e) { erreur(e); }
}

// ---------------------------------------------------------------------------------------------
// 7. Détail
// ---------------------------------------------------------------------------------------------
async function chargerDetail(i) {
  if (!etat.details.has(i)) etat.details.set(i, api('api/ligne?' + q({ cle: etat.fichier.cle, i })));
  try { return await etat.details.get(i); } catch (e) { etat.details.delete(i); throw e; }
}

async function allerA(i) {
  enregistrerCommentaireEnAttente();
  etat.courante = i;
  history.replaceState(null, '', '#' + i);
  majListeCourante();
  dessinerAnnotation();
  let d;
  try { d = await chargerDetail(i); } catch (e) { erreur(e); return; }
  if (etat.courante !== i) return;
  etat.detail = d;
  dessinerDetail(d);
  majAnnotation();
  ouvrirCheminsNomenclature();
  dessinerNomenclature();
  const pos = etat.vue.indexOf(i);
  if (pos >= 0 && pos + 1 < etat.vue.length) chargerDetail(etat.vue[pos + 1]).catch(() => {});
}

function requeteParDefaut(l) {
  const commune = l.commune && l.commune.toUpperCase() !== 'FRANCE' ? ' ' + l.commune : '';
  return (l.libelle + commune).trim();
}

function dessinerDetail(d) {
  const l = etat.lignes[d.i];
  vider($('detail'), blocEntree(d, l), blocDecision(d, l), blocChoix(d, l),
    d.equivalents.length ? blocEquivalents(d) : null, blocTechnique(d));
  $('detail').scrollTop = 0;
}

function blocEntree(d, l) {
  const requete = el('input', { type: 'text', value: requeteParDefaut(l), id: 'requete', title: 'Requête modifiable' });
  const autres = Object.entries(d.entree).filter(([c]) => ![etat.fichier.col_label, etat.fichier.col_city].includes(c));
  return el('div', { class: 'bloc' },
    el('div', { class: 'libelle-grand' }, l.libelle || '(libellé vide)'),
    el('div', { class: 'commune' }, l.commune || el('span', { class: 'gris' }, '(commune vide)'),
      d.indice_commune ? el('span', { class: 'indice' }, '  — ' + d.indice_commune) : null),
    el('div', { class: 'petit gris' }, autres.map(([c, v]) => [c + ' : ', v === null ? '(vide)' : String(v), '   '])),
    el('div', { class: 'verifier' }, el('span', { class: 'petit gris' }, 'Vérifier soi-même :'), requete,
      el('button', { class: 'principal', title: 'G', onclick: () => ouvrirRecherche(RECHERCHES.google(requete.value)) }, 'Google'),
      el('button', { title: 'Maj+G : libellé entre guillemets', onclick: () => ouvrirRecherche(RECHERCHES.google('"' + l.libelle + '"' + (l.commune && l.commune.toUpperCase() !== 'FRANCE' ? ' ' + l.commune : ''))) }, 'Google exact'),
      el('button', { title: 'M', onclick: () => ouvrirRecherche(RECHERCHES.maps(requete.value)) }, 'Maps'),
      el('button', { title: 'Copier la requête', onclick: () => navigator.clipboard && navigator.clipboard.writeText(requete.value) }, 'Copier')));
}

function blocDecision(d, l) {
  const c = d.code;
  const notes = [];
  if (!c.code) notes.push(el('div', { class: 'note rouge' }, 'Pas de code (' + (METHODES[d.method] || d.method) + ') : choisir Faux et le code attendu, ou Doute.'));
  else if (!c.connu) notes.push(el('div', { class: 'note alerte' }, 'Code absent de la nomenclature (ancien format ?).'));
  if (c.code === '99') notes.push(el('div', { class: 'note' }, d.method === 'regex'
    ? '99 posé par une règle exacte : le libellé ne désigne pas un lieu d’achat.'
    : 'Le modèle s’est abstenu (99) : chercher s’il existe un code précis.'));
  if (c.regroupement && c.code !== '99') notes.push(el('div', { class: 'note' }, 'Code de regroupement : vérifier si un sous-code plus précis convient.'));
  if (c.frontiere) notes.push(el('div', { class: 'note alerte' }, 'Frontière floue connue avec ', el('strong', null, c.frontiere.code + ' ' + c.frontiere.libelle),
    c.frontiere.exemples.length ? el('div', { class: 'exemples' }, 'Exemples de ' + c.frontiere.code + ' : ', c.frontiere.exemples.map(x => badge(x))) : null));
  if (l.regex_status && !['code', 'ambigu', 'aucune'].includes(l.regex_status)) notes.push(el('div', { class: 'note alerte' }, 'Statut regex ancien : ' + l.regex_status));
  return el('div', { class: 'bloc' }, el('h3', null, 'Décision du pipeline'),
    el('div', { class: 'code-grand' }, el('span', { class: 'num' }, c.code || '—'), c.libelle),
    c.chemin.length > 1 ? el('div', { class: 'fil' }, c.chemin.map((p, k) => [k ? ' › ' : '', p.code + ' ' + p.libelle])) : null,
    el('div', null, badge(METHODES[d.method] || d.method || '?', d.method),
      l.confiance ? badge('confiance ' + l.confiance, l.confiance) : (d.method === 'llm' && d.absentes.includes('llm_confidence') ? badge('confiance absente de ce fichier', 'ancien') : null),
      l.regex_tier ? badge('tier ' + l.regex_tier, '', l.regex_tier === 'B' ? 'Règle par analogie, à relire' : 'Règle déduite de la liste annotée') : null,
      l.drapeaux.map(f => badge('⚑ ' + DRAPEAUX[f], 'drapeau'))),
    c.exemples.length ? el('div', { class: 'exemples' }, el('span', { class: 'petit gris' }, 'Exemples annotés : '), c.exemples.map(x => badge(x))) : null,
    notes);
}

function blocChoix(d, l) {
  const corps = [];
  const rx = d.regex;
  const resumeRegex = () => {
    const s = rx.stocke.statut || rx.actuel.statut;
    if (s === 'ambigu') return ['Regex : ambigu entre ', (rx.stocke.candidats.length ? rx.stocke.candidats : rx.actuel.codes_candidats).map((c, k) => [k ? ', ' : '', el('strong', null, c), ' ' + libelleCode(c)]), ' → envoyé au LLM.'];
    if (s === 'aucune') return ['Regex : aucune règle ne reconnaît ce libellé → envoyé au LLM.'];
    return ['Regex : ' + s];
  };
  if (d.method === 'regex') corps.push(tableRegles(rx));
  else corps.push(el('div', { class: 'petit' }, resumeRegex()), rx.touchees.length ? el('details', null, el('summary', { class: 'petit gris' }, 'Voir les règles regex qui reconnaissent ce libellé'), tableRegles(rx)) : null);
  if (d.method === 'error') corps.push(el('div', { class: 'note rouge' }, 'Erreur : ' + (d.erreur || '(sans message)')));
  if (d.method === 'pending') corps.push(el('div', { class: 'note' }, 'Ligne non traitée par le LLM dans ce run.'));
  if (d.llm) {
    const m = d.llm;
    if (m.justification) corps.push(el('blockquote', null, m.justification));
    corps.push(el('div', { class: 'petit gris' }, [m.modele, m.fournisseur && 'recherche : ' + m.fournisseur,
      m.nb_recherches !== null ? m.nb_recherches + ' recherche(s)' : null, m.tokens ? m.tokens + ' tokens' : null].filter(Boolean).join(' · ')));
    corps.push(blocTrace(d.trace, l));
  }
  return el('div', { class: 'bloc' }, el('h3', null, 'Comment le code a été choisi'), corps);
}

function tableRegles(rx) {
  const marques = [];
  let dernier = 0;
  const spans = rx.touchees.map(t => [t.debut, t.fin]).filter(([a, b]) => b > a).sort((x, y) => x[0] - y[0]);
  for (const [a, b] of spans) {
    if (a < dernier) continue;
    marques.push(rx.normalise.slice(dernier, a), el('mark', null, rx.normalise.slice(a, b)));
    dernier = b;
  }
  marques.push(rx.normalise.slice(dernier));
  const diff = rx.differences.filter(x => x !== 'statut_ancien');
  return el('div', null,
    el('div', { class: 'petit' }, 'Libellé normalisé : ', el('code', null, marques)),
    diff.length ? el('div', { class: 'note alerte' }, 'Le run indiquait ', el('code', null, rx.stocke.regles.join(', ') || 'aucune règle'),
      ' ; les règles actuelles donnent ', el('code', null, rx.actuel.regles.join(', ') || 'aucune règle'),
      (rx.actuel.code ? ' (code ' + rx.actuel.code + ')' : ''), '. Identifiants renumérotés ou règles modifiées depuis le run.',
      rx.stockees_aujourdhui.length ? el('div', { class: 'petit' }, 'Aujourd’hui, ces identifiants désignent : ',
        rx.stockees_aujourdhui.map(s => [el('code', null, s.id), ' → ', s.code || '—', ' (', s.ref, ')  '])) : null) : null,
    rx.touchees.length ? el('table', { class: 'regles' },
      el('thead', null, el('tr', null, ['Règle', 'Code', 'Niveau', 'Tier', 'Justification', 'Motif'].map(t => el('th', null, t)))),
      el('tbody', null, rx.touchees.map(t => el('tr', { class: t.gagnante ? 'gagnante' : 'battue' },
        el('td', { class: 'mono' }, t.id), el('td', null, t.code + ' ' + t.libelle_code), el('td', null, t.niveau + ' · ' + t.niveau_texte),
        el('td', { title: t.tier === 'B' ? 'Extension par analogie, à relire' : 'Déduite de la liste annotée' }, t.tier),
        el('td', null, t.ref), el('td', null, el('code', null, t.motif))))))
      : el('div', { class: 'petit gris' }, 'Aucune règle actuelle ne reconnaît ce libellé.'));
}

function blocTrace(t, l) {
  const aSurligner = mots(l.libelle);
  if (t.source === 'illisible') return el('div', { class: 'note alerte' }, 'Trace illisible : ', el('code', null, t.brut));
  if (!t.recherches.length) return el('div', { class: 'petit gris' }, t.source === 'llm_queries' ? 'Trace détaillée absente de ce fichier.' : 'Aucune recherche web.');
  return el('div', null, t.source === 'llm_queries' ? el('div', { class: 'petit gris' }, 'Trace détaillée absente de ce fichier : requêtes seulement.') : null,
    t.recherches.map((s, k) => el('details', { class: 'recherche', open: k === 0 },
      el('summary', null, 'Recherche ' + (k + 1) + ' : « ' + s.requete + ' » ',
        el('button', { class: 'petit', title: 'Rejouer cette requête sur Google', onclick: ev => { ev.preventDefault(); ouvrirRecherche(RECHERCHES.google(s.requete)); } }, 'rejouer')),
      el('div', { class: 'petit gris' }, s.moteurs_utilises && s.moteurs_utilises.length ? 'Moteurs : ' + s.moteurs_utilises.join(', ') : '',
        s.moteurs_en_echec && s.moteurs_en_echec.length ? ' · en échec : ' + s.moteurs_en_echec.map(m => (m.moteur || m) + (m.raison ? ' (' + m.raison + ')' : '')).join(', ') : '',
        s.credits ? ' · crédits : ' + s.credits : ''),
      s.erreur ? el('div', { class: 'note rouge' }, 'Erreur de recherche : ' + s.erreur) : null,
      s.resultats.length ? el('ol', { class: 'resultats' }, s.resultats.map(r => el('li', null,
        r.url ? el('a', { href: r.url, target: '_blank', rel: 'noopener noreferrer', onclick: () => etat.rechercheFaite.add(etat.courante) }, r.titre || r.url) : el('span', null, r.titre),
        ' ', el('span', { class: 'domaine' }, r.domaine),
        el('div', { class: 'petit' }, r.extrait ? surligner(r.extrait, aSurligner) : el('span', { class: 'gris' }, '(extrait non conservé)')))))
        : (t.source === 'trace_json' ? el('div', { class: 'petit gris' }, 'Aucun résultat.') : null))));
}

function blocEquivalents(d) {
  return el('div', { class: 'bloc' }, el('h3', null, 'Libellés équivalents dans ce fichier'),
    el('ul', null, d.equivalents.map(e => {
      const a = etat.annotations[e.i];
      return el('li', { class: 'equivalent', onclick: () => allerA(e.i) }, e.libelle, e.commune ? ' · ' + e.commune : '', ' → ',
        el('strong', null, e.code || '—'), ' (' + (METHODES[e.method] || e.method) + ')',
        e.code !== d.code.code ? badge('code différent', 'basse') : null, a && a.verdict ? badge(a.verdict) : null);
    })));
}

function blocTechnique(d) {
  return el('details', { class: 'bloc technique' }, el('summary', null, 'Détails techniques (colonnes du fichier)'),
    el('dl', { class: 'colonnes' }, Object.entries(d.techniques).map(([k, v]) => [el('dt', null, k), el('dd', null, v === null ? '(vide)' : String(v))])),
    d.absentes.length ? el('div', { class: 'petit gris' }, 'Colonnes absentes de ce fichier : ' + d.absentes.join(', ')) : null,
    d.historique && d.historique.length ? [el('h3', null, 'Historique des annotations de cette ligne'),
      el('ul', { class: 'petit' }, d.historique.map(h => el('li', null, (h.horodatage || '').replace('T', ' ').slice(0, 19), ' · ', h.annotateur, ' · ',
        h.verdict || 'effacée', h.code_attendu ? ' → ' + h.code_attendu : '', h.commentaire ? ' · « ' + h.commentaire + ' »' : '', h.origine === 's3' ? ' (récupérée du S3)' : '')))] : null);
}

// ---------------------------------------------------------------------------------------------
// 8. Annotation
// ---------------------------------------------------------------------------------------------
function etatLigne(i) {
  const a = etat.annotations[i] || {};
  return { verdict: a.perimee ? null : (a.verdict || null), code_attendu: a.perimee ? '' : (a.code_attendu || ''), commentaire: a.commentaire || '' };
}

/** Panneau d'annotation complet (au changement de ligne). Le commentaire n'est construit qu'ici :
 *  les mises à jour suivantes (majAnnotation) ne touchent pas au texte en cours de frappe. */
function dessinerAnnotation() {
  const i = etat.courante;
  if (i === null) return vider($('annotation'));
  const commentaire = el('textarea', { id: 'commentaire', placeholder: 'Commentaire (C)' });
  commentaire.value = etatLigne(i).commentaire;
  commentaire.addEventListener('input', () => {
    clearTimeout(etat.minuterieCommentaire);
    etat.minuterieLigne = i;
    etat.minuterieCommentaire = setTimeout(() => { etat.minuterieCommentaire = null; enregistrerChamps({ commentaire: commentaire.value }, i); }, 800);
  });
  commentaire.addEventListener('blur', enregistrerCommentaireEnAttente);
  vider($('annotation'),
    el('div', { id: 'annot-haut' }),
    commentaire,
    el('div', { class: 'rapides' }, COMMENTAIRES_RAPIDES.map(t => el('button', { onclick: () => {
      commentaire.value = commentaire.value ? commentaire.value.replace(/\s*$/, '') + ' ; ' + t : t;
      enregistrerChamps({ commentaire: commentaire.value }, i);
    } }, t))),
    el('div', { id: 'annot-pied' }));
  majAnnotation();
}

function majAnnotation() {
  const i = etat.courante;
  if (i === null || !$('annot-haut')) return;
  const l = etat.lignes[i], a = etat.annotations[i], s = etatLigne(i);
  const codeValide = !!l.code && !!etat.nmcl && !!etat.nmcl.parCode[l.code];
  const bouton = (v, texte, touche) => el('button', { class: v + (s.verdict === v ? ' actif' : ''), title: touche,
    disabled: v === 'juste' && !codeValide, onclick: () => poserVerdict(v) }, texte);
  const attendu = s.code_attendu
    ? [el('strong', null, s.code_attendu), ' ' + libelleCode(s.code_attendu), s.verdict === 'juste' ? el('span', { class: 'gris' }, ' (= code du pipeline)') : null]
    : s.verdict === 'faux' ? 'Code attendu à compléter : le choisir dans la nomenclature ci-dessous'
      : s.verdict === 'doute' ? el('span', { class: 'gris' }, 'Code attendu facultatif (le plus probable)') : el('span', { class: 'gris' }, 'Code attendu : —');
  vider($('annot-haut'),
    el('div', { class: 'verdicts' }, bouton('juste', 'Juste (J)', 'J'), bouton('faux', 'Faux (F)', 'F'), bouton('doute', 'Doute (D)', 'D')),
    el('div', { class: 'attendu' + (s.verdict === 'faux' && !s.code_attendu ? ' a-completer' : '') }, attendu),
    a && a.perimee ? el('div', { class: 'note alerte' }, 'Annotation périmée : faite pour le code ' + (a.code_pipeline || '—') + ', le fichier indique maintenant ' + (l.code || '—') + '. À refaire.') : null);
  vider($('annot-pied'), el('div', { class: 'annot-pied petit' },
    el('span', { class: 'gris' }, a && a.horodatage && !a.perimee ? 'Annoté par ' + a.annotateur + ', ' + a.horodatage.replace('T', ' ').slice(0, 19) : (a && a.enAttente ? 'enregistrement…' : 'Non annotée')),
    el('span', null, el('label', { title: 'Passer à la ligne suivante après Juste ou le choix d’un code' },
      el('input', { type: 'checkbox', checked: etat.avance, onchange: ev => { etat.avance = ev.target.checked; localStorage.setItem('avance', etat.avance ? 'oui' : 'non'); } }), ' avance auto'),
      ' ', el('button', { onclick: () => poserVerdict(null), title: 'X' }, 'Effacer'))));
}

function poserVerdict(v) {
  const i = etat.courante;
  if (i === null) return;
  const l = etat.lignes[i], s = etatLigne(i);
  if (v === 'juste') { if (!l.code || !etat.nmcl.parCode[l.code]) return; enregistrerChamps({ verdict: 'juste', code_attendu: l.code }); avancer(); }
  else if (v === 'faux') { enregistrerChamps({ verdict: 'faux', code_attendu: s.code_attendu === l.code ? '' : s.code_attendu }); $('nmcl-recherche').focus(); }
  else if (v === 'doute') { enregistrerChamps({ verdict: 'doute', code_attendu: s.code_attendu === l.code ? '' : s.code_attendu }); $('commentaire').focus(); }
  else enregistrerChamps({ verdict: null, code_attendu: '' });
}

function choisirCode(code, avancerApres) {
  const i = etat.courante;
  if (i === null) return;
  const l = etat.lignes[i], s = etatLigne(i);
  const verdict = code === l.code ? 'juste' : (s.verdict === 'doute' ? 'doute' : 'faux');
  enregistrerChamps({ verdict, code_attendu: code });
  if (avancerApres) avancer();
}

function avancer() { if (etat.avance) setTimeout(() => suivante(1, etat.filtres.verdict === 'non'), 150); }

/** Enregistre tout de suite un commentaire en cours de frappe (changement de ligne, sortie du champ). */
function enregistrerCommentaireEnAttente() {
  if (etat.minuterieCommentaire === null) return;
  clearTimeout(etat.minuterieCommentaire);
  etat.minuterieCommentaire = null;
  const c = $('commentaire');
  if (c) enregistrerChamps({ commentaire: c.value }, etat.minuterieLigne);
}

/** Met à jour l'état local d'une ligne (la courante par défaut) et le met dans la file d'envoi. */
function enregistrerChamps(champs, i = etat.courante) {
  if (i === null || i === undefined) return;
  if (!etat.annotateur) { erreur(new Error('Nom d’annotateur manquant : revenir à l’accueil.')); return; }
  if (etat.minuterieCommentaire !== null && etat.minuterieLigne === i && !('commentaire' in champs)) {
    // un commentaire attend encore : il part avec ce verdict
    clearTimeout(etat.minuterieCommentaire);
    etat.minuterieCommentaire = null;
    if ($('commentaire')) champs = { ...champs, commentaire: $('commentaire').value };
  }
  const s = { ...etatLigne(i), ...champs };
  if (s.commentaire === etatLigne(i).commentaire && !('verdict' in champs) && !('code_attendu' in champs)) return;
  if (!s.verdict && !s.commentaire && !etat.annotations[i]) return;
  etat.seq += 1;
  const corps = { cle: etat.fichier.cle, i, ...s, annotateur: etat.annotateur, chargement: CHARGEMENT, seq: etat.seq,
    recherche_web: etat.rechercheFaite.has(i) || !!(etat.annotations[i] && etat.annotations[i].recherche_web), ordre: ordreCourant() };
  etat.annotations[i] = { ...(etat.annotations[i] || {}), ...s, perimee: false, enAttente: true };
  etat.envois.set(i, corps);
  majApresAnnotation(i);
  pomper();
}

async function pomper() {
  if (etat.envoiEnCours || !etat.envois.size) return;
  const [i, corps] = etat.envois.entries().next().value;
  etat.envois.delete(i);
  etat.envoiEnCours = true;
  majEtatEnregistrement('enregistrement…');
  try {
    const rep = await api('api/annoter', { corps });
    etat.echecs.delete(i);
    etat.confirmees[i] = rep.annotation;
    etat.details.delete(i);  // l'historique de la ligne a changé
    if (!etat.envois.has(i)) { etat.annotations[i] = rep.annotation; majApresAnnotation(i); }
    majEtatEnregistrement();
  } catch (e) {
    if (e.statut === 400) {
      // refus (code inconnu...) : on revient au dernier état accepté par le serveur
      erreur(e);
      if (!etat.envois.has(i)) {
        if (etat.confirmees[i]) etat.annotations[i] = etat.confirmees[i]; else delete etat.annotations[i];
        majApresAnnotation(i);
      }
    } else etat.echecs.add(i);
    majEtatEnregistrement();
  } finally {
    etat.envoiEnCours = false;
    pomper();
  }
}

function majEtatEnregistrement(texte) {
  const n = $('entete-enregistrement');
  if (etat.echecs.size) {
    n.className = 'echec';
    vider(n, 'non enregistré (' + etat.echecs.size + ') ', el('button', { onclick: reessayer }, 'Réessayer'));
  } else {
    n.className = '';
    vider(n, texte || (etat.envois.size ? 'enregistrement…' : 'enregistré ' + new Date().toLocaleTimeString('fr-FR')));
  }
}

function reessayer() {
  for (const i of etat.echecs) {
    const s = etatLigne(i);
    etat.seq += 1;
    etat.envois.set(i, { cle: etat.fichier.cle, i, ...s, annotateur: etat.annotateur, chargement: CHARGEMENT, seq: etat.seq,
      recherche_web: etat.rechercheFaite.has(i), ordre: ordreCourant() });
  }
  etat.echecs.clear();
  pomper();
}

function majApresAnnotation(i) {
  majListe(i);
  dessinerProgression();
  if (i === etat.courante) { majAnnotation(); dessinerNomenclature(); }
}

// ---------------------------------------------------------------------------------------------
// 9. Nomenclature
// ---------------------------------------------------------------------------------------------
function codesMarques() {
  const i = etat.courante;
  if (i === null) return { pipeline: '', attendu: '', candidats: new Set() };
  const l = etat.lignes[i];
  const candidats = new Set([...l.candidats, ...String(l.coherence || '').split(',').filter(Boolean)]);
  candidats.delete(l.code);
  return { pipeline: l.code, attendu: etatLigne(i).code_attendu, candidats };
}

function ouvrirCheminsNomenclature() {
  const m = codesMarques();
  for (const code of [m.pipeline, m.attendu, ...m.candidats]) {
    let c = etat.nmcl.parCode[code];
    while (c && c.parent) { etat.ouverts.add(c.parent); c = etat.nmcl.parCode[c.parent]; }
  }
}

function ligneCode(c, m, avecBascule) {
  const classes = ['code-ligne', c.code === m.pipeline ? 'pipeline' : '', c.code === m.attendu ? 'attendu-code' : '', m.candidats.has(c.code) ? 'candidat' : ''].join(' ');
  const ouvrable = c.enfants.length || c.exemples.length;
  return el('div', { class: classes, 'data-code': c.code, title: c.code === m.pipeline ? 'Code du pipeline' : m.candidats.has(c.code) ? 'Candidat regex ou code de cohérence' : null },
    avecBascule ? el('button', { class: 'bascule', onclick: () => { etat.ouverts.has(c.code) ? etat.ouverts.delete(c.code) : etat.ouverts.add(c.code); dessinerNomenclature(); } },
      ouvrable ? (etat.ouverts.has(c.code) ? '▾' : '▸') : '') : null,
    el('span', { class: 'choix', title: 'Choisir comme code attendu', onclick: () => choisirCode(c.code, false) },
      el('span', { class: 'num' }, c.code), c.libelle, c.exemples.length ? el('span', { class: 'nb' }, ' (' + c.exemples.length + ' ex.)') : null));
}

function dessinerNomenclature() {
  if (!etat.nmcl) return;
  const m = codesMarques();
  const recherche = $('nmcl-recherche').value.trim();
  if (recherche) return dessinerResultatsNomenclature(recherche, m);
  const noeud = (c, racine) => el('div', { class: 'noeud' + (racine ? ' racine' : '') }, ligneCode(c, m, true),
    etat.ouverts.has(c.code) && c.exemples.length ? el('div', { class: 'noeud-exemples' }, c.exemples.join(' · ')) : null,
    etat.ouverts.has(c.code) ? c.enfants.map(e => noeud(etat.nmcl.parCode[e], false)) : null);
  vider($('nmcl-arbre'), etat.nmcl.codes.filter(c => !c.parent).map(c => noeud(c, true)));
}

function resultatsNomenclature(recherche) {
  const cherche = mots(recherche);
  if (/^\d+$/.test(recherche.trim())) return etat.nmcl.codes.filter(c => c.code.startsWith(recherche.trim()));
  return etat.nmcl.codes.filter(c => {
    const t = sansAccents([c.code, c.libelle, ...c.exemples].join(' '));
    return cherche.every(x => t.includes(x));
  });
}

function dessinerResultatsNomenclature(recherche, m) {
  const res = resultatsNomenclature(recherche);
  etat.nmclActif = Math.min(Math.max(etat.nmclActif, 0), res.length - 1);
  vider($('nmcl-arbre'), res.length ? res.map((c, k) => {
    const n = el('div', { class: 'noeud racine' }, ligneCode(c, m, false),
      el('div', { class: 'noeud-exemples' }, etat.nmcl.parCode[c.code] ? [etatChemin(c.code), c.exemples.length ? ' — ' + c.exemples.join(' · ') : ''] : ''));
    if (k === etat.nmclActif) n.firstChild.classList.add('actif-clavier');
    return n;
  }) : el('div', { class: 'gris petit' }, 'Aucun code ne correspond.'));
  const actif = $('nmcl-arbre').querySelector('.actif-clavier');
  if (actif) actif.scrollIntoView({ block: 'nearest' });
}

function etatChemin(code) {
  const out = [];
  let c = etat.nmcl.parCode[etat.nmcl.parCode[code].parent];
  while (c) { out.unshift(c.code + ' ' + c.libelle); c = etat.nmcl.parCode[c.parent]; }
  return out.join(' › ');
}

function initNomenclature() {
  const champ = $('nmcl-recherche');
  champ.addEventListener('input', () => { etat.nmclActif = 0; dessinerNomenclature(); });
  champ.addEventListener('keydown', ev => {
    const res = champ.value.trim() ? resultatsNomenclature(champ.value) : [];
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      etat.nmclActif += ev.key === 'ArrowDown' ? 1 : -1;
      dessinerNomenclature();
    } else if (ev.key === 'Enter' && res.length) {
      ev.preventDefault();
      const c = res[Math.min(Math.max(etat.nmclActif, 0), res.length - 1)];
      champ.value = ''; champ.blur(); etat.nmclActif = 0;
      choisirCode(c.code, !ev.shiftKey && etatLigne(etat.courante).verdict !== 'doute');
      dessinerNomenclature();
    } else if (ev.key === 'Escape') { champ.value = ''; champ.blur(); dessinerNomenclature(); }
  });
  $('nmcl-tout').addEventListener('click', () => {
    const tout = etat.nmcl.codes.filter(c => c.enfants.length || c.exemples.length).map(c => c.code);
    if (tout.every(c => etat.ouverts.has(c))) etat.ouverts.clear(); else tout.forEach(c => etat.ouverts.add(c));
    dessinerNomenclature();
  });
}

// ---------------------------------------------------------------------------------------------
// 10. Clavier
// ---------------------------------------------------------------------------------------------
function initClavier() {
  document.addEventListener('keydown', ev => {
    if (ev.key === 'Escape') { if (!$('calque').hidden) fermerBoite(); else if (enSaisie(document.activeElement)) document.activeElement.blur(); return; }
    if (!$('calque').hidden || $('travail').hidden) return;
    if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); enregistrerCommentaireEnAttente(); suivante(1, false); return; }
    if (enSaisie(ev.target) || ev.ctrlKey || ev.metaKey || ev.altKey) return;
    const l = etat.courante !== null ? etat.lignes[etat.courante] : null;
    const actions = {
      j: () => poserVerdict('juste'), f: () => poserVerdict('faux'), d: () => poserVerdict('doute'), x: () => poserVerdict(null),
      ArrowDown: () => suivante(1), ArrowUp: () => suivante(-1), u: () => suivante(1, true),
      g: () => l && ouvrirRecherche(RECHERCHES.google($('requete') ? $('requete').value : requeteParDefaut(l))),
      G: () => l && ouvrirRecherche(RECHERCHES.google('"' + l.libelle + '"' + (l.commune && l.commune.toUpperCase() !== 'FRANCE' ? ' ' + l.commune : ''))),
      m: () => l && ouvrirRecherche(RECHERCHES.maps($('requete') ? $('requete').value : requeteParDefaut(l))),
      '/': () => $('nmcl-recherche').focus(), c: () => $('commentaire') && $('commentaire').focus(),
      b: dialogueBilan, '?': dialogueAide,
    };
    // Maj+G garde sa majuscule (Google exact) ; les autres lettres valent en minuscule ou majuscule.
    const touche = ev.key.length === 1 && ev.key !== 'G' ? ev.key.toLowerCase() : ev.key;
    const action = actions[touche];
    if (action) { ev.preventDefault(); action(); }
  });
}

// ---------------------------------------------------------------------------------------------
// 11. Dialogues
// ---------------------------------------------------------------------------------------------
function boite(titre, ...contenu) {
  vider($('boite'), el('h2', null, titre), contenu);
  $('calque').hidden = false;
}
function fermerBoite() { $('calque').hidden = true; vider($('boite')); }

function dialogueAide() {
  const raccourcis = [['J', 'Juste, puis ligne suivante'], ['F', 'Faux, puis choisir le code attendu dans la nomenclature'], ['D', 'Doute, puis commentaire'],
    ['X', 'Effacer l’annotation'], ['↓ / ↑', 'Ligne suivante / précédente'], ['U', 'Ligne non annotée suivante'],
    ['G', 'Google (libellé + commune)'], ['Maj+G', 'Google, libellé entre guillemets'], ['M', 'Google Maps'],
    ['/', 'Chercher dans la nomenclature (↑ ↓ puis Entrée pour choisir, Maj+Entrée pour rester sur la ligne)'],
    ['C', 'Commentaire'], ['Ctrl+Entrée', 'Enregistrer et passer à la ligne suivante'], ['B', 'Bilan'], ['Échap', 'Quitter le champ ou la fenêtre']];
  boite('Aide',
    el('h3', null, 'Verdicts'),
    el('ul', null,
      el('li', null, el('strong', null, 'Juste'), ' : le code du pipeline est le meilleur que l’information disponible permette, y compris un code de regroupement, ou 99 quand même un humain ne peut pas trancher.'),
      el('li', null, el('strong', null, 'Faux'), ' : un meilleur code existe (un sous-code plus précis, un vrai code à la place d’un 99 du LLM…) : le choisir comme code attendu.'),
      el('li', null, el('strong', null, 'Doute'), ' : impossible de trancher ; code attendu facultatif (le plus probable), commentaire conseillé.')),
    el('p', null, 'Pour mesurer la qualité, annoter dans l’ordre du fichier (échantillon aléatoire) : le Bilan ne calcule les taux que sur le début du fichier annoté sans trou. La relecture ciblée (filtres, tri par priorité) vient ensuite.'),
    el('h3', null, 'Raccourcis'),
    el('table', null, el('tbody', null, raccourcis.map(([k, t]) => el('tr', null, el('td', null, el('kbd', null, k)), el('td', null, t))))),
    el('p', { class: 'petit gris' }, 'Les annotations sont enregistrées à chaque clic dans data/annotations/ (jamais versionné). Le S3 n’est écrit que par « Exporter vers le S3 ».'),
    el('div', { class: 'boutons' }, el('button', { onclick: fermerBoite }, 'Fermer')));
}

function dialogueBilan() {
  // Début du fichier annoté sans trou : seul ce début est un échantillon aléatoire.
  let k = 0;
  while (k < etat.lignes.length && aVerdict(k)) k++;
  const groupe = l => l.method === 'llm' ? (l.websearch === false ? 'LLM sans recherche web' : 'LLM avec recherche web') : ({ regex: 'Regex', error: 'Erreur', pending: 'En attente' }[l.method] || l.method);
  const compter = (indices, cle) => {
    const t = new Map();
    for (const i of indices) {
      const g = cle(etat.lignes[i]), v = etat.annotations[i].verdict;
      if (!t.has(g)) t.set(g, { n: 0, juste: 0, faux: 0, doute: 0 });
      const x = t.get(g); x.n++; x[v]++;
    }
    const total = { n: 0, juste: 0, faux: 0, doute: 0 };
    for (const x of t.values()) for (const c in total) total[c] += x[c];
    return [...t.entries(), ['Ensemble', total]];
  };
  const pct = (a, n) => n ? Math.round(100 * a / n) + ' %' : '';
  const table = lignes => el('table', null,
    el('thead', null, el('tr', null, ['', 'Lignes', 'Juste', 'Faux', 'Doute'].map(t => el('th', null, t)))),
    el('tbody', null, lignes.map(([g, x]) => el('tr', null, el('td', null, g), el('td', null, x.n),
      el('td', null, x.juste + ' (' + pct(x.juste, x.n) + ')'), el('td', null, x.faux + ' (' + pct(x.faux, x.n) + ')'), el('td', null, x.doute + ' (' + pct(x.doute, x.n) + ')')))));
  const prefixe = [...Array(k).keys()];
  const hors = Object.keys(etat.annotations).map(Number).filter(i => i >= k && aVerdict(i));
  const llm = prefixe.filter(i => etat.lignes[i].method === 'llm');
  boite('Bilan',
    el('p', null, el('strong', null, k + ' ligne(s) représentative(s) sur ' + etat.lignes.length),
      ' : le début du fichier annoté sans trou. Les taux ci-dessous ne portent que sur elles (échantillon aléatoire).'),
    k ? table(compter(prefixe, groupe)) : el('p', { class: 'gris' }, 'Annoter les premières lignes du fichier, dans l’ordre, pour obtenir des taux.'),
    llm.length ? [el('h3', null, 'LLM : confiance déclarée × verdict'), table(compter(llm, l => 'confiance ' + (l.confiance || 'absente')))] : null,
    hors.length ? el('p', { class: 'petit gris' }, hors.length + ' autre(s) ligne(s) annotée(s) après le premier trou (relecture ciblée) : comptées dans l’export, pas dans ces taux.') : null,
    el('div', { class: 'boutons' }, el('button', { onclick: fermerBoite }, 'Fermer')));
}

function dialogueTelecharger() {
  const lien = fmt => () => {
    const a = el('a', { href: new URL('api/telecharger?' + q({ cle: etat.fichier.cle, format: fmt }), location.href).href, download: '' });
    document.body.append(a); a.click(); a.remove();
  };
  boite('Télécharger les annotations',
    el('p', null, 'Une ligne par annotation (hors périmées), avec les colonnes d’entrée, celles du pipeline et celles de l’annotation.'),
    el('div', { class: 'boutons' }, el('button', { onclick: lien('csv') }, 'CSV (;)'), el('button', { onclick: lien('parquet') }, 'Parquet'),
      el('button', { onclick: fermerBoite }, 'Fermer')));
}

async function dialogueExport() {
  let a;
  try { a = await api('api/exporter', { corps: { cle: etat.fichier.cle, annotateur: etat.annotateur, confirme: false } }); }
  catch (e) { erreur(e); return; }
  const perte = el('input', { type: 'checkbox' });
  const exporter = async () => {
    try {
      const r = await api('api/exporter', { corps: { cle: etat.fichier.cle, annotateur: etat.annotateur, confirme: true, accepter_perte: perte.checked } });
      boite('Export terminé', el('p', null, r.ecrit + ' ligne(s) écrite(s) dans ', el('code', null, r.chemin)),
        el('div', { class: 'boutons' }, el('button', { onclick: fermerBoite }, 'Fermer')));
    } catch (e) { erreur(e); }
  };
  const recuperer = async () => {
    try {
      const r = await api('api/recuperer', { corps: { cle: etat.fichier.cle, annotateur: etat.annotateur } });
      fermerBoite(); demarrerTravail(r);
      bandeau(r.ajoutees + ' annotation(s) récupérée(s) depuis l’export S3.');
    } catch (e) { erreur(e); }
  };
  boite('Exporter vers le S3',
    el('p', null, 'Fichier : ', el('code', null, a.chemin)),
    el('ul', null, el('li', null, a.n + ' annotation(s) exportée(s)'),
      a.a_completer ? el('li', null, a.a_completer + ' « faux » sans code attendu (à compléter)') : null,
      a.perimees ? el('li', null, a.perimees + ' annotation(s) périmée(s), non exportée(s)') : null,
      a.orphelins ? el('li', null, a.orphelins + ' annotation(s) orpheline(s), non exportée(s)') : null,
      a.distant !== null ? el('li', null, 'Un export existe déjà (' + a.distant + ' ligne(s)) : il sera remplacé.') : null),
    a.distantes_absentes ? el('div', { class: 'note rouge' }, a.distantes_absentes + ' ligne(s) de l’export existant ne sont pas annotées ici : les récupérer d’abord, sinon elles seront perdues. ',
      el('label', null, perte, ' accepter de les perdre')) : null,
    el('div', { class: 'boutons' },
      a.distant ? el('button', { onclick: recuperer, title: 'Ajouter ici les annotations de l’export qui manquent en local' }, 'Récupérer l’export S3') : null,
      el('button', { class: 'principal', onclick: exporter, disabled: !a.n }, 'Exporter'), el('button', { onclick: fermerBoite }, 'Annuler')));
}

// ---------------------------------------------------------------------------------------------
// 12. Démarrage
// ---------------------------------------------------------------------------------------------
async function demarrer() {
  initNomenclature();
  initClavier();
  $('calque').addEventListener('click', ev => { if (ev.target === $('calque')) fermerBoite(); });
  window.addEventListener('beforeunload', ev => { enregistrerCommentaireEnAttente(); if (etat.envois.size || etat.envoiEnCours) ev.preventDefault(); });
  try { etat.serveur = await api('api/etat'); } catch (e) { erreur(e); return; }
  etat.annotateur = localStorage.getItem('annotateur') || etat.serveur.annotateur || '';
  if (!etat.serveur.s3_ok) bandeau(etat.serveur.message_s3);
  if (etat.serveur.courant) return demarrerTravail(etat.serveur.courant);
  const dernier = JSON.parse(localStorage.getItem('dernier') || 'null');
  if (dernier && etat.annotateur) {
    try { return demarrerTravail(await api('api/ouvrir', { corps: { chemin: dernier.chemin } })); }
    catch (e) { localStorage.removeItem('dernier'); }
  }
  afficherAccueil();
}

demarrer();
