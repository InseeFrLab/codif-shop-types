# Tests du pipeline

Lancement : `uv run pytest` (hors réseau), `--reseau` (accès, gratuit), `--reel` (tout, payant, avant chaque run). Les numéros ci-dessous sont ceux des fonctions `test_NN_…`.

Ces tests vérifient deux choses :

- que l'environnement fonctionne : identifiants, accès au S3, à llm.lab, au modèle voulu et à l'API de recherche web Serper ;
- que le pipeline produit des sorties correctes avec de vrais appels.

Les vrais appels au LLM et à Serper consomment du crédit : leur nombre est plafonné (voir « Maîtrise du coût »). SearXNG n'est pas testé. Les tests qui font une recherche web passent par Serper, choisi explicitement avec `--search-provider serper`, quel que soit le réglage du `.env`.

## Configuration (aucun appel réseau)

1. **Les identifiants sont présents.** Ces variables existent et ne sont pas vides :

   - `LLM_LAB_API_KEY` et `LLM_LAB_MODEL` ;
   - `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` et `AWS_ENDPOINT_URL` ;
   - `SERPER_API_KEY` ;
   - `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` et `LANGFUSE_BASE_URL`.

   En cas d'échec, le message dit exactement laquelle manque.
2. **Le fichier `.env` n'est pas suivi par git**, pour que la clé llm.lab ne soit jamais commitée.

## S3

3. **Le jeton est valide.** On liste le dossier du projet sur le bucket. Le jeton du SSP Cloud expire au bout de quelques heures : c'est la panne la plus fréquente.
4. **La nomenclature se lit et elle est cohérente** (`nmcl_magasins_exemples.csv`, lue par défaut, et `nmcl_magasins.csv`) :

   - environ 76 codes ;
   - les colonnes attendues ;
   - chaque code a son parent (par exemple, `111` a `11`, qui a `1`).
5. **Les données d'entrée sont lisibles.** Les fichiers à coder (dossier `real-inputs/`, un par vague d'enquête) et au moins un échantillon existent, avec les colonnes du libellé et de la commune.
6. **Écrire puis supprimer fonctionne.** On écrit un petit fichier dans un dossier de test du bucket, on le relit, puis on le supprime avec la commande `aws s3 rm`. C'est elle que le pipeline utilise pour effacer le cache d'un run terminé : il faut donc vérifier qu'elle est installée et qu'elle a les droits.
7. **Le dossier des runs se liste.** La reprise (`--resume`), `--cache` avec des identifiants de run et l'application d'annotation en ont besoin.

## Langfuse

Ces tests portent un numéro à part (L1, L2) pour ne pas renuméroter les autres. Ils sont gratuits : ils ne font que lire.

- L1. **Langfuse répond et accepte les clés** : lecture du projet des clés (`tracage.projet`, la même que celle d'un run pour les liens des traces ; pas `auth_check` du SDK, qui échoue sur le serveur du SSP Cloud : sa réponse n'a pas le champ `organization` que le SDK exige).
- L2. **Le prompt que lira le run existe** : le prompt `classification` étiqueté `production` contient les variables `{{nomenclature}}`, `{{libelle}}` et `{{ville}}`, sa config contient les deux consignes de recherche, et il se remplit. Si la copie locale (`llm/prompts/`) en diffère, le bilan le signale : ce n'est qu'une alerte.

Le premier appel payant (test 10) exige L1 et L2 : sans prompt, un run s'arrêterait avant le LLM.

## llm.lab et le modèle

8. **Le serveur répond et la clé est acceptée.** On demande la liste des modèles, ce qui ne consomme aucun token.
9. **Le modèle voulu est disponible :** `LLM_LAB_MODEL` figure dans cette liste.
10. **Un appel minimal répond.** Une question très courte reçoit une réponse avant le délai maximal (`LLM_LAB_TIMEOUT`), et la réponse renvoie bien le décompte des tokens.
11. **Le modèle accepte l'appel d'outils obligatoire** (`tool_choice="required"`). Le pipeline force une recherche au premier appel : si llm.lab cesse d'accepter ce réglage, toutes les lignes envoyées au LLM tombent en erreur.

## Serper

12. **La clé est acceptée et une recherche donne des résultats.** On affiche le crédit restant, avec une alerte sous un seuil.
13. **Les résultats ont la forme attendue :** un titre, une adresse et un extrait pour chacun. Ce sont eux qui alimentent la trace relue par les annotateurs.

## Pipeline avec de vrais appels

Le fichier de test du dépôt, `data/shops.parquet` (14 lignes), envoie 10 couples au LLM. Les tests 15 à 17 utilisent donc une entrée réduite : par exemple 4 lignes, dont 2 codées par la regex et 2 envoyées au LLM.

14. **Une enseigne connue est bien classée.** On la classe avec recherche web, et on vérifie :

    - qu'au moins une recherche a été faite ;
    - que la réponse est un JSON valide, avec un code de la nomenclature, idéalement le code attendu ;
    - que la confiance est valide (haute, moyenne ou basse) et que la justification n'est pas vide ;
    - que les tokens et les durées sont remplis.
15. **Un petit run complet réussit.** On lance `run.py` sur l'entrée réduite, en écrivant dans un dossier de test sur le S3 :

    - la sortie est écrite, avec autant de lignes que l'entrée, dans le même ordre ;
    - le run est marqué terminé, son cache est supprimé et `metrics.json` est présent ;
    - la sortie est cohérente :
      - chaque code est dans la nomenclature et son libellé est le bon ;
      - une ligne codée par la regex n'a pas de colonnes `llm_*` ;
      - une ligne codée par le LLM a fait une recherche et sa trace est lisible ;
      - chaque ligne codée par le LLM porte la version du prompt notée dans `run.json` et, si Langfuse trace, le lien de sa trace.
16. **La reprise ne refait pas les appels déjà faits.** On lance un run avec `--limit 1`, puis on le reprend avec `--resume`. La reprise ne fait que les appels restants, ce que confirme `metrics.json`.
17. **`--cache` évite les appels.** Un second run avec `--cache` sur le premier n'appelle pas le LLM pour les couples déjà codés. Leur colonne `cache_source` indique le fichier d'origine.

## Maîtrise du coût

18. **Plafonds globaux :** un nombre maximal d'appels au LLM et de recherches Serper par lancement des tests. Une fois le plafond atteint, les tests s'arrêtent au lieu de consommer.
19. **Bilan de consommation** affiché à la fin : couples envoyés au LLM, appels au modèle, tokens, recherches Serper, avec leur détail par test et le nombre de résultats demandés à chaque recherche, crédit Serper au début et à la fin, et résultat du test 14.
20. **Lancement séparé :** les tests avec de vrais appels se lancent explicitement, à part des tests sans réseau, qui restent gratuits et peuvent tourner à chaque modification.
21. **Nettoyage :** les tests suppriment leur dossier sur le S3 à la fin, même en cas d'échec.

Estimation pour un lancement complet :

- **LLM :** environ 5 couples (1 pour le test 14, 2 pour le test 15, 2 pour le test 16, aucun pour le test 17).
- **Serper :** au moins une recherche par couple. Un couple peut en faire plusieurs, 3 au plus (valeur par défaut de `--max-searches`), d'où 6 à 16 recherches, en comptant celle du test 12. Ce sont des tentatives : une recherche retentée après une panne passagère de Serper (3 tentatives au plus) compte autant de fois qu'elle a été envoyée.

## Décisions

- **Plafonds** : 10 couples envoyés au LLM, 40 appels au modèle et 20 recherches Serper par lancement. Le client du modèle peut refaire une fois un appel en échec : ce second envoi n'est pas compté. Côté Serper, au contraire, chaque tentative d'une recherche compte : un Serper instable peut donc atteindre le plafond de 20 recherches.
- **Ordre** : les tests gratuits (1 à 9, et la lecture du crédit du test 12) passent avant les tests payants. Si un accès échoue, aucun appel payant n'est fait. Seule exception : une clé Serper refusée n'est constatée qu'à la vraie recherche du test 12, après les deux ou trois appels au modèle des tests 10 et 11.
- **Dossier de test sur le S3** : `tests/` à côté de `runs/`, avec un sous-dossier par lancement, supprimé à la fin. Deux lancements simultanés ne s'effacent pas l'un l'autre. Les restes de plus de 24 h (lancement tué) sont supprimés au lancement suivant.
- **Enseigne de référence du test 14** : MOBILITES GINKO, à Besançon, code attendu 651. Un autre code valide donne une alerte, pas un échec.
- **Entrée réduite des tests 15 à 17** : SUPER U (regex), MK2 (LLM), ELEPHANT BLEU (regex), MOBILITES GINKO (LLM). Elle est définie dans `outils.py` et écrite sur le S3 à chaque lancement.

## Écarts avec la liste

- **Test 1** : `AWS_SESSION_TOKEN` n'est pas exigé : il est vide avec un compte de service du SSP Cloud. Le test 3 vérifie l'accès réel, et son message d'échec signale un jeton vide.
- **Test 11** : si llm.lab ignorait `tool_choice="required"` au lieu de le refuser, les lignes ne tomberaient pas en erreur : elles seraient codées sans recherche. Le test vérifie donc qu'un appel d'outil est bien renvoyé.
- **Test 12** : le crédit restant vient d'une adresse que Serper ne documente pas (`/account`). Si elle ne répond pas, le bilan affiche « inconnu », sans échec.
- **Test 13** : le titre et l'adresse sont exigés pour chaque résultat, l'extrait pour au moins un.
- **Tests 14 et 15** : une recherche Serper qui échoue encore après ses nouvelles tentatives abandonne le couple : la ligne est en erreur, sans code, et le test échoue sur ce message (« Recherche web indisponible »). Une ligne codée n'a donc jamais de recherche en échec ; les tests exigent tout de même une recherche réussie avec des résultats, car une recherche peut réussir sans résultat, et une requête vide est refusée sans être une recherche.
- **Test 14** : il utilise le prompt Langfuse étiqueté `production`, comme un run, et vérifie que la version est rendue.
- **Traces des tests** : avec `--reel`, les traces partent dans l'environnement `tests` de Langfuse (`LANGFUSE_TRACING_ENVIRONMENT`), à part de celles des runs.
- **Ajout** : hors réseau, aucun test ne contacte Langfuse (variables `LANGFUSE_*` retirées, copie locale du prompt). Le vrai SDK y est tout de même vérifié : ses spans restent en mémoire. Ces tests contrôlent une trace par couple dans la session du run, les appels au modèle reliés à la version du prompt, les recherches avec le texte lu par le modèle, une recherche refusée en avertissement, la version figée dans `run.json` et relue à la reprise, et le refus de reprendre un run dont la copie locale du prompt a changé.
- **Ajout** : les tests 15 à 17 sont aussi rejoués hors réseau avec un faux LLM (`test_0_hors_reseau.py`), avec ceux du garde-fou de coût et du découpage en deux temps utilisé par Argo.
- **Ajout** : une panne de la recherche web est simulée hors réseau (`test_0_hors_reseau.py`, sans attente entre les tentatives). Ces tests vérifient qu'aucun magasin n'est codé sans les résultats demandés :

  - `test_recherche_en_echec` : panne passagère, 3 tentatives puis couple abandonné, sans autre appel au modèle ; ligne en erreur, hors du cache, refaite à la reprise une fois Serper rétabli ;
  - `test_recherche_reessayee` : une recherche réussie à la deuxième tentative donne une ligne codée normalement, réutilisable avec `--cache` ;
  - `test_erreur_definitive` : erreur définitive (crédit épuisé, clé refusée, exception inattendue), une seule tentative, et la passe LLM s'arrête dès le premier couple ;
  - `test_arret_de_la_passe` : après plusieurs couples abandonnés d'affilée, plus aucun couple ne démarre et les lignes non lancées restent en attente, avec leur cause ; une requête vide est refusée sans appeler Serper, la recherche reste imposée, et le compte n'est pas remis à zéro ;
  - `test_panne_avec_plusieurs_demandes` : deux recherches demandées d'un coup, la seconde ne part pas si la première échoue ;
  - `test_statuts_serper` et `test_statuts_searxng` : chaque réponse du fournisseur (erreur réseau, délai dépassé, 5xx, 408, 429, page illisible, réponse d'erreur, aucun moteur SearXNG disponible, crédit épuisé, clé refusée, en-tête invalide) est classée en panne passagère ou en erreur définitive ;
  - `test_cache_sans_reponse_degradee` et `test_reprise_sans_reponse_degradee` : une réponse faite malgré une recherche en échec, écrite par une version antérieure, n'est reprise ni par `--cache` ni par `--resume` ;
  - `test_traces_recherche_indisponible` : la trace Langfuse du couple abandonné et sa recherche sont au niveau ERROR.
