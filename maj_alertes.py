#!/usr/bin/env python3
"""Met à jour alertes_sk.csv à partir de l'API GeoMet d'Environnement Canada (SK).

Utilise uniquement la bibliothèque standard Python 3.12 (aucun pip install requis).
"""

from __future__ import annotations

import csv
import json
import re
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --- Réglages ---
PROVINCE = "SK"
DECALAGE_UTC = -6      # UTC-6 toute l'année (sans changement d'heure)
SUFFIXE_HEURE = "HNC"  # Heure normale du Centre (UTC-6 toute l'année)

MOIS_FR = {
    1: "janvier",
    2: "février",
    3: "mars",
    4: "avril",
    5: "mai",
    6: "juin",
    7: "juillet",
    8: "août",
    9: "septembre",
    10: "octobre",
    11: "novembre",
    12: "décembre",
}


def formater_maj(dt: datetime) -> str:
    jour = "1er" if dt.day == 1 else str(dt.day)
    mois = MOIS_FR[dt.month]
    return f"{jour} {mois} {dt.year} à {dt.hour} h {dt.minute:02d} ({SUFFIXE_HEURE})"

BASE_DIR = Path(__file__).resolve().parent
FICHIER_REFERENCE = BASE_DIR / "zones_reference.csv"
FICHIER_SORTIE = BASE_DIR / "alertes_sk.csv"

URL_API_PROVINCE = (
    f"https://api.weather.gc.ca/collections/weather-alerts/items"
    f"?f=json&limit=1000&filter=properties.province={PROVINCE}"
)
URL_API_SECOURS = (
    "https://api.weather.gc.ca/collections/weather-alerts/items?f=json&limit=1000"
)
USER_AGENT = "carte-alertes-sk/1.0 (Datawrapper)"
TIMEOUT_SECONDES = 30
MAX_PAGES = 20

# Ordre de priorité officiel (1 = plus grave, 8 = calme)
ORDRE_NIVEAUX = {
    "Alertes — Rouge": 1,
    "Alertes — Orange": 2,
    "Alertes — Jaune": 3,
    "Veille — Rouge": 4,
    "Veille — Orange": 5,
    "Veille — Jaune": 6,
    "Bulletin spécial": 7,
    "Aucune alerte": 8,
}

STATUTS_INACTIFS = ("ended", "expired", "cancelled", "canceled", "termin", "annul", "expir")


def normaliser_texte(valeur: object) -> str:
    """Minuscules sans accents pour comparer fiablement les champs API."""
    if valeur is None:
        return ""
    texte = str(valeur).strip().lower()
    texte = unicodedata.normalize("NFKD", texte)
    return "".join(c for c in texte if not unicodedata.combining(c))


def nettoyer_cellule(valeur: object, max_car: int | None = None) -> str:
    """Remplace les retours à la ligne et espaces multiples pour garder 1 ligne CSV."""
    if valeur is None:
        return ""
    texte = re.sub(r"\s+", " ", str(valeur)).strip()
    if max_car and len(texte) > max_car:
        texte = texte[: max_car - 1].rstrip() + "…"
    return texte

def majuscule_debut(texte: str) -> str:
    """Met uniquement la première lettre en majuscule sans modifier le reste."""
    texte = texte.strip()
    if not texte:
        return ""
    return texte[0].upper() + texte[1:]


def charger_zones_reference() -> list[tuple[str, str]]:
    """Charge toutes les zones fixes de la Saskatchewan (ordre conservé)."""
    zones: list[tuple[str, str]] = []
    with FICHIER_REFERENCE.open("r", encoding="utf-8-sig", newline="") as f:
        lecteur = csv.DictReader(f)
        for ligne in lecteur:
            fid = (ligne.get("FEATURE_ID") or ligne.get("feature_id") or "").strip()
            nom = majuscule_debut(ligne.get("nom_zone") or "")
            nom = re.sub(r"^M\.r\.", "M.R.", nom)  # Évite « M.r. » en début de nom
            if fid:
                zones.append((fid, nom))
    if not zones:
        raise ValueError(f"Aucune zone trouvée dans {FICHIER_REFERENCE.name}")
    return zones


def telecharger_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDES) as resp:
        return json.loads(resp.read().decode("utf-8"))


def recuperer_alertes_api() -> list[dict]:
    """Récupère toutes les entités GeoJSON (avec pagination si rel='next')."""
    url: str | None = URL_API_PROVINCE
    toutes_features: list[dict] = []
    urls_vues: set[str] = set()
    bascule_secours = False

    while url and url not in urls_vues and len(urls_vues) < MAX_PAGES:
        urls_vues.add(url)
        try:
            donnees = telecharger_json(url)
        except urllib.error.HTTPError as err:
            if err.code == 400 and not bascule_secours and url == URL_API_PROVINCE:
                bascule_secours = True
                url = URL_API_SECOURS
                continue
            raise

        features = donnees.get("features") or []
        toutes_features.extend(features)

        lien_suivant = None
        for lien in donnees.get("links") or []:
            if lien.get("rel") == "next" and lien.get("href"):
                lien_suivant = lien["href"]
                break
        url = lien_suivant

    return toutes_features


def est_alerte_active(props: dict) -> bool:
    """Ignore les alertes explicitement terminées ou annulées."""
    for champ in ("status_en", "status_fr"):
        val = normaliser_texte(props.get(champ))
        if val and any(mot in val for mot in STATUTS_INACTIFS):
            return False
    return True


def determiner_couleur(props: dict) -> str | None:
    """Retourne 'Rouge', 'Orange', 'Jaune' ou None selon risk_colour_fr/en."""
    for champ in ("risk_colour_fr", "risk_colour_en"):
        val = normaliser_texte(props.get(champ))
        if "rouge" in val or "red" in val:
            return "Rouge"
        if "orange" in val:
            return "Orange"
        if "jaune" in val or "yellow" in val:
            return "Jaune"
    return None


def determiner_famille(props: dict) -> str:
    """Retourne 'bulletin', 'veille' ou 'avertissement'."""
    type_norm = normaliser_texte(props.get("alert_type"))
    nom_norm = " ".join(
        [
            normaliser_texte(props.get("alert_name_fr")),
            normaliser_texte(props.get("alert_short_name_fr")),
            normaliser_texte(props.get("alert_name_en")),
        ]
    )

    if any(k in type_norm for k in ("statement", "bulletin")):
        return "bulletin"
    if any(k in type_norm for k in ("watch", "veille")):
        return "veille"
    if any(k in type_norm for k in ("warning", "advisory", "alert", "avertissement", "avis", "alerte")):
        return "avertissement"

    # Repli si alert_type est vide ou inhabituel
    if "bulletin" in nom_norm or "statement" in nom_norm:
        return "bulletin"
    if "veille" in nom_norm or "watch" in nom_norm:
        return "veille"
    if any(k in nom_norm for k in ("avertissement", "avis", "alerte", "warning", "advisory")):
        return "avertissement"
    return "bulletin"


def classer_niveau(props: dict) -> str:
    """Mappe une alerte ECCC vers l'un des 7 niveaux actifs de la carte."""
    famille = determiner_famille(props)
    couleur = determiner_couleur(props)

    if famille == "bulletin":
        # Si un bulletin possède malgré tout une couleur explicite, rester fidèle au statut bulletin
        return "Bulletin spécial"
    if famille == "veille":
        return f"Veille — {couleur or 'Jaune'}"
    return f"Alertes — {couleur or 'Jaune'}"


def nom_alerte_court(props: dict) -> str:
    return nettoyer_cellule(
        props.get("alert_short_name_fr")
        or props.get("alert_name_fr")
        or props.get("alert_short_name_en")
        or props.get("alert_name_en")
        or "Alerte météo"
    )


def nom_alerte_complet(props: dict) -> str:
    return nettoyer_cellule(
        props.get("alert_name_fr")
        or props.get("alert_short_name_fr")
        or props.get("alert_name_en")
        or props.get("alert_short_name_en")
        or "Alerte météo"
    )


def construire_detail_alerte(props: dict, niveau: str) -> str:
    titre = majuscule_debut(nom_alerte_complet(props))
    couleur = determiner_couleur(props)
    if couleur and couleur.lower() not in titre.lower():
        entete = f"{titre} ({couleur.lower()})"
    elif niveau == "Bulletin spécial" and "bulletin" not in titre.lower():
        entete = f"Bulletin spécial : {titre}"
    else:
        entete = titre

    impact = nettoyer_cellule(props.get("impact_fr"))
    if impact:
        entete += f"<br>Impact : {majuscule_debut(impact)}"
    return entete


def main() -> None:
    zones = charger_zones_reference()
    ids_sk = {fid for fid, _ in zones}

    features = recuperer_alertes_api()

    # Regrouper les alertes actives par FEATURE_ID de la Saskatchewan
    alertes_par_zone: dict[str, list[dict]] = {fid: [] for fid in ids_sk}
    cles_vues_par_zone: dict[str, set[tuple[str, str, str, str]]] = {fid: set() for fid in ids_sk}

    for feat in features:
        props = feat.get("properties") or {}
        fid = str(props.get("feature_id") or "").strip()
        if fid not in ids_sk:
            continue
        if not est_alerte_active(props):
            continue

        niveau = classer_niveau(props)
        cle_dedup = (
            str(props.get("alert_code") or "").strip(),
            nom_alerte_complet(props).lower(),
            niveau,
            normaliser_texte(props.get("alert_type")),
        )
        if cle_dedup in cles_vues_par_zone[fid]:
            continue
        cles_vues_par_zone[fid].add(cle_dedup)

        alertes_par_zone[fid].append(
            {
                "niveau": niveau,
                "priorite": ORDRE_NIVEAUX[niveau],
                "court": nom_alerte_court(props),
                "detail": construire_detail_alerte(props, niveau),
            }
        )

    maintenant = formater_maj(datetime.now(timezone(timedelta(hours=DECALAGE_UTC))))

    lignes_sortie = []
    zones_en_alerte = 0

    for fid, nom_zone in zones:
        actives = alertes_par_zone[fid]
        if not actives:
            lignes_sortie.append(
                [fid, nom_zone, "Aucune alerte", 0, "Aucune alerte", "Aucune alerte active.", maintenant]
            )
            continue

        zones_en_alerte += 1
        # Trier du plus grave au moins grave
        actives.sort(key=lambda a: (a["priorite"], a["court"]))
        niveau_max = actives[0]["niveau"]
        nb = len(actives)
        resume_alertes = " + ".join(a["court"] for a in actives)
        details = "<br><br>".join(a["detail"] for a in actives)

        lignes_sortie.append(
            [fid, nom_zone, niveau_max, nb, resume_alertes, details, maintenant]
        )

    # Écriture atomique du fichier CSV en UTF-8 (sans BOM)
    fichier_tmp = FICHIER_SORTIE.with_suffix(".csv.tmp")
    with fichier_tmp.open("w", encoding="utf-8", newline="") as f:
        ecrivain = csv.writer(f, lineterminator="\n")
        ecrivain.writerow(
            ["FEATURE_ID", "nom_zone", "niveau", "nb_alertes", "alertes", "details", "maj"]
        )
        ecrivain.writerows(lignes_sortie)
    fichier_tmp.replace(FICHIER_SORTIE)

    print(
        f"Terminé : {len(lignes_sortie)} zones écrites ({zones_en_alerte} en alerte) — {maintenant}"
    )


if __name__ == "__main__":
    main()
