"""
annotation : application web locale pour annoter à la main un fichier codé par run.py.

Pour chaque magasin, l'annotateur dit si le code posé par le pipeline est juste, faux ou douteux,
donne le code attendu et un commentaire. Lancement :

    uv run -m annotation.app [FICHIER] [--port 5000]

Voir annotation/app.py (serveur), annotation/donnees.py (lecture du fichier codé, explications),
annotation/stockage.py (annotations locales et exports), annotation/static/ (la page).
"""
