#!/usr/bin/env python3
"""
Veille offres d'emploi : détecte les nouvelles offres publiées sur les sites carrières
des entreprises (Workday, Greenhouse, Lever, SmartRecruiters, Ashby, ou simple page HTML),
filtre sur des mots clés, et envoie une notification (téléphone via ntfy, et/ou mail).

Usage :
    python veille.py                 # exécution normale
    python veille.py --verifier      # teste chaque source sans rien enregistrer ni notifier
    python veille.py --sans-notif    # met à jour l'état sans envoyer de notification
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import smtplib
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse, quote

import requests
import yaml
from bs4 import BeautifulSoup

ICI = Path(__file__).resolve().parent
FICHIER_CONFIG = ICI / "config.yaml"
FICHIER_ETAT = ICI / "etat_offres.json"
FICHIER_RAPPORT = ICI / "dernieres_offres.md"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TIMEOUT = 30
JOURS_CONSERVATION = 240  # on oublie les offres vues il y a plus de 8 mois


# ----------------------------------------------------------------------------
# Outils texte
# ----------------------------------------------------------------------------
def sans_accents(texte: str) -> str:
    texte = unicodedata.normalize("NFKD", texte or "")
    return "".join(c for c in texte if not unicodedata.combining(c))


def nettoyer(texte: str) -> str:
    return re.sub(r"\s+", " ", (texte or "")).strip()


def compiler_motif(terme: str) -> re.Pattern:
    """Un terme écrit en MAJUSCULES (ex. VIE, S&E) est cherché en respectant la casse,
    les autres sans tenir compte de la casse ni des accents. Recherche sur mot entier."""
    sensible = terme.isupper()
    t = sans_accents(terme)
    motif = r"(?<![\w])" + re.escape(t).replace(r"\ ", r"[\s\-_/]+") + r"(?![\w])"
    return re.compile(motif, 0 if sensible else re.IGNORECASE)


class Filtre:
    def __init__(self, inclure, exclure, lieux):
        self.inclure = [compiler_motif(t) for t in (inclure or [])]
        self.exclure = [compiler_motif(t) for t in (exclure or [])]
        self.lieux = [compiler_motif(t) for t in (lieux or [])]

    def accepte(self, offre: dict) -> bool:
        # écriture inclusive : "Chargé.e", "Chargé(e)", "Chargé·e" => "Chargé"
        titre = re.sub(r"(?:\(e\)|\(ne\)|[.·]e|[.·]ne)(?![\w])", "", sans_accents(offre.get("titre", "")))
        lieu = sans_accents(offre.get("lieu", ""))
        if self.inclure and not any(m.search(titre) for m in self.inclure):
            return False
        if any(m.search(titre) for m in self.exclure):
            return False
        if self.lieux and lieu and not any(m.search(lieu) or m.search(titre) for m in self.lieux):
            # lieu connu mais hors zone ; si le lieu est inconnu ou vague on garde l'offre
            if not re.search(r"\d+\s+(locations|sites|lieux)", lieu, re.IGNORECASE):
                return False
        return True


# ----------------------------------------------------------------------------
# Connecteurs
# ----------------------------------------------------------------------------
session = requests.Session()
session.headers.update({"User-Agent": UA, "Accept-Language": "en,fr;q=0.8"})


def offre(id_, titre, url, lieu="", date=""):
    return {"id": str(id_), "titre": nettoyer(titre), "url": url, "lieu": nettoyer(lieu), "date": nettoyer(date)}


def source_workday(src, recherches):
    """URL attendue : https://<tenant>.wdN.myworkdayjobs.com/[langue/]<site>"""
    u = urlparse(src["url"].rstrip("/"))
    morceaux = [m for m in u.path.split("/") if m]
    if not morceaux:
        raise ValueError("URL Workday incomplète (il manque le nom du site après le domaine)")
    site = morceaux[-1]
    tenant = u.netloc.split(".")[0]
    api = f"{u.scheme}://{u.netloc}/wday/cxs/{tenant}/{site}/jobs"
    base = f"{u.scheme}://{u.netloc}/{'/'.join(morceaux)}"
    pages = int(src.get("pages", 1))
    resultats = {}
    for terme in recherches or [""]:
        for p in range(pages):
            corps = {"appliedFacets": {}, "limit": 20, "offset": p * 20, "searchText": terme}
            r = session.post(api, json=corps, timeout=TIMEOUT,
                             headers={"Accept": "application/json", "Content-Type": "application/json"})
            r.raise_for_status()
            data = r.json()
            postes = data.get("jobPostings", []) or []
            for j in postes:
                chemin = j.get("externalPath", "")
                if not chemin:
                    continue
                o = offre(chemin, j.get("title", ""), base + chemin,
                          j.get("locationsText", ""), j.get("postedOn", ""))
                o["api_detail"] = f"{u.scheme}://{u.netloc}/wday/cxs/{tenant}/{site}{chemin}"
                resultats[chemin] = o
            if len(postes) < 20 or (p + 1) * 20 >= int(data.get("total", 0) or 0):
                break
            time.sleep(2)
        time.sleep(2)
    return list(resultats.values())


def source_greenhouse(src, recherches):
    jeton = src["entreprise"]
    r = session.get(f"https://boards-api.greenhouse.io/v1/boards/{jeton}/jobs", timeout=TIMEOUT)
    r.raise_for_status()
    return [offre(j["id"], j.get("title", ""), j.get("absolute_url", ""),
                  (j.get("location") or {}).get("name", ""), j.get("updated_at", "")[:10])
            for j in r.json().get("jobs", [])]


def source_lever(src, recherches):
    nom = src["entreprise"]
    domaine = "api.eu.lever.co" if src.get("europe") else "api.lever.co"
    r = session.get(f"https://{domaine}/v0/postings/{nom}?mode=json", timeout=TIMEOUT)
    r.raise_for_status()
    return [offre(j["id"], j.get("text", ""), j.get("hostedUrl", ""),
                  (j.get("categories") or {}).get("location", ""))
            for j in r.json()]


def source_smartrecruiters(src, recherches):
    nom = src["entreprise"]
    resultats = {}
    for terme in recherches or [""]:
        r = session.get(f"https://api.smartrecruiters.com/v1/companies/{nom}/postings",
                        params={"q": terme, "limit": 100}, timeout=TIMEOUT)
        r.raise_for_status()
        for j in r.json().get("content", []):
            loc = j.get("location") or {}
            lieu = ", ".join(x for x in [loc.get("city"), loc.get("country")] if x)
            resultats[j["id"]] = offre(j["id"], j.get("name", ""),
                                       f"https://jobs.smartrecruiters.com/{nom}/{j['id']}",
                                       lieu, (j.get("releasedDate") or "")[:10])
    return list(resultats.values())


def source_workable(src, recherches):
    """Sites carrières Workable (apply.workable.com/<entreprise>)."""
    nom = src["entreprise"]
    r = session.get(f"https://apply.workable.com/api/v1/widget/accounts/{nom}", timeout=TIMEOUT)
    r.raise_for_status()
    resultats = []
    for j in r.json().get("jobs", []):
        lieu = ", ".join(x for x in [j.get("city"), j.get("country")] if x)
        url = j.get("url") or f"https://apply.workable.com/{nom}/j/{j.get('shortcode', '')}/"
        resultats.append(offre(j.get("shortcode") or url, j.get("title", ""), url, lieu,
                               (j.get("published_on") or "")[:10]))
    return resultats


def source_recruitee(src, recherches):
    """Sites carrières Recruitee (<entreprise>.recruitee.com)."""
    nom = src["entreprise"]
    r = session.get(f"https://{nom}.recruitee.com/api/offers/", timeout=TIMEOUT)
    r.raise_for_status()
    return [offre(j["id"], j.get("title", ""), j.get("careers_url", ""),
                  j.get("location") or ", ".join(x for x in [j.get("city"), j.get("country")] if x),
                  (j.get("published_at") or "")[:10])
            for j in r.json().get("offers", [])]


def source_businessfrance(src, recherches):
    """Offres VIE et VIA de Business France (mon-vie-via.businessfrance.fr).
    Le site lit une interface non documentée : on prend les offres les plus récentes,
    puis on garde celles du secteur santé (pharma, biotech, dispositifs, diagnostic)."""
    api = "https://civiweb-api-prd.azurewebsites.net/api/Offers/search"
    vides = {"activitySectorId": [], "missionsTypesIds": [], "missionsDurations": [],
             "gerographicZones": [], "countriesIds": [], "studiesLevelId": [], "companiesSizes": [],
             "specializationsIds": [], "entreprisesIds": [0], "missionStartDate": None, "query": None}
    resultats = {}
    for skip in range(0, int(src.get("max_offres", 300)), 100):
        corps = {"limit": 100, "skip": skip, "latest": ["true"], **vides}
        r = session.post(api, json=corps, timeout=TIMEOUT,
                         headers={"Accept": "application/json", "Content-Type": "application/json"})
        if r.status_code >= 400 and skip == 0:   # schéma changé : requête minimale
            r = session.post(api, json={"limit": 100, "skip": 0}, timeout=TIMEOUT)
        r.raise_for_status()
        lot = r.json().get("result") or []
        for j in lot:
            entreprise = j.get("organizationName") or ""
            texte = " ".join(str(j.get(k) or "") for k in (
                "missionDescription", "missionProfile", "organizationPresentation", "activitySectorN1",
                "activitySectorN2", "activitySectorN3"))
            if src.get("exige_secteur", True) and not SECTEUR_SANTE.search(
                    sans_accents(f"{j.get('missionTitle', '')} {entreprise} {texte}")):
                continue
            lieu = ", ".join(x for x in [j.get("cityName"), j.get("countryName")] if x)
            titre = f"{j.get('missionType') or 'VIE'} {entreprise} : {j.get('missionTitle', '')}"
            o = offre(j["id"], titre, f"https://mon-vie-via.businessfrance.fr/offres/{j['id']}", lieu,
                      (j.get("creationDate") or j.get("startBroadcastDate") or "")[:10])
            o["vie_force"] = True
            if texte.strip():
                o["texte_direct"] = BeautifulSoup(texte, "html.parser").get_text(" ")
            resultats[o["id"]] = o
        if len(lot) < 100:
            break
    return list(resultats.values())


def source_ashby(src, recherches):
    nom = src["entreprise"]
    r = session.get(f"https://api.ashbyhq.com/posting-api/job-board/{nom}", timeout=TIMEOUT)
    r.raise_for_status()
    return [offre(j["id"], j.get("title", ""), j.get("jobUrl", ""), j.get("location", ""),
                  (j.get("publishedAt") or "")[:10])
            for j in r.json().get("jobs", [])]


def url_canonique(url: str) -> str:
    u = urlparse(url)
    return urlunparse((u.scheme, u.netloc, u.path.rstrip("/"), "", "", ""))


def source_page(src, recherches):
    """Page HTML classique : on récupère tous les liens dont l'adresse correspond à
    `motif_lien`. Si l'URL contient {q}, la page est chargée une fois par terme de recherche."""
    motif = re.compile(src.get("motif_lien", r"/jobs?/"))
    urls = [src["url"]]
    if "{q}" in src["url"]:
        urls = [u.replace("{q}", quote(t)) for u in urls for t in (recherches or [""])]
    if "{page}" in src["url"]:
        urls = [u.replace("{page}", str(n)) for u in urls for n in range(1, int(src.get("pages", 3)) + 1)]
    resultats = {}
    for page_url in urls:
        r = session.get(page_url, timeout=TIMEOUT)
        r.raise_for_status()
        soupe = BeautifulSoup(r.text, "html.parser")
        for a in soupe.find_all("a", href=True):
            lien = urljoin(page_url, a["href"])
            if not motif.search(lien):
                continue
            titre = nettoyer(a.get_text(" ")) or a.get("title", "") or a.get("aria-label", "")
            lieu = ""
            m = re.search(r"\s(Location|Lieu|Category|Catégorie|Posted on|Publiée? le)\s*:?\s", titre)
            if m:
                reste = titre[m.start():]
                titre = titre[:m.start()]
                lm = re.search(r"(?:Location|Lieu)\s*:\s*(.*?)(?:\s(?:Category|Catégorie)\s*:|$)", reste)
                lieu = lm.group(1) if lm else ""
            if not titre or len(titre) < 4:
                continue
            cle = url_canonique(lien) if src.get("ignorer_parametres", True) else lien
            if cle not in resultats or len(titre) > len(resultats[cle]["titre"]):
                resultats[cle] = offre(cle, titre[:200], lien, lieu)
        time.sleep(0.5)
    return list(resultats.values())


def lire_rss(url):
    r = session.get(url, timeout=TIMEOUT)
    r.raise_for_status()
    racine = ET.fromstring(r.content)
    items = racine.iter("item")
    resultats = []
    for it in items:
        titre = (it.findtext("title") or "").strip()
        lien = (it.findtext("link") or "").strip()
        guid = (it.findtext("guid") or lien).strip()
        desc = BeautifulSoup(it.findtext("description") or "", "html.parser").get_text(" ")
        if titre and lien:
            resultats.append(offre(guid, titre, lien, desc[:120], it.findtext("pubDate") or ""))
    return resultats


def source_rss(src, recherches):
    """Flux RSS. Si l'URL contient {q}, un flux est lu par terme de recherche."""
    if "{q}" not in src["url"]:
        return lire_rss(src["url"])
    resultats = {}
    for terme in src.get("recherches", recherches):
        for o in lire_rss(src["url"].replace("{q}", quote(terme))):
            resultats[o["id"]] = o
        time.sleep(1)
    return list(resultats.values())


def source_talentsoft(src, recherches):
    """Sites carrières Talentsoft (CEA, Pasteur, Curie, Gustave Roussy…).
    `url` = racine du site, ex. https://www.emploi.cea.fr . On lit le flux RSS de toutes les offres,
    et à défaut les premières pages de la liste."""
    base = src["url"].rstrip("/")
    lcid = src.get("lcid", 1036)
    try:
        offres_rss = lire_rss(f"{base}/handlers/offerRss.ashx?LCID={lcid}")
        if offres_rss:
            return offres_rss
    except Exception as e:
        print(f"  [{src.get('nom')}] RSS indisponible ({e}), lecture de la liste")
    liste = src.get("liste", "offre-de-emploi/liste-toutes-offres.aspx" if lcid == 1036 else "job/list-of-all-jobs.aspx")
    return source_page({**src, "url": f"{base}/{liste}?page={{page}}&LCID={lcid}",
                        "motif_lien": src.get("motif_lien", r"/(offre-de-emploi/emploi|job/job)-.*_\d+\.aspx")}, recherches)



# ----------------------------------------------------------------------------
# Évaluation du niveau d'expérience (lecture de la description de chaque nouvelle offre)
# ----------------------------------------------------------------------------
NB = r"(\d{1,2})"
MOTIFS_ANNEES = [
    # "3+ years of experience", "3 to 5 years of relevant experience", "minimum 2 years' experience"
    re.compile(NB + r"\s*(?:\+|or more|plus)?\s*(?:(?:-|to|a|–|/)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)'?s?\s+(?:of\s+)?(?:\w+\s+){0,4}?experience", re.I),
    # "experience of 3 years", "experience: 2+ years"
    re.compile(r"experience\s*(?:of|:)?\s*(?:at least|minimum|min\.?)?\s*" + NB + r"\s*(?:(?:-|to|–)\s*\d{1,2}\s*)?\+?\s*(?:years?|yrs?)", re.I),
    # "3 ans d'expérience", "2 à 4 ans d'expérience", "minimum 5 années d'expérience"
    re.compile(NB + r"\s*(?:(?:a|-|–|/)\s*\d{1,2}\s*)?(?:ans|annees)\s+(?:minimum\s+)?(?:d['’ ]\s*)?(?:\w+\s+){0,3}?experience", re.I),
    # "expérience de 3 ans", "expérience d'au moins 2 ans", "expérience minimum de 4 ans"
    re.compile(r"experience\s+(?:\w+\s+){0,3}?(?:de|d['’]au moins|d['’]environ|minimum de|d['’]un minimum de|:)?\s*" + NB + r"\s*(?:(?:a|-|–)\s*\d{1,2}\s*)?(?:ans|annees)", re.I),
]
MOTIFS_JUNIOR = re.compile(
    r"jeunes? diplome|debutant|premiere experience|entry[\s\-]?level|new grad|recent graduate|"
    r"graduate programme|graduate program|no (?:prior )?experience (?:is )?required|0\s*(?:-|to|a)\s*[12]\s*(?:years?|ans)|"
    r"less than (?:2|two) years|moins de (?:2|deux) ans|junior", re.I)
MOTIFS_GRADUATE = re.compile(
    r"graduate|trainee|traineeship|rotational|early (?:talent|career)|future leaders|leadership development|"
    r"jeunes? diplome|programme? graduate", re.I)
MOTIFS_VIE = re.compile(r"\bV\.?I\.?E\b|volontariat international|volontaire international", 0)


def texte_offre(o):
    """Récupère le texte complet de l'offre (API Workday si disponible, sinon la page)."""
    if o.get("texte_direct"):
        return o["texte_direct"]
    if o.get("api_detail"):
        r = session.get(o["api_detail"], timeout=TIMEOUT, headers={"Accept": "application/json"})
        r.raise_for_status()
        info = r.json().get("jobPostingInfo", {})
        return BeautifulSoup(info.get("jobDescription", ""), "html.parser").get_text(" ")
    r = session.get(o["url"], timeout=TIMEOUT)
    r.raise_for_status()
    soupe = BeautifulSoup(r.text, "html.parser")
    # 1) données structurées JobPosting (présentes sur beaucoup de sites carrières)
    for bloc in soupe.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(bloc.string or "")
        except ValueError:
            continue
        for d in (data if isinstance(data, list) else [data]):
            if isinstance(d, dict) and d.get("description"):
                return BeautifulSoup(d["description"], "html.parser").get_text(" ")
    for t in soupe(["script", "style", "nav", "header", "footer"]):
        t.decompose()
    texte = soupe.get_text(" ")
    # 2) page rendue en JavaScript : description cachée dans le JSON de la page
    if len(nettoyer(texte)) < 800:
        for m in re.finditer(r'"description"\s*:\s*"((?:\\.|[^"\\])*)"', r.text):
            try:
                desc = json.loads('"' + m.group(1) + '"')
            except ValueError:
                continue
            if len(desc) > 300:
                return BeautifulSoup(desc, "html.parser").get_text(" ")
    return texte


NOMBRES_EN_LETTRES = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15,
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "sept": 7, "huit": 8,
    "neuf": 9, "dix": 10, "douze": 12, "quinze": 15,
}
_MOTIF_LETTRES = re.compile(r"(?<![\w])(" + "|".join(NOMBRES_EN_LETTRES) + r")(?![\w])", re.I)


def chiffres(texte):
    """« five plus years », « cinq ans », « five (5) years » deviennent « 5 plus years », « 5 ans », « 5 years »."""
    t = _MOTIF_LETTRES.sub(lambda m: str(NOMBRES_EN_LETTRES[m.group(1).lower()]), texte)
    return re.sub(r"(\d{1,2})\s*\(\s*\d{1,2}\s*\+?\s*\)", r"\1", t)


def evaluer_regles(titre, texte):
    t = chiffres(sans_accents(texte))
    bornes = []
    for m in MOTIFS_ANNEES:
        for x in m.finditer(t):
            n = int(x.group(1))
            if 0 <= n <= 15:
                bornes.append(n)
    vie = bool(MOTIFS_VIE.search(titre) or MOTIFS_VIE.search(texte[:3000]) or
               re.search(r"volontariat international", t, re.I))
    if bornes:
        annees = max(bornes)  # l'exigence principale est en général la plus élevée
        niveau = "junior" if annees <= 2 else ("confirme" if annees <= 4 else "senior")
        return {"niveau": niveau, "annees_min": annees, "vie": vie,
                "raison": f"{annees} an(s) d'expérience demandé(s)"}
    if MOTIFS_JUNIOR.search(sans_accents(titre)) or MOTIFS_JUNIOR.search(t):
        return {"niveau": "junior", "annees_min": None, "vie": vie, "raison": "profil débutant mentionné"}
    return {"niveau": "inconnu", "annees_min": None, "vie": vie, "raison": "expérience non précisée"}


def evaluer_claude(titre, texte):
    """Évaluation par Claude si une clé API est fournie (secret ANTHROPIC_API_KEY)."""
    cle = os.environ.get("ANTHROPIC_API_KEY")
    if not cle:
        return None
    consigne = (
        "Tu évalues une offre d'emploi pour un jeune diplômé (pharmacien et ingénieur, environ 1 an "
        "d'expérience en stages). Réponds UNIQUEMENT en JSON : "
        '{"niveau": "junior"|"confirme"|"senior"|"inconnu", "annees_min": nombre ou null, '
        '"vie": true|false, "raison": "phrase courte en français"}. '
        "junior = 0 à 2 ans d'expérience exigés ou profil débutant accepté ; confirme = 3 ou 4 ans ; "
        "senior = 5 ans ou plus ou poste de management. vie = Volontariat International en Entreprise.\n\n"
        f"TITRE : {titre}\n\nDESCRIPTION :\n{nettoyer(texte)[:7000]}"
    )
    r = session.post("https://api.anthropic.com/v1/messages", timeout=60, json={
        "model": os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5"),
        "max_tokens": 200,
        "messages": [{"role": "user", "content": consigne}],
    }, headers={"x-api-key": cle, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    r.raise_for_status()
    brut = "".join(b.get("text", "") for b in r.json().get("content", []))
    return json.loads(re.search(r"\{.*\}", brut, re.S).group(0))


# ----------------------------------------------------------------------------
# Sponsoring de visa : on écarte les offres hors UE qui refusent de sponsoriser (sauf VIE)
# ----------------------------------------------------------------------------
REFUS_SPONSOR = re.compile(
    r"(will not|cannot|can ?not|unable to|does not|do not|not able to|won'?t|is not able to)\s+(?:\w+\s+){0,6}?sponsor"
    r"|(?:must|need to|required to)\s+(?:already\s+)?be\s+(?:legally\s+)?authori[sz]ed\s+to\s+work\s+in\s+the\s+(?:united states|u\.?s\.?a?\b)"
    r"|sponsorship\s+(?:is\s+)?(?:not|will not be|cannot be)\s+(?:available|provided|offered|considered)"
    r"|no\s+(?:visa\s+|immigration\s+)?sponsorship"
    r"|without\s+(?:the\s+need\s+for\s+)?(?:current\s+or\s+future\s+|any\s+)?(?:visa\s+|employer\s+|immigration\s+)?sponsorship"
    r"|not\s+eligible\s+for\s+(?:visa\s+)?sponsorship"
    r"|(?:must|need to|required to)\s+(?:already\s+)?have\s+(?:the\s+|an?\s+)?(?:existing\s+|full\s+)?right to work in the (?:uk|united kingdom)"
    r"|pas de (?:sponsoring|parrainage)|aucun (?:sponsoring|parrainage)|sans (?:sponsoring|parrainage)", re.I)
SPONSOR_OK = re.compile(r"(?:visa\s+)?sponsorship\s+(?:is\s+)?(?:available|offered|provided)|will sponsor|able to sponsor", re.I)
ZONE_LIBRE = re.compile(
    r"\b(France|Paris|Lyon|Lille|Saclay|Suresnes|Switzerland|Suisse|Schweiz|Basel|Bale|Geneva|Geneve|Zurich|Lausanne|"
    r"Belgium|Belgique|Brussels|Bruxelles|Braine|Germany|Deutschland|Allemagne|Munich|Berlin|Darmstadt|Ingelheim|"
    r"Netherlands|Pays Bas|Amsterdam|Leiden|Ireland|Irlande|Dublin|Cork|Spain|Espagne|Madrid|Barcelona|Italy|Italie|Rome|Roma|Milan|"
    r"Sweden|Suede|Gothenburg|Goteborg|Stockholm|Denmark|Danemark|Copenhagen|Soborg|Austria|Autriche|Vienna|Kundl|Schaftenau|"
    r"Portugal|Lisbon|Poland|Pologne|Warsaw|Luxembourg|Norway|Norvege|Oslo|Finland|Helsinki|Europe|EU|EMEA)\b", re.I)
ZONE_VISA = re.compile(
    r"\b(USA|United States|U\.S\.|US|Canada|Montreal|Toronto|Boston|Cambridge, MA|Massachusetts|New Jersey|NJ|New York|California|"
    r"San Francisco|San Diego|Illinois|Chicago|Texas|North Carolina|Pennsylvania|Connecticut|Indianapolis|Seattle|"
    r"United Kingdom|UK|England|London|Macclesfield|Stevenage|Japan|China|Singapore|Australia|Dubai|UAE)\b")


# Postes réservés aux citoyens ou résidents permanents d'un pays (contrôles à l'export, habilitations…)
CITOYENNETE = re.compile(
    r"(?:u\.?s\.?|united states|american|canadian|canada|uk|british|australian)\s+(?:citizen|citizenship|national|person)s?\b"
    r"|(?:legal|lawful)\s+permanent\s+resident|permanent residen(?:t|cy)\s+(?:status\s+)?(?:is\s+)?required"
    r"|green card|security clearance|\bITAR\b|\bEAR\s+(?:regulations|restrictions)", re.I)


def verdict_sponsor(o, texte):
    """Renvoie 'refus', 'ok' ou None."""
    t = sans_accents(texte or "")
    if REFUS_SPONSOR.search(t):
        lieu = sans_accents(o.get("lieu", "") + " " + o.get("titre", ""))
        if ZONE_LIBRE.search(lieu) and not ZONE_VISA.search(lieu):
            return None  # poste en UE ou en Suisse : un citoyen français n'a pas besoin de visa
        return "refus"
    if SPONSOR_OK.search(t):
        return "ok"
    return None


def evaluer_offre(o):
    try:
        texte = texte_offre(o)
    except Exception as e:
        texte = ""
        print(f"  [détail] {o['titre']} : page illisible ({e})")
    res = None
    if texte:
        try:
            res = evaluer_claude(o["titre"], texte)
        except Exception as e:
            print(f"  [claude] échec, règles utilisées : {e}")
    res = res or evaluer_regles(o["titre"], texte)
    out = {**o, **{k: res.get(k) for k in ("niveau", "annees_min", "vie", "raison")}}
    if o.get("vie_force"):
        out["vie"] = True
    out.pop("texte_direct", None)
    out["sponsor"] = verdict_sponsor(o, texte)
    out["citoyennete"] = bool(CITOYENNETE.search(sans_accents(texte or "")))
    out["texte"] = nettoyer(texte)[:9000]
    return out


def source_phenom(src, recherches):
    """Sites carrières Phenom (Roche, UCB, Merck KGaA, Abbott…).
    `url` = racine avec langue, ex. https://careers.roche.com/global/en .
    Les offres sont lues dans les données JSON intégrées à la page de résultats."""
    base = src["url"].rstrip("/")
    resultats = {}
    for terme in recherches or [""]:
        r = session.get(f"{base}/search-results", params={"keywords": terme}, timeout=TIMEOUT)
        r.raise_for_status()
        i = r.text.find("phApp.ddo")
        jobs = []
        if i >= 0:
            debut = r.text.find("{", i)
            try:
                ddo, _ = json.JSONDecoder().raw_decode(r.text[debut:])
                jobs = (((ddo.get("eagerLoadRefineSearch") or {}).get("data") or {}).get("jobs")) or []
            except ValueError:
                jobs = []
        for j in jobs:
            jid = j.get("jobId") or j.get("jobSeqNo")
            if not jid:
                continue
            lieu = j.get("location") or ", ".join(x for x in [j.get("city"), j.get("country")] if x)
            resultats[jid] = offre(jid, j.get("title", ""), f"{base}/job/{jid}", lieu, (j.get("postedDate") or "")[:10])
        if not jobs:  # repli : liens présents dans la page
            for o in source_page({**src, "url": r.url, "motif_lien": src.get("motif_lien", r"/job/")}, None):
                resultats.setdefault(o["id"], o)
        time.sleep(0.5)
    return list(resultats.values())


# ----------------------------------------------------------------------------
# Recherches générales (agrégateurs officiels) : petites structures, biotechs
# ----------------------------------------------------------------------------
SECTEUR_SANTE = re.compile(
    r"biotech|pharma|therapeut|th[eé]rap|drug|m[eé]dicament|life science|sciences de la vie|biolog|clinical|clinique|"
    r"oncolog|vaccin|diagnostic|medtech|medical device|dispositif m[eé]dical|antibod|anticorps|gene therap|cell therap|"
    r"healthcare|health care|sant[eé]|biopharm|molecul|genomi|immun|neuro|rare disease", re.I)


def source_adzuna(src, recherches):
    """API officielle Adzuna (agrégateur de nombreux sites d'emploi européens).
    Secrets ADZUNA_APP_ID et ADZUNA_APP_KEY. Offre gratuite limitée (environ 2 500 appels par mois) :
    garder un intervalle de plusieurs heures."""
    app_id, app_key = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        raise RuntimeError("secrets ADZUNA_APP_ID et ADZUNA_APP_KEY manquants")
    resultats = {}
    for pays in src.get("pays", ["fr"]):
        for req in src.get("requetes", []):
            params = {"app_id": app_id, "app_key": app_key, "results_per_page": 50, "sort_by": "date",
                      "max_days_old": src.get("jours", 3), "content-type": "application/json", **req}
            r = session.get(f"https://api.adzuna.com/v1/api/jobs/{pays}/search/1", params=params, timeout=TIMEOUT)
            r.raise_for_status()
            for j in r.json().get("results", []):
                titre = BeautifulSoup(j.get("title", ""), "html.parser").get_text(" ")
                societe = (j.get("company") or {}).get("display_name", "")
                desc = BeautifulSoup(j.get("description", ""), "html.parser").get_text(" ")
                if src.get("exige_secteur", True) and not SECTEUR_SANTE.search(f"{titre} {societe} {desc}"):
                    continue
                o = offre(j["id"], titre, j.get("redirect_url", ""), (j.get("location") or {}).get("display_name", ""),
                          (j.get("created") or "")[:10])
                o["societe"] = societe
                resultats[o["id"]] = o
            time.sleep(2.5)
    return list(resultats.values())


def source_francetravail(src, recherches):
    """API officielle France Travail (offres France entière, dont APEC et partenaires).
    Secrets FT_CLIENT_ID et FT_CLIENT_SECRET (inscription gratuite sur francetravail.io)."""
    cid, secret = os.environ.get("FT_CLIENT_ID"), os.environ.get("FT_CLIENT_SECRET")
    if not (cid and secret):
        raise RuntimeError("secrets FT_CLIENT_ID et FT_CLIENT_SECRET manquants")
    jeton = None
    for portee in ("api_offresdemploiv2 o2dsoffre", "api_offresdemploiv2"):
        r = session.post("https://entreprise.francetravail.fr/connexion/oauth2/access_token",
                         params={"realm": "/partenaire"}, timeout=TIMEOUT,
                         data={"grant_type": "client_credentials", "client_id": cid,
                               "client_secret": secret, "scope": portee})
        if r.ok:
            jeton = r.json().get("access_token")
            break
    if not jeton:
        r.raise_for_status()
    resultats = {}
    for terme in src.get("recherches", recherches) or [""]:
        params = {"motsCles": terme, "publieeDepuis": src.get("jours", 3), "range": "0-149", "sort": 1}
        if src.get("secteurs"):
            params["secteurActivite"] = ",".join(str(x) for x in src["secteurs"])
        r = session.get("https://api.francetravail.io/partenaire/offresdemploi/v2/offres/search",
                        params=params, timeout=TIMEOUT, headers={"Authorization": f"Bearer {jeton}"})
        if r.status_code == 204:  # aucune offre
            continue
        r.raise_for_status()
        for j in r.json().get("resultats", []):
            url = ((j.get("origineOffre") or {}).get("urlOrigine")
                   or f"https://candidat.francetravail.fr/offres/recherche/detail/{j['id']}")
            o = offre(j["id"], j.get("intitule", ""), url, (j.get("lieuTravail") or {}).get("libelle", ""),
                      (j.get("dateCreation") or "")[:10])
            o["societe"] = (j.get("entreprise") or {}).get("nom", "")
            resultats[o["id"]] = o
        time.sleep(0.3)
    return list(resultats.values())


CONNECTEURS = {
    "adzuna": source_adzuna,
    "francetravail": source_francetravail,
    "phenom": source_phenom,
    "rss": source_rss,
    "talentsoft": source_talentsoft,
    "workday": source_workday,
    "greenhouse": source_greenhouse,
    "lever": source_lever,
    "smartrecruiters": source_smartrecruiters,
    "ashby": source_ashby,
    "workable": source_workable,
    "recruitee": source_recruitee,
    "businessfrance": source_businessfrance,
    "page": source_page,
}


# ----------------------------------------------------------------------------
# Notifications
# ----------------------------------------------------------------------------
def notifier_ntfy(nouvelles, config):
    """Les offres prioritaires (VIE, junior, graduate…) partent une par une en alerte urgente.
    Les autres partent une par une si elles sont peu nombreuses, sinon en un résumé."""
    sujet = os.environ.get("NTFY_TOPIC") or config.get("notifications", {}).get("ntfy_topic")
    if not sujet:
        return
    serveur = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    prio = [o for o in nouvelles if o.get("prioritaire")]
    autres = [o for o in nouvelles if not o.get("prioritaire")]
    if config.get("notifications", {}).get("seulement_prioritaires"):
        autres = []

    def unitaire(o, urgent):
        return {
            "topic": sujet,
            "title": (("🚨 " if urgent else "") + f"{o['entreprise']} : {o['titre']}")[:250],
            "message": " | ".join(x for x in [("VIE" if o.get("vie") else None), o.get("raison"),
                                               ("visa sponsorisé" if o.get("sponsor") == "ok" else None),
                                               ("CV prêt dans ta boîte mail" if o.get("cv_fichier") else None),
                                               o.get("lieu", "")[:60], o.get("date")] if x) or "Nouvelle offre",
            "click": o["url"],
            "priority": 5 if urgent else 3,
            "tags": ["rotating_light" if urgent else "briefcase"],
        }

    messages = [unitaire(o, True) for o in prio]
    if len(autres) <= 5:
        messages += [unitaire(o, False) for o in autres]
    else:
        lignes = [f"{o['entreprise']} : {o['titre']}" for o in autres[:25]]
        if len(autres) > 25:
            lignes.append(f"et {len(autres) - 25} autres")
        messages.append({
            "topic": sujet,
            "title": f"{len(autres)} nouvelles offres",
            "message": "\n".join(lignes),
            "click": config.get("notifications", {}).get("lien_rapport", ""),
            "priority": 3,
            "tags": ["briefcase"],
        })
    for m in messages:
        if not m.get("click"):
            m.pop("click", None)
        try:
            session.post(serveur, data=json.dumps(m).encode("utf-8"), timeout=TIMEOUT,
                         headers={"Content-Type": "application/json"}).raise_for_status()
        except Exception as e:
            print(f"[ntfy] échec : {e}")


def notifier_mail(nouvelles, config):
    user = os.environ.get("SMTP_USER")
    mdp = os.environ.get("SMTP_PASSWORD")
    dest = os.environ.get("MAIL_TO") or user
    if not (user and mdp and dest):
        return
    hote = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    lignes = "".join(
        f"<tr><td><b>{html.escape(o['entreprise'])}</b></td>"
        f"<td><a href=\"{html.escape(o['url'])}\">{html.escape(o['titre'])}</a></td>"
        f"<td>{html.escape(o.get('lieu', ''))}</td></tr>"
        for o in nouvelles
    )
    corps = (f"<p>{len(nouvelles)} nouvelle(s) offre(s) détectée(s) :</p>"
             f"<table cellpadding='6' border='1' style='border-collapse:collapse'>"
             f"<tr><th>Entreprise</th><th>Poste</th><th>Lieu</th></tr>{lignes}</table>")
    cvs = [o for o in nouvelles if o.get("cv_fichier")]
    if cvs:
        corps += "<p><b>CV adaptés en pièce jointe :</b></p><ul>" + "".join(
            f"<li>{html.escape(o['entreprise'])} : {html.escape(o['titre'])} ({html.escape(o.get('cv_langue', ''))})"
            + (f"<br><small>Mots clés de l'offre absents de ton CV (à ajouter seulement si c'est vrai) : "
               f"{html.escape(', '.join(o.get('cv_absents', [])))}</small>" if o.get("cv_absents") else "")
            + "</li>" for o in cvs) + "</ul>"
    msg = MIMEMultipart("mixed")
    msg["Subject"] = (f"🚨 " if any(o.get("prioritaire") for o in nouvelles) else "") + \
        f"Veille offres : {len(nouvelles)} nouvelle(s) offre(s)"
    msg["From"] = user
    msg["To"] = dest
    msg.attach(MIMEText(corps, "html", "utf-8"))
    from email.mime.application import MIMEApplication
    for o in cvs:
        chemin = Path(o["cv_fichier"])
        piece = MIMEApplication(chemin.read_bytes())
        piece.add_header("Content-Disposition", "attachment", filename=("utf-8", "", chemin.name))
        msg.attach(piece)
    try:
        if port == 465:
            with smtplib.SMTP_SSL(hote, port, timeout=TIMEOUT) as s:
                s.login(user, mdp)
                s.sendmail(user, [d.strip() for d in dest.split(",")], msg.as_string())
        else:
            with smtplib.SMTP(hote, port, timeout=TIMEOUT) as s:
                s.starttls()
                s.login(user, mdp)
                s.sendmail(user, [d.strip() for d in dest.split(",")], msg.as_string())
    except Exception as e:
        print(f"[mail] échec : {e}")


def ecrire_rapport(nouvelles, erreurs):
    """Historique des offres détectées, les plus récentes en haut (n'est réécrit que s'il y a du nouveau)."""
    if not nouvelles:
        return
    maintenant = dt.datetime.now(dt.timezone(dt.timedelta(hours=1))).strftime("%d/%m/%Y %H:%M")
    bloc = [f"## {maintenant}", ""]
    bloc += [f"* " + ("🚨 " if o.get("prioritaire") else "") + f"**{o['entreprise']}** : [{o['titre']}]({o['url']})"
             + (f" ({o['lieu'][:60]})" if o.get("lieu") else "")
             + (f" : {o['raison']}" if o.get("raison") else "") for o in nouvelles]
    ancien = FICHIER_RAPPORT.read_text(encoding="utf-8").splitlines() if FICHIER_RAPPORT.exists() else []
    ancien = [l for l in ancien if not l.startswith("# ")]
    texte = ["# Offres détectées", ""] + bloc + [""] + ancien
    FICHIER_RAPPORT.write_text("\n".join(texte[:600]) + "\n", encoding="utf-8")


# ----------------------------------------------------------------------------
# Récapitulatif par mail (tableau des offres notifiées)
# ----------------------------------------------------------------------------
_LIGNE_RAPPORT = re.compile(
    r"^\* (?P<urgent>🚨 )?\*\*(?P<entreprise>.+?)\*\* : \[(?P<titre>.+?)\]\((?P<url>https?://[^)\s]+)\)"
    r"(?: \((?P<lieu>[^)]*)\))?(?: : (?P<raison>.*))?$")


def lire_historique():
    """Relit dernieres_offres.md et renvoie les offres notifiées, avec leur date."""
    offres, date = [], None
    if not FICHIER_RAPPORT.exists():
        return offres
    for ligne in FICHIER_RAPPORT.read_text(encoding="utf-8").splitlines():
        if ligne.startswith("## "):
            try:
                date = dt.datetime.strptime(ligne[3:].strip(), "%d/%m/%Y %H:%M")
            except ValueError:
                date = None
            continue
        m = _LIGNE_RAPPORT.match(ligne.strip())
        if m and date:
            o = {k: (v or "") for k, v in m.groupdict().items()}
            o["urgent"] = bool(m.group("urgent"))
            o["date"] = date
            o["famille"] = "R&D junior" if o["entreprise"].endswith("(R&D junior)") else "BD, S&E et proches"
            offres.append(o)
    return offres


def envoyer_mail(sujet, corps_html, pieces=()):
    user = os.environ.get("SMTP_USER")
    mdp = os.environ.get("SMTP_PASSWORD")
    dest = os.environ.get("MAIL_TO") or user
    if not (user and mdp and dest):
        print("[mail] secrets SMTP_USER, SMTP_PASSWORD et MAIL_TO manquants : aucun mail envoyé")
        return False
    hote = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    from email.mime.application import MIMEApplication
    msg = MIMEMultipart("mixed")
    msg["Subject"], msg["From"], msg["To"] = sujet, user, dest
    msg.attach(MIMEText(corps_html, "html", "utf-8"))
    for nom_fichier, contenu in pieces:
        piece = MIMEApplication(contenu)
        piece.add_header("Content-Disposition", "attachment", filename=("utf-8", "", nom_fichier))
        msg.attach(piece)
    try:
        if port == 465:
            with smtplib.SMTP_SSL(hote, port, timeout=TIMEOUT) as s:
                s.login(user, mdp)
                s.sendmail(user, [d.strip() for d in dest.split(",")], msg.as_string())
        else:
            with smtplib.SMTP(hote, port, timeout=TIMEOUT) as s:
                s.starttls()
                s.login(user, mdp)
                s.sendmail(user, [d.strip() for d in dest.split(",")], msg.as_string())
        return True
    except Exception as e:
        print(f"[mail] échec : {e}")
        return False


def envoyer_recap(jours=30, envoyer=True):
    """Tableau des offres notifiées ces N derniers jours, par famille, urgentes en premier."""
    import csv, io
    limite = dt.datetime.now() - dt.timedelta(days=jours)
    vues, offres = set(), []
    for o in lire_historique():          # le fichier est du plus récent au plus ancien
        if o["date"] >= limite and o["url"] not in vues:
            vues.add(o["url"])
            offres.append(o)
    offres.sort(key=lambda o: (not o["urgent"], -o["date"].timestamp()))
    style_th = "background:#1f3a5f;color:#fff;text-align:left;padding:6px"
    style_td = "padding:6px;border-bottom:1px solid #ddd;vertical-align:top"
    corps = [f"<p>Offres notifiées ces {jours} derniers jours : <b>{len(offres)}</b> "
             f"({sum(o['urgent'] for o in offres)} en alerte urgente, marquées 🚨).</p>"]
    for famille in ("BD, S&E et proches", "R&D junior"):
        lot = [o for o in offres if o["famille"] == famille]
        if not lot:
            continue
        corps.append(f"<h3>{famille} ({len(lot)})</h3><table style='border-collapse:collapse;font-size:13px'>"
                     f"<tr><th style='{style_th}'>Date</th><th style='{style_th}'>Entreprise</th>"
                     f"<th style='{style_th}'>Poste</th><th style='{style_th}'>Lieu</th>"
                     f"<th style='{style_th}'>Expérience</th></tr>")
        for o in lot:
            ent = o["entreprise"].replace(" (R&D junior)", "")
            corps.append(
                f"<tr><td style='{style_td}'>{o['date']:%d/%m}</td>"
                f"<td style='{style_td}'><b>{html.escape(ent)}</b></td>"
                f"<td style='{style_td}'>{'🚨 ' if o['urgent'] else ''}"
                f"<a href=\"{html.escape(o['url'])}\">{html.escape(o['titre'])}</a></td>"
                f"<td style='{style_td}'>{html.escape(o['lieu'])}</td>"
                f"<td style='{style_td}'>{html.escape(o['raison'])}</td></tr>")
        corps.append("</table>")
    if not offres:
        corps.append("<p>Aucune offre notifiée sur cette période.</p>")
    corps.append("<p><small>Le fichier joint s'ouvre dans Excel ou Numbers pour trier et suivre tes candidatures.</small></p>")
    tampon = io.StringIO()
    w = csv.writer(tampon, delimiter=";")
    w.writerow(["Date", "Famille", "Urgent", "Entreprise", "Poste", "Lieu", "Expérience", "Lien", "Candidature"])
    for o in offres:
        w.writerow([f"{o['date']:%d/%m/%Y}", o["famille"], "oui" if o["urgent"] else "",
                    o["entreprise"].replace(" (R&D junior)", ""), o["titre"], o["lieu"], o["raison"], o["url"], ""])
    pieces = [(f"recap_offres_{dt.date.today():%Y_%m_%d}.csv", ("\ufeff" + tampon.getvalue()).encode("utf-8"))]
    sujet = f"Récap veille offres : {len(offres)} offre(s) sur {jours} jours"
    print(f"[récap] {len(offres)} offre(s) sur {jours} jours")
    if envoyer:
        if envoyer_mail(sujet, "".join(corps), pieces):
            print("[récap] mail envoyé")
    return offres, "".join(corps)


# ----------------------------------------------------------------------------
# Programme principal
# ----------------------------------------------------------------------------
def charger_etat():
    if FICHIER_ETAT.exists():
        return json.loads(FICHIER_ETAT.read_text(encoding="utf-8"))
    return {}


def sauver_etat(etat):
    limite = (dt.date.today() - dt.timedelta(days=JOURS_CONSERVATION)).isoformat()
    for nom in list(etat):
        if nom == "_meta":
            continue
        etat[nom] = {k: v for k, v in etat[nom].items() if v >= limite}
    FICHIER_ETAT.write_text(json.dumps(etat, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def executer(verifier=False, sans_notif=False, config_path=FICHIER_CONFIG):
    config = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    filtre_global = config.get("filtres", {})
    recherches_globales = config.get("recherches", [])
    # Familles de métiers supplémentaires (ex. R&D junior) : leurs termes s'ajoutent aux recherches
    familles = [fam for fam in (config.get("familles") or []) if fam.get("actif", True)]
    recherches_toutes = list(recherches_globales)
    for fam in familles:
        for terme in fam.get("recherches", []):
            if terme not in recherches_toutes:
                recherches_toutes.append(terme)
    etat = charger_etat()
    aujourdhui = dt.date.today().isoformat()
    nouvelles, erreurs = [], []

    maintenant = dt.datetime.now(dt.timezone.utc)
    meta = etat.setdefault("_meta", {})

    def a_l_heure(src):
        """Respecte l'intervalle propre à certaines sources (quotas d'API) et étale les sites Workday :
        chacun n'est interrogé qu'une fois par demi heure, dans son propre créneau de 5 minutes."""
        if verifier:
            return True
        if src.get("type") == "workday" and src.get("etaler", True):
            import zlib
            creneau = zlib.crc32(src.get("nom", "").encode()) % 6
            if (maintenant.minute // 5) % 6 != creneau:
                return False
        minutes = src.get("intervalle_minutes")
        if not minutes:
            return True
        dernier = meta.get(src.get("nom", ""))
        if dernier and (maintenant - dt.datetime.fromisoformat(dernier)).total_seconds() < minutes * 60 - 90:
            return False
        meta[src.get("nom", "")] = maintenant.isoformat()
        return True

    sources = [s for s in config.get("sources", []) if s.get("actif", True) is not False and a_l_heure(s)]
    motifs_prio = [compiler_motif(t) for t in config.get("priorite", [])]

    import threading
    verrou_workday = threading.Semaphore(1)

    def collecter(src):
        if src.get("type") == "workday":
            with verrou_workday:
                return _collecter(src)
        return _collecter(src)

    def _collecter(src):
        try:
            return CONNECTEURS[src.get("type", "page")](src, src.get("recherches", recherches_toutes)), None
        except Exception as e:
            return None, f"{type(e).__name__}: {str(e)[:150]}"

    with ThreadPoolExecutor(max_workers=8) as pool:
        collectes = list(pool.map(collecter, sources))

    for src, (brutes, err) in zip(sources, collectes):
        nom = src.get("nom") or src.get("url") or src.get("entreprise")
        type_ = src.get("type", "page")
        f = Filtre(src.get("mots_cles", filtre_global.get("mots_cles")),
                   src.get("exclure", filtre_global.get("exclure")),
                   src.get("lieux", filtre_global.get("lieux")))
        if err:
            erreurs.append((nom, err))
            print(f"[ERREUR] {nom} : {err}")
            continue
        retenues = [o for o in brutes if f.accepte(o)]
        for o in retenues:
            o["prioritaire"] = any(m.search(sans_accents(o["titre"])) for m in motifs_prio)
        # Familles supplémentaires : une offre déjà retenue par la famille principale n'est pas comptée deux fois
        par_famille = []
        if src.get("familles", True):
            ids_principaux = {o["id"] for o in retenues}
            for fam in familles:
                ff = Filtre(fam.get("mots_cles", []),
                            list(filtre_global.get("exclure") or []) + list(fam.get("exclure") or []),
                            src.get("lieux", filtre_global.get("lieux")))
                lot = [{**o, "famille": fam["nom"], "prioritaire": False}
                       for o in brutes if o["id"] not in ids_principaux and ff.accepte(o)]
                ids_principaux |= {o["id"] for o in lot}
                par_famille.append((fam, lot))
        if verifier:
            print(f"[OK] {nom} ({type_}) : {len(brutes)} offres lues, {len(retenues)} correspondent aux filtres")
            for i, o in enumerate(retenues[:5]):
                extra = ""
                if i < 2:
                    e = evaluer_offre(o)
                    extra = f"  => {e['niveau']} ({e['raison']})"
                print(f"       * {o['titre']}  [{o.get('lieu', '')[:50]}]{extra}")
            for fam, lot in par_famille:
                if lot:
                    print(f"       {fam['nom']} : {len(lot)} offre(s), par ex. {lot[0]['titre']}")
            if not brutes:
                erreurs.append((nom, "aucune offre lue : URL ou motif à vérifier"))
            continue

        deja_vu = etat.get(nom)
        premiere_fois = deja_vu is None
        deja_vu = deja_vu or {}
        for o in retenues:
            if o["id"] not in deja_vu and not premiere_fois:
                nouvelles.append({**o, "entreprise": o.get("societe") or nom})
            deja_vu[o["id"]] = aujourdhui  # date de dernière observation
        etat[nom] = deja_vu
        statut = "initialisation, rien n'est notifié" if premiere_fois else "suivi"
        print(f"[{nom}] {len(brutes)} lues, {len(retenues)} retenues ({statut})")
        # Chaque famille a sa propre mémoire : à son premier passage, rien n'est notifié
        for fam, lot in par_famille:
            cle = f"{nom} [{fam['nom']}]"
            vu_fam = etat.get(cle)
            init_fam = vu_fam is None
            vu_fam = vu_fam or {}
            for o in lot:
                if o["id"] not in vu_fam and not init_fam:
                    nouvelles.append({**o, "entreprise": f"{o.get('societe') or nom} ({fam['nom']})"})
                vu_fam[o["id"]] = aujourdhui
            etat[cle] = vu_fam
            if lot or init_fam:
                suffixe = " (initialisation, rien n'est notifié)" if init_fam else ""
                print(f"    {fam['nom']} : {len(lot)} retenue(s){suffixe}")

    if verifier:
        print(f"\n{len(erreurs)} source(s) à corriger." if erreurs else "\nToutes les sources répondent.")
        for n, e in erreurs:
            print(f"  * {n} : {e}")
        return nouvelles, erreurs

    # Lecture de chaque nouvelle offre pour juger du niveau demandé
    if nouvelles:
        with ThreadPoolExecutor(max_workers=6) as pool:
            nouvelles = list(pool.map(evaluer_offre, nouvelles))
        max_ans = config.get("niveau", {}).get("annees_max", 4)
        gardees = []
        familles_par_nom = {fam["nom"]: fam for fam in familles}
        for o in nouvelles:
            fam = familles_par_nom.get(o.get("famille"))
            if fam:
                # Famille supplémentaire : 0 à N ans seulement, prioritaire seulement si junior ou VIE
                o["prioritaire"] = bool(o.get("vie")) or o.get("niveau") == "junior"
                trop = (o.get("annees_min") or 0) > fam.get("annees_max", 2) or o.get("niveau") in ("confirme", "senior")
                if trop and not o.get("vie"):
                    print(f"  écartée ({fam['nom']}, expérience trop élevée) : {o['entreprise']} : {o['titre']} ({o.get('raison')})")
                    continue
                if o.get("niveau") == "inconnu" and not fam.get("garder_inconnu", True) and not o.get("vie"):
                    print(f"  écartée ({fam['nom']}, expérience non précisée) : {o['entreprise']} : {o['titre']}")
                    continue
            else:
                o["prioritaire"] = bool(o.get("vie")) or o.get("niveau") == "junior" or (
                    o.get("niveau") == "inconnu" and o.get("prioritaire"))
            lieu_txt = sans_accents(f"{o.get('lieu', '')} {o.get('titre', '')}")
            hors_zone = bool(ZONE_VISA.search(lieu_txt)) and not ZONE_LIBRE.search(lieu_txt)
            if MOTIFS_GRADUATE.search(sans_accents(o["titre"])) and hors_zone and o.get("sponsor") != "ok":
                print(f"  écartée (graduate programme hors Europe sans sponsoring annoncé) : {o['entreprise']} : {o['titre']}")
                continue
            if o.get("citoyennete"):
                print(f"  écartée (citoyenneté ou résidence permanente exigée) : {o['entreprise']} : {o['titre']}")
                continue
            if o.get("sponsor") == "refus" and not o.get("vie"):
                print(f"  écartée (pas de sponsoring de visa) : {o['entreprise']} : {o['titre']}")
                continue
            trop_senior = o.get("niveau") == "senior" or (o.get("annees_min") or 0) > max_ans
            if trop_senior and not o.get("vie"):
                print(f"  écartée (trop senior) : {o['entreprise']} : {o['titre']} ({o.get('raison')})")
                continue
            gardees.append(o)
        nouvelles = sorted(gardees, key=lambda o: not o["prioritaire"])
        # CV ATS sur mesure pour les offres prioritaires (si clé API et CV de référence fournis)
        if not sans_notif:
            try:
                import cv_ats
                cv_ats.preparer(nouvelles, config)
            except Exception as e:
                print(f"[CV] génération impossible : {e}")

    sauver_etat(etat)
    ecrire_rapport(nouvelles, erreurs)
    print(f"\n{len(nouvelles)} nouvelle(s) offre(s).")
    for o in nouvelles:
        print(f"  * {'[PRIORITAIRE] ' if o.get('prioritaire') else ''}{o['entreprise']} : {o['titre']} "
              f"({o.get('lieu', '')[:60]}) [{o.get('niveau')} : {o.get('raison')}]\n    {o['url']}")
    if nouvelles and not sans_notif:
        notifier_ntfy(nouvelles, config)
        notifier_mail(nouvelles, config)
    return nouvelles, erreurs


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Veille des nouvelles offres d'emploi")
    p.add_argument("--verifier", action="store_true", help="tester les sources sans enregistrer")
    p.add_argument("--sans-notif", action="store_true", help="ne pas envoyer de notification")
    p.add_argument("--config", default=str(FICHIER_CONFIG))
    p.add_argument("--recap", type=int, nargs="?", const=30, default=0, metavar="JOURS",
                   help="envoyer par mail le tableau des offres notifiées ces N derniers jours (30 par défaut)")
    p.add_argument("--boucle", type=int, default=0, metavar="SECONDES",
                   help="relancer en continu toutes les N secondes (sur un ordinateur ou serveur allumé)")
    a = p.parse_args()
    if a.recap:
        envoyer_recap(a.recap)
        sys.exit(0)
    while True:
        try:
            executer(verifier=a.verifier, sans_notif=a.sans_notif, config_path=a.config)
        except Exception as e:
            print(f"[ERREUR GÉNÉRALE] {e}")
        if not a.boucle:
            break
        time.sleep(a.boucle)
    sys.exit(0)
