"""Scope 3 des tanneries, catégories 1 (achats de biens) et 4 (transport amont) : peaux, produits chimiques, transport.

Méthode, par ligne d'achat, dans l'ordre de la hiérarchie des données habituellement retenue (physique avant monétaire) :
  1. facteur physique (kgCO2e par tonne achetée) si le fichier de facteurs le renseigne ;
  2. à défaut, facteur monétaire (kgCO2e par k€ dépensé) ;
  3. à défaut, la ligne est déclarée NON QUANTIFIÉE. Aucun facteur n'est jamais supposé.
Le transport amont se calcule en tonnes x kilomètres x facteur du mode.

Les facteurs sont dans data/referentiel/facteurs_achats.csv, avec leur source, version et année. Une cellule vide signifie
« à renseigner » : le total est alors un minorant, et le taux de couverture le dit.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from . import analyse as A

ROOT = Path(__file__).resolve().parents[1]
FACTEURS = ROOT / "data" / "referentiel" / "facteurs_achats.csv"
CATEGORIES = ["peaux_brutes", "chimie_tannage", "chimie_finition"]
MODES = ["route", "rail", "maritime", "air"]
NUMS = ["quantite_t", "depense_eur", "distance_km"]
COLS = ["tannerie", "mois", "categorie", "fournisseur", "quantite_t", "depense_eur", "mode_transport", "distance_km"]


def charger_facteurs(path: Path = FACTEURS) -> pd.DataFrame:
    f = pd.read_csv(path)
    f["facteur"] = pd.to_numeric(f["facteur"], errors="coerce")
    if (f.facteur < 0).any():
        raise ValueError("Facteur d'émission négatif dans " + str(path))
    return f


def charger(raw: Path = A.RAW) -> pd.DataFrame:
    return pd.read_csv(raw / "achats.csv")


def valider(achats: pd.DataFrame, tanneries: list[str]) -> tuple[pd.DataFrame, list[A.Anomalie]]:
    """Écarte et signale les lignes fausses ; ne corrige rien en silence."""
    anomalies: list[A.Anomalie] = []
    a = achats.reset_index(drop=True).copy()
    for c in NUMS:
        a[c] = A._nombre(a[c]).astype("float64")  # valeurs illisibles : NaN (et non pd.NA, qui fausse les masques)
    exclure = pd.Series(False, index=a.index)

    def signaler(masque: pd.Series, type_: str, detail: str) -> None:
        nonlocal exclure
        masque = masque & ~exclure
        for _, r in a[masque].iterrows():
            anomalies.append(A.Anomalie(str(r.tannerie), str(r.mois), type_, f"{r.categorie} : {detail}"))
        exclure |= masque

    signaler(a.duplicated(keep="first"), "ACHAT_DOUBLON", "ligne saisie deux fois")
    signaler(~a.tannerie.isin(tanneries), "ACHAT_TANNERIE_INCONNUE", "code absent du référentiel")
    signaler(~a.categorie.isin(CATEGORIES), "ACHAT_CATEGORIE_INCONNUE", "catégorie non prévue")
    signaler(~(a.quantite_t > 0), "ACHAT_QTE_INVALIDE", "quantité absente, nulle ou négative")
    signaler(~a.mode_transport.isin(MODES), "ACHAT_MODE_INCONNU", "mode de transport inconnu")
    signaler(~(a.distance_km >= 0), "ACHAT_DISTANCE_INVALIDE", "distance absente ou négative")
    signaler(a.depense_eur < 0, "ACHAT_DEPENSE_INVALIDE", "dépense négative")  # une dépense absente reste admise
    return a[~exclure].copy(), anomalies


def _facteur(f: pd.DataFrame, categorie: str, methode: str) -> float:
    v = f[(f.categorie == categorie) & (f.methode == methode)].facteur
    return float(v.iloc[0]) if len(v) and pd.notna(v.iloc[0]) else float("nan")


def calculer(achats: pd.DataFrame, facteurs: pd.DataFrame) -> pd.DataFrame:
    """Émissions (tCO2e) de chaque ligne d'achat valide. Les valeurs non calculables restent vides (NaN)."""
    a = achats.copy()
    phys = {c: _facteur(facteurs, c, "physique") for c in CATEGORIES}
    mone = {c: _facteur(facteurs, c, "monetaire") for c in CATEGORIES}
    trans = {m: _facteur(facteurs, m, "transport") for m in MODES}
    fp = a.categorie.map(phys)
    fm = a.categorie.map(mone)
    e_phys = a.quantite_t * fp / 1000
    e_mone = a.depense_eur / 1000 * fm / 1000
    a["methode_matiere"] = "non quantifiée"
    a.loc[e_mone.notna(), "methode_matiere"] = "monétaire"
    a.loc[e_phys.notna(), "methode_matiere"] = "physique"
    a["emis_matiere_t"] = e_phys.where(e_phys.notna(), e_mone)
    a["emis_transport_t"] = a.quantite_t * a.distance_km * a.mode_transport.map(trans) / 1000
    a["emis_total_t"] = a[["emis_matiere_t", "emis_transport_t"]].sum(axis=1, min_count=1)
    return a


def synthese(calc: pd.DataFrame, ind: pd.DataFrame, debut: str, fin: str) -> pd.DataFrame:
    """Par tannerie sur la période : émissions, taux de couverture de la dépense, part dans l'empreinte (minorant)."""
    c = calc[(calc.mois >= debut) & (calc.mois <= fin)]
    g = c.groupby("tannerie")
    s = pd.DataFrame(index=ind.index)
    # NaN (et non 0) quand aucune ligne n'est calculable : « pas de facteur » ne veut pas dire « pas d'émission »
    s["matiere_t"] = g.emis_matiere_t.sum(min_count=1).reindex(s.index)
    s["transport_t"] = g.emis_transport_t.sum(min_count=1).reindex(s.index)
    s["scope3_t"] = s[["matiere_t", "transport_t"]].sum(axis=1)
    dep = g.depense_eur.sum().reindex(s.index).fillna(0.0)
    for m in ("physique", "monétaire"):
        couvert = c[c.methode_matiere == m].groupby("tannerie").depense_eur.sum().reindex(s.index).fillna(0.0)
        s[f"couv_{'phys' if m == 'physique' else 'mone'}"] = (couvert / dep).where(dep > 0)
    s["non_couvert"] = (1 - s.couv_phys.fillna(0) - s.couv_mone.fillna(0)).where(dep > 0)
    s["depense_eur"] = dep
    s["peaux_t"] = ind.peaux_brutes_t
    s["scope3_kg_t"] = s.scope3_t * 1000 / s.peaux_t
    s["scope12_t"] = ind.co2_t
    s["part_empreinte"] = s.scope3_t / (s.scope3_t + ind.co2_t)
    return s


def lignes(calc: pd.DataFrame, debut: str, fin: str) -> pd.DataFrame:
    """Achats agrégés par tannerie et catégorie : de quoi recalculer le scope 3 avec d'autres facteurs, sans repasser par Python."""
    c = calc[(calc.mois >= debut) & (calc.mois <= fin)]
    return (c.groupby(["tannerie", "categorie"])
             .agg(quantite_t=("quantite_t", "sum"), depense_eur=("depense_eur", "sum"),
                  transport_t=("emis_transport_t", lambda x: x.sum(min_count=1)))
             .reset_index())


def points_chauds(calc: pd.DataFrame, debut: str, fin: str) -> pd.DataFrame:
    """Émissions et dépenses par catégorie d'achat, de la plus émettrice à la moins émettrice."""
    c = calc[(calc.mois >= debut) & (calc.mois <= fin)]
    h = c.groupby("categorie").agg(emis_matiere_t=("emis_matiere_t", lambda x: x.sum(min_count=1)),
                                   emis_transport_t=("emis_transport_t", lambda x: x.sum(min_count=1)),
                                   depense_eur=("depense_eur", "sum"), quantite_t=("quantite_t", "sum"))
    h["emis_total_t"] = h[["emis_matiere_t", "emis_transport_t"]].sum(axis=1)
    return h.sort_values("emis_total_t", ascending=False)
