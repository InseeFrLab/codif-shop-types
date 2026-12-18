"""
prompt.py : le prompt de classification, versionné dans Langfuse, avec une copie locale.

PRINCIPE
    La version de référence du prompt est dans Langfuse (projet de LANGFUSE_PUBLIC_KEY), sous le nom
    "classification" : un prompt texte, et sa config JSON. On le modifie dans l'interface de Langfuse,
    où chaque modification crée une version numérotée ; un run charge la version qui porte l'étiquette
    "production" (--prompt-label, ou --prompt-version N) et note son numéro dans run.json, pour qu'une
    reprise utilise la même.
    La copie locale (llm/prompts/classification.txt et classification.config.json) est commitée : elle
    garde l'historique dans git, sert si le service Langfuse disparaît (--prompt-source fichier) et aux
    tests hors réseau.

FORMAT (le même dans Langfuse et dans la copie locale)
    texte  : variables {{nomenclature}}, {{libelle}}, {{ville}}, {{consignes_recherche}},
             {{resultats_defaut}}, {{max_resultats}} (syntaxe de Langfuse, qui les affiche)
    config : {"consignes_recherche": {"obligatoire": "…", "libre": "…"}}, les consignes de recherche
             selon le mode (--force-search ou non), avec la variable {{max_recherches}}

COMMANDES
    uv run -m llm.prompt tirer [--etiquette production | --version N]   # Langfuse -> copie locale (puis git diff)
    uv run -m llm.prompt publier [--etiquette production] [-m "message"]  # copie locale -> nouvelle version Langfuse
"""

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from llm import tracage

NOM = "classification"
DOSSIER = Path(__file__).parent / "prompts"
FICHIER_TEXTE = DOSSIER / "classification.txt"
FICHIER_CONFIG = DOSSIER / "classification.config.json"
ETIQUETTE = "production"
SOURCES = ("langfuse", "fichier")
MODES = ("obligatoire", "libre")  # clés des consignes de recherche : --force-search, ou non
VARIABLES_REQUISES = ("nomenclature", "libelle", "ville")  # un prompt sans elles ne peut pas classer
VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


@dataclass(frozen=True)
class Prompt:
    texte: str
    consignes: dict  # {"obligatoire": …, "libre": …}
    source: str  # "langfuse" ou "fichier"
    version: int | None = None  # numéro de version Langfuse (None pour la copie locale)
    etiquette: str | None = None
    langfuse: object = field(default=None, compare=False, repr=False)  # objet du SDK, pour relier les traces

    @property
    def empreinte(self) -> str:
        """sha256 du texte et des consignes : deux prompts identiques ont la même."""
        contenu = json.dumps([self.texte, self.consignes], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(contenu.encode("utf-8")).hexdigest()

    def info(self) -> dict:
        """Ce que run.json garde du prompt d'un run."""
        return {"source": self.source, "nom": NOM, "version": self.version, "etiquette": self.etiquette,
                "sha256": self.empreinte}

    def decrire(self) -> str:
        if self.source == "langfuse":
            return f"prompt Langfuse « {NOM} » version {self.version}" + (f" (étiquette {self.etiquette})" if self.etiquette else "")
        racine = Path(__file__).parent.parent
        chemin = FICHIER_TEXTE.relative_to(racine) if FICHIER_TEXTE.is_relative_to(racine) else FICHIER_TEXTE
        return f"prompt local {chemin}"


def remplir(gabarit: str, **variables) -> str:
    """Remplace les {{variable}} du gabarit, en une passe (une valeur qui contient « {{ » reste telle
    quelle). Lève ValueError si le gabarit contient une variable non fournie."""
    inconnues = sorted(set(VARIABLE.findall(gabarit)) - variables.keys())
    if inconnues:
        raise ValueError(f"variable(s) du prompt sans valeur : {', '.join(inconnues)}")
    return VARIABLE.sub(lambda m: str(variables[m[1]]), gabarit)


def verifier(texte: str, config) -> dict:
    """Vérifie un prompt (texte et config) et renvoie ses consignes. Lève ValueError si un élément manque."""
    presentes = set(VARIABLE.findall(texte))
    absentes = [v for v in VARIABLES_REQUISES if v not in presentes]
    if absentes:
        raise ValueError(f"le texte du prompt n'a pas la ou les variables {', '.join('{{' + v + '}}' for v in absentes)}")
    consignes = (config or {}).get("consignes_recherche") if isinstance(config, dict) else None
    if not isinstance(consignes, dict) or not all(isinstance(consignes.get(m), str) for m in MODES):
        raise ValueError('la config du prompt doit contenir {"consignes_recherche": {"obligatoire": "…", "libre": "…"}}')
    return {m: consignes[m] for m in MODES}


def lire_fichier() -> Prompt:
    """La copie locale."""
    texte = FICHIER_TEXTE.read_text(encoding="utf-8")
    config = json.loads(FICHIER_CONFIG.read_text(encoding="utf-8"))
    return Prompt(texte, verifier(texte, config), "fichier")


def charger(source: str = "langfuse", etiquette: str | None = ETIQUETTE, version: int | None = None) -> Prompt:
    """Le prompt d'un run : depuis Langfuse (version, sinon étiquette), ou la copie locale.

    Lève SystemExit avec un message clair si Langfuse ne peut pas le fournir : mieux vaut arrêter le run
    avant tout appel payant que de le lancer avec un autre prompt que celui voulu."""
    if source == "fichier":
        return lire_fichier()
    if source != "langfuse":
        raise ValueError(f"source de prompt inconnue : {source!r} (langfuse ou fichier)")
    secours = f"--prompt-source fichier pour utiliser la copie locale {FICHIER_TEXTE.name}"
    if not tracage.configure():
        raise SystemExit(f"Prompt : {', '.join(tracage.manquantes())} absente(s) du .env, nécessaire(s) pour lire le "
                         f"prompt dans Langfuse (README, « Langfuse ») ; ou {secours}.")
    quoi = f"version {version}" if version is not None else f"étiquette {etiquette}"
    try:
        p = tracage.client().get_prompt(NOM, version=version, label=None if version is not None else etiquette,
                                        type="text", cache_ttl_seconds=0, max_retries=2, fetch_timeout_seconds=20)
        return Prompt(p.prompt, verifier(p.prompt, p.config), "langfuse", p.version,
                      None if version is not None else etiquette, p)
    except ValueError as e:
        raise SystemExit(f"Prompt Langfuse « {NOM} » ({quoi}) invalide : {e}.") from e
    except Exception as e:  # réseau, clés refusées, prompt ou étiquette introuvable
        raise SystemExit(f"Prompt Langfuse « {NOM} » ({quoi}) introuvable ou Langfuse injoignable "
                         f"({type(e).__name__}: {e}) ; {secours}.") from e


# --------------------------------------------------------------------------------------
# Ligne de commande : copie locale <-> Langfuse
# --------------------------------------------------------------------------------------
def ecrire_fichier(texte: str, consignes: dict) -> None:
    FICHIER_TEXTE.write_text(texte, encoding="utf-8")
    FICHIER_CONFIG.write_text(json.dumps({"consignes_recherche": consignes}, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")


def projet() -> str:
    """Le projet Langfuse des clés (c'est lui qui reçoit le prompt) et le lien vers le prompt."""
    try:
        p = tracage.projet()
        return f"projet « {p['name']} » : {tracage.base_url()}/project/{p['id']}/prompts/{NOM}"
    except Exception as e:  # information seulement
        return f"projet des clés LANGFUSE_* (nom non lu : {type(e).__name__})"


def tirer(etiquette: str | None, version: int | None) -> None:
    p = charger("langfuse", etiquette, version)
    ecrire_fichier(p.texte, p.consignes)
    print(f"{p.decrire()} ({projet()}) écrite dans {FICHIER_TEXTE} et {FICHIER_CONFIG.name}. "
          f"« git diff llm/prompts » montre ce qui a changé ; commiter la copie.")


def publier(etiquette: str | None, message: str | None) -> None:
    local = lire_fichier()
    if not tracage.configure():
        raise SystemExit(f"{', '.join(tracage.manquantes())} absente(s) du .env.")
    langfuse = tracage.client()
    ou = projet()
    try:  # dernière version ("latest" : étiquette posée par Langfuse sur la plus récente). L'API brute,
        # contrairement à get_prompt, ne journalise pas d'avertissement quand le prompt n'existe pas encore.
        derniere = langfuse.api.prompts.get(NOM, label="latest")
    except Exception:
        derniere = None  # pas encore de prompt de ce nom (ou Langfuse injoignable : create_prompt le dira)
    if (derniere is not None and getattr(derniere, "prompt", None) == local.texte
            and (derniere.config or {}).get("consignes_recherche") == local.consignes):
        raise SystemExit(f"La copie locale est identique à la version {derniere.version} du {ou} : rien à publier.")
    p = langfuse.create_prompt(name=NOM, prompt=local.texte, type="text", config={"consignes_recherche": local.consignes},
                               labels=[etiquette] if etiquette else [], commit_message=message)
    print(f"Prompt « {NOM} » : version {p.version} créée" + (f", étiquette {etiquette}" if etiquette else "")
          + f", dans le {ou}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Prompt de classification : copie locale <-> Langfuse.")
    sous = ap.add_subparsers(dest="commande", required=True)
    t = sous.add_parser("tirer", help="réécrit la copie locale avec une version de Langfuse")
    groupe = t.add_mutually_exclusive_group()
    groupe.add_argument("--etiquette", default=ETIQUETTE, help=f"étiquette de la version (défaut {ETIQUETTE})")
    groupe.add_argument("--version", type=int, help="numéro de version")
    p = sous.add_parser("publier", help="crée dans Langfuse une nouvelle version à partir de la copie locale")
    p.add_argument("--etiquette", default=ETIQUETTE,
                   help=f"étiquette donnée à la nouvelle version (défaut {ETIQUETTE}) ; \"\" pour aucune")
    p.add_argument("-m", "--message", help="description du changement (commit message de Langfuse)")
    args = ap.parse_args()
    if args.commande == "tirer":
        tirer(None if args.version is not None else args.etiquette, args.version)
    else:
        publier(args.etiquette or None, args.message)
    tracage.vider()


if __name__ == "__main__":
    sys.exit(main())
