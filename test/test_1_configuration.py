"""Configuration : identifiants et .env (aucun appel réseau)."""

import os
import subprocess

import pytest

from common.paths import ROOT


def verifier_presentes(*noms: str) -> None:
    manquantes = [n for n in noms if not os.getenv(n, "").strip()]
    if manquantes:
        ou = "dans le .env (modèle : .env.example)" if (ROOT / ".env").exists() else "dans l'environnement, et il n'y a pas de fichier .env (cp .env.example .env)"
        pytest.fail(f"absente(s) ou vide(s) {ou} : {', '.join(manquantes)}", pytrace=False)


def test_01_identifiants_llm_lab():
    verifier_presentes("LLM_LAB_API_KEY", "LLM_LAB_MODEL")


def test_01_identifiants_serper():
    verifier_presentes("SERPER_API_KEY")


def test_01_identifiants_langfuse():
    # prompt versionné (lu par défaut par run.py) et traces : voir llm/prompt.py et llm/tracage.py
    verifier_presentes("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")


def test_01_identifiants_s3():
    # AWS_SESSION_TOKEN n'est pas exigé : il est vide avec un compte de service. Le test 3 vérifie l'accès,
    # et son message d'échec signale un jeton vide.
    verifier_presentes("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ENDPOINT_URL")


def test_02_env_hors_de_git():
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)

    suivi = git("ls-files", "--", ".env")
    assert suivi.returncode == 0, f"git ne répond pas : {suivi.stderr}"
    assert suivi.stdout == "", ".env est suivi par git : git rm --cached .env, puis changer les clés"
    assert git("check-ignore", "-q", ".env").returncode == 0, ".env n'est pas dans .gitignore"
