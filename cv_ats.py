"""
Génère un CV ATS sur mesure (format Word) pour chaque nouvelle offre prioritaire (junior ou VIE),
dans la langue de l'offre, à partir de ton CV de référence.

Nécessite :
  * ANTHROPIC_API_KEY : clé API Claude
  * CV_BASE : le texte de ton CV de référence (secret GitHub), ou un fichier cv_base.md local
Les CV ne sont jamais enregistrés dans le dépôt : ils partent en pièce jointe du mail.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import requests

ICI = Path(__file__).resolve().parent
DOSSIER = ICI / "cv_generes"

CONSIGNES = """Tu es un expert en recrutement pharma/biotech et en optimisation de CV pour les ATS.
À partir du CV DE RÉFÉRENCE du candidat et de l'OFFRE, rédige un CV d'une page adapté à cette offre.

RÈGLES ABSOLUES
1. Vérité : n'invente RIEN. Aucune expérience, compétence, outil, chiffre, date ou responsabilité absente du CV
   de référence. Tu peux sélectionner, réordonner, reformuler et reprendre le vocabulaire de l'offre UNIQUEMENT
   quand il décrit fidèlement ce qui figure dans le CV de référence. Ton honnête : montrer une vraie motivation à
   développer des compétences plutôt que surestimer l'expérience.
2. Langue : écris tout le CV dans la langue de l'offre si c'est le français ou l'anglais. Pour toute autre langue,
   écris en anglais.
3. Aucun tiret ni trait d'union, nulle part (pas de "-", "–", "—"). Écris "spin off", "Go / No Go", "cofondateur".
4. Appellations imposées :
   anglais : "Industrial Pharmacist (PharmD)", "Master of Engineering (MEng), Mines Saint Étienne",
             "MBA, Entrepreneurship track, IAE Saint Étienne"
   français : "Docteur en pharmacie, filière industrie", "Ingénieur civil des Mines, Mines Saint Étienne",
              "MBA, parcours Entrepreneuriat, IAE Saint Étienne"
5. ATS : titres de sections standards dans la langue du CV (Profil / Expérience professionnelle / Formation /
   Compétences / Langues, ou Summary / Professional Experience / Education / Skills / Languages), pas de tableau,
   phrases courtes à verbe d'action, mots clés de l'offre placés naturellement. Titre du CV proche de l'intitulé
   du poste sans mentir sur le niveau. 3 à 5 puces pour les expériences les plus pertinentes, 1 à 2 pour les autres.
   Environ 450 à 550 mots au total.
6. Contact : recopie exactement les coordonnées du CV de référence.

Réponds UNIQUEMENT avec un objet JSON valide, sans texte autour, au format :
{"langue": "fr" ou "en",
 "titre": "titre du CV",
 "contact": ["ligne 1", "ligne 2"],
 "profil": "3 phrases maximum",
 "experiences": [{"poste": "", "entreprise": "", "lieu": "", "dates": "", "puces": [""]}],
 "formation": [{"diplome": "", "etablissement": "", "dates": "", "details": ""}],
 "competences": [""],
 "langues": [""],
 "autres": [""],
 "mots_cles_couverts": [""],
 "mots_cles_absents": ["mots clés importants de l'offre absents du CV de référence"]}
"""

TITRES = {
    "fr": {"profil": "PROFIL", "exp": "EXPÉRIENCE PROFESSIONNELLE", "form": "FORMATION",
           "comp": "COMPÉTENCES", "lang": "LANGUES", "autres": "ENGAGEMENTS"},
    "en": {"profil": "SUMMARY", "exp": "PROFESSIONAL EXPERIENCE", "form": "EDUCATION",
           "comp": "SKILLS", "lang": "LANGUAGES", "autres": "ACTIVITIES"},
}


def sans_tirets(t: str, contact: bool = False) -> str:
    t = re.sub(r"[‐‑‒–—―]", " ", t or "")
    if not contact:
        t = re.sub(r"\s+-\s+", ", ", t)
        t = re.sub(r"(?<=\w)-(?=\w)", " ", t)
        t = t.replace("-", " ")
    return re.sub(r"[ \t]{2,}", " ", t).strip()


def cv_reference() -> str:
    texte = os.environ.get("CV_BASE", "").strip()
    if not texte and (ICI / "cv_base.md").exists():
        texte = (ICI / "cv_base.md").read_text(encoding="utf-8")
    return texte


def appeler_claude(cv_base: str, offre: dict) -> dict:
    r = requests.post("https://api.anthropic.com/v1/messages", timeout=180, json={
        "model": os.environ.get("CLAUDE_MODEL_CV", "claude-sonnet-5-5"),
        "max_tokens": 4000,
        "system": CONSIGNES,
        "messages": [{"role": "user", "content":
                      f"CV DE RÉFÉRENCE :\n{cv_base}\n\nOFFRE ({offre['entreprise']}, {offre.get('lieu', '')}) :\n"
                      f"Intitulé : {offre['titre']}\n\n{offre.get('texte', '')[:9000]}"}],
    }, headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
                "content-type": "application/json"})
    r.raise_for_status()
    brut = "".join(b.get("text", "") for b in r.json().get("content", []))
    return json.loads(re.search(r"\{.*\}", brut, re.S).group(0))


def construire_docx(cv: dict, chemin: Path):
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt

    langue = cv.get("langue", "en") if cv.get("langue") in TITRES else "en"
    T = TITRES[langue]
    doc = Document()
    for sec in doc.sections:
        sec.top_margin = sec.bottom_margin = Cm(1.6)
        sec.left_margin = sec.right_margin = Cm(1.9)
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(10.5)
    style.paragraph_format.space_after = Pt(2)

    def para(texte, gras=False, taille=None, centre=False, apres=2, italique=False):
        p = doc.add_paragraph()
        run = p.add_run(texte)
        run.bold, run.italic = gras, italique
        if taille:
            run.font.size = Pt(taille)
        if centre:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(apres)
        return p

    def section(titre):
        p = para(titre, gras=True, taille=11.5, apres=3)
        p.paragraph_format.space_before = Pt(8)

    def puce(texte):
        p = doc.add_paragraph(sans_tirets(texte), style="List Bullet")
        p.paragraph_format.space_after = Pt(1)

    para("Robin Bouttier", gras=True, taille=18, centre=True, apres=0)
    para(sans_tirets(cv.get("titre", "")), gras=True, taille=12, centre=True, apres=1)
    para("  |  ".join(sans_tirets(l, contact=True) for l in cv.get("contact", [])), taille=9.5, centre=True, apres=4)

    if cv.get("profil"):
        section(T["profil"])
        para(sans_tirets(cv["profil"]))
    if cv.get("experiences"):
        section(T["exp"])
        for e in cv["experiences"]:
            p = para(sans_tirets(e.get("poste", "")), gras=True, apres=0)
            p.paragraph_format.space_before = Pt(4)
            infos = ", ".join(sans_tirets(x) for x in [e.get("entreprise"), e.get("lieu")] if x)
            para(infos + (f"  |  {sans_tirets(e['dates'])}" if e.get("dates") else ""), italique=True, apres=1)
            for b in e.get("puces", []):
                puce(b)
    if cv.get("formation"):
        section(T["form"])
        for f in cv["formation"]:
            p = para(sans_tirets(f.get("diplome", "")), gras=True, apres=0)
            p.paragraph_format.space_before = Pt(3)
            para(", ".join(sans_tirets(x) for x in [f.get("etablissement"), f.get("dates")] if x), italique=True, apres=0)
            if f.get("details"):
                para(sans_tirets(f["details"]))
    if cv.get("competences"):
        section(T["comp"])
        para(", ".join(sans_tirets(c) for c in cv["competences"]))
    if cv.get("langues"):
        section(T["lang"])
        para(", ".join(sans_tirets(l) for l in cv["langues"]))
    if cv.get("autres"):
        section(T["autres"])
        for a in cv["autres"]:
            puce(a)
    doc.core_properties.author = "Robin Bouttier"
    doc.core_properties.title = sans_tirets(cv.get("titre", "CV"))
    doc.save(chemin)


def nom_fichier(offre: dict, langue: str) -> str:
    base = f"CV Robin Bouttier {offre['entreprise']} {offre['titre']}"
    base = re.sub(r"[^\w .]", " ", base, flags=re.UNICODE)
    base = re.sub(r"\s+", " ", base).strip()[:90]
    return f"{base} {langue.upper()}.docx"


def preparer(nouvelles: list, config: dict):
    reglages = config.get("cv", {})
    if reglages.get("actif", True) is False:
        return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return
    cv_base = cv_reference()
    if not cv_base:
        print("[CV] pas de CV de référence (secret CV_BASE) : génération ignorée")
        return
    DOSSIER.mkdir(exist_ok=True)
    cibles = [o for o in nouvelles if o.get("prioritaire") or reglages.get("toutes_les_offres")]
    for o in cibles[: int(reglages.get("max_par_passage", 5))]:
        try:
            cv = appeler_claude(cv_base, o)
            langue = cv.get("langue", "en")
            chemin = DOSSIER / nom_fichier(o, langue)
            construire_docx(cv, chemin)
            o["cv_fichier"] = str(chemin)
            o["cv_langue"] = "français" if langue == "fr" else "anglais"
            o["cv_absents"] = [sans_tirets(m) for m in cv.get("mots_cles_absents", [])][:12]
            print(f"[CV] prêt : {chemin.name}")
        except Exception as e:
            print(f"[CV] échec pour {o['entreprise']} : {o['titre']} ({e})")
