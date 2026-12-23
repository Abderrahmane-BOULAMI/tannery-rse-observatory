"""Scope 3 achats : méthode, cas limites, et audit indépendant en Python pur (module csv, sans pandas)."""

import csv
import json
import math
import shutil
from collections import defaultdict

import pandas as pd
import pytest

from observatoire import achats as S
from observatoire import analyse as A
from observatoire import generate, pipeline

TRANSPORT = {"route": 0.3, "rail": 0.004, "maritime": 0.02, "air": 1.7}


def fac(**kw) -> pd.DataFrame:
    """Facteurs de TEST (valeurs arbitraires, sans lien avec la Base Carbone) pour vérifier la mécanique de calcul."""
    rows = [{"categorie": m, "methode": "transport", "unite": "kgCO2e/t.km", "facteur": f} for m, f in TRANSPORT.items()]
    for c in S.CATEGORIES:
        rows.append({"categorie": c, "methode": "physique", "unite": "kgCO2e/t", "facteur": kw.get(c + "_phys", float("nan"))})
        rows.append({"categorie": c, "methode": "monetaire", "unite": "kgCO2e/k€", "facteur": kw.get(c + "_mone", float("nan"))})
    return pd.DataFrame(rows)


def ligne(**kw) -> dict:
    base = {"tannerie": "T01", "mois": "2026-01-01", "categorie": "peaux_brutes", "fournisseur": "F", "quantite_t": 10.0,
            "depense_eur": 20000.0, "mode_transport": "route", "distance_km": 100.0}
    return base | kw


def calc(rows, f):
    return S.calculer(pd.DataFrame(rows), f)


def test_physical_factor_and_transport():
    c = calc([ligne()], fac(peaux_brutes_phys=100.0))
    assert c.methode_matiere[0] == "physique"
    assert c.emis_matiere_t[0] == pytest.approx(10 * 100 / 1000)  # 1 tCO2e
    assert c.emis_transport_t[0] == pytest.approx(10 * 100 * 0.3 / 1000)  # t x km x kg/t.km
    assert c.emis_total_t[0] == pytest.approx(1.3)


def test_physical_wins_over_monetary_and_monetary_is_fallback():
    both = calc([ligne()], fac(peaux_brutes_phys=100.0, peaux_brutes_mone=999.0))
    assert both.methode_matiere[0] == "physique" and both.emis_matiere_t[0] == pytest.approx(1.0)
    mone = calc([ligne()], fac(peaux_brutes_mone=500.0))
    assert mone.methode_matiere[0] == "monétaire"
    assert mone.emis_matiere_t[0] == pytest.approx(20 * 500 / 1000)  # 20 k€ x 500 kg/k€ = 10 t... en tonnes : 10 tCO2e
    assert mone.emis_matiere_t[0] == pytest.approx(10.0)


def test_missing_factor_is_not_quantified_never_zero():
    c = calc([ligne()], fac())
    assert c.methode_matiere[0] == "non quantifiée"
    assert math.isnan(c.emis_matiere_t[0])  # pas de facteur ne veut pas dire pas d'émission
    assert c.emis_transport_t[0] == pytest.approx(0.3)
    assert c.emis_total_t[0] == pytest.approx(0.3)  # minorant


def test_monetary_method_needs_spend():
    c = calc([ligne(depense_eur=float("nan"))], fac(peaux_brutes_mone=500.0))
    assert c.methode_matiere[0] == "non quantifiée"


def test_transport_modes_ordering():
    c = calc([ligne(mode_transport=m) for m in TRANSPORT], fac())
    t = dict(zip(TRANSPORT, c.emis_transport_t, strict=True))
    assert t["rail"] < t["maritime"] < t["route"] < t["air"]


def test_validation_flags_and_excludes_bad_lines():
    rows = [ligne(), ligne(quantite_t=-1), ligne(mode_transport="camion"), ligne(distance_km=""), ligne(tannerie="T99"),
            ligne(categorie="emballages"), ligne(depense_eur=-5), ligne()]  # dernière = doublon
    propre, an = S.valider(pd.DataFrame(rows), ["T01"])
    assert len(propre) == 1
    assert [a.type for a in an] == ["ACHAT_DOUBLON", "ACHAT_TANNERIE_INCONNUE", "ACHAT_CATEGORIE_INCONNUE",
                                    "ACHAT_QTE_INVALIDE", "ACHAT_MODE_INCONNU", "ACHAT_DISTANCE_INVALIDE",
                                    "ACHAT_DEPENSE_INVALIDE"]


def test_validation_accepts_french_numbers_and_absent_spend():
    propre, an = S.valider(pd.DataFrame([ligne(quantite_t="1 200,5", depense_eur="", distance_km="350")]), ["T01"])
    assert not an and propre.quantite_t[0] == 1200.5 and math.isnan(propre.depense_eur[0])


def test_negative_factor_is_rejected(tmp_path):
    p = tmp_path / "f.csv"
    p.write_text("categorie,methode,unite,facteur\nroute,transport,kgCO2e/t.km,-1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        S.charger_facteurs(p)


def test_synthese_coverage_and_empty_period():
    rows = [ligne(), ligne(categorie="chimie_tannage", depense_eur=60000.0)]
    c = calc(rows, fac(peaux_brutes_phys=100.0))
    ind = pd.DataFrame({"peaux_brutes_t": [10.0], "co2_t": [1.0]}, index=pd.Index(["T01"], name="tannerie"))
    s = S.synthese(c, ind, "2026-01-01", "2026-01-01")
    assert s.couv_phys["T01"] == pytest.approx(0.25) and s.non_couvert["T01"] == pytest.approx(0.75)
    vide = S.synthese(c, ind, "2030-01-01", "2030-12-01")  # aucun achat sur la période : pas de division par zéro
    assert vide.scope3_t["T01"] == 0 and math.isnan(vide.couv_phys["T01"])


def test_hotspots_sorted():
    c = calc([ligne(), ligne(categorie="chimie_tannage", quantite_t=1.0)], fac(peaux_brutes_phys=100.0))
    h = S.points_chauds(c, "2026-01-01", "2026-01-01")
    assert list(h.index) == ["peaux_brutes", "chimie_tannage"]


# ------------------------------------------------------------ pipeline et audit indépendant
@pytest.fixture(scope="module")
def run(tmp_path_factory):
    generate.main()
    out = tmp_path_factory.mktemp("s3")
    r = pipeline.run(out=out, docs=out / "docs")
    return r, out, json.loads((out / "docs" / "data.json").read_text())


def test_generator_errors_are_all_found(run):
    r, *_ = run
    truth = json.loads((generate.RAW / "_verite_achats.json").read_text())
    trouves = {(a.tannerie, a.mois, a.type) for a in r["scope3"]["anomalies"]}
    assert trouves == {(t["tannerie"], t["mois"], t["type"]) for t in truth}


def test_shipped_defaults_quantify_only_transport(run):
    r, _, data = run
    k = data["summary"]["scope3"]
    assert k["matiere_t"] is None and k["facteurs_a_renseigner"] == 6  # aucune valeur de matière inventée
    assert k["couverture_physique"] == 0 and k["couverture_monetaire"] == 0
    assert k["total_t"] == k["transport_t"] > 0


def test_independent_recomputation_of_transport(run):
    """Recalcul en Python pur depuis achats.csv, facteurs.csv et les relevés : mêmes tonnages, mêmes km, mêmes totaux."""
    r, out, data = run
    f = {x["categorie"]: float(x["facteur"]) for x in csv.DictReader(open(S.FACTEURS, encoding="utf-8"))
         if x["methode"] == "transport"}
    tot, par_cat = defaultdict(float), defaultdict(float)
    for x in csv.DictReader(open(generate.RAW / "achats.csv", encoding="utf-8")):
        try:
            q, d = float(x["quantite_t"]), float(x["distance_km"])
        except ValueError:
            continue
        if q <= 0 or x["mode_transport"] not in f or not ("2025-11-01" <= x["mois"] <= "2026-10-01"):
            continue
        e = q * d * f[x["mode_transport"]] / 1000
        tot[x["tannerie"]] += e
        par_cat[x["categorie"]] += e
    for t in data["scope3"]["tanneries"]:
        assert t["transport_t"] == pytest.approx(tot[t["code"]], abs=1e-3)
    for c in data["scope3"]["categories"]:
        assert c["emis_transport_t"] == pytest.approx(par_cat[c["categorie"]], abs=0.06)
    assert data["summary"]["scope3"]["total_t"] == pytest.approx(sum(tot.values()), abs=0.1)


def test_powerbi_and_excel_outputs(run):
    from openpyxl import load_workbook

    _, out, _ = run
    rows = list(csv.DictReader(open(out / "powerbi" / "fait_achats.csv", encoding="utf-8")))
    assert len(rows) == 613 and {"emis_matiere_t", "emis_transport_t", "methode_matiere"} <= set(rows[0])
    assert (out / "powerbi" / "facteurs_achats.csv").exists()
    assert "Scope 3 achats" in load_workbook(out / "scorecard_fournisseurs.xlsx").sheetnames
    assert "Scope 3 achats (t)" in (out / "powerbi" / "mesures.dax").read_text(encoding="utf-8")


def test_filled_factors_flow_through_the_whole_chain(tmp_path):
    generate.main()
    f = tmp_path / "facteurs.csv"
    rows = ["categorie,methode,unite,facteur,source,version,annee,statut"]
    rows += [f"{m},transport,kgCO2e/t.km,{v},test,1,2026,test" for m, v in TRANSPORT.items()]
    rows += [f"{c},physique,kgCO2e/t,100,test,1,2026,test" for c in ("peaux_brutes", "chimie_tannage")]
    rows += ["chimie_finition,monetaire,kgCO2e/k€,50,test,1,2026,test"]
    f.write_text("\n".join(rows), encoding="utf-8")
    r = pipeline.run(out=tmp_path / "o", docs=tmp_path / "d", facteurs=f)
    k = r["summary"]["scope3"]
    assert k["matiere_t"] > 0 and k["couverture_physique"] > 0.8 and k["couverture_monetaire"] > 0
    assert k["couverture_physique"] + k["couverture_monetaire"] == pytest.approx(1.0, abs=1e-3)
    json.loads((tmp_path / "d" / "data.json").read_text())  # JSON valide


def test_pipeline_without_purchases_file(tmp_path):
    generate.main()
    raw = tmp_path / "raw"
    shutil.copytree(generate.RAW, raw)
    (raw / "achats.csv").unlink()
    r = pipeline.run(out=tmp_path / "o", docs=tmp_path / "d", raw=raw)
    assert r["scope3"] is None and "scope3" not in r["summary"]
    assert A.PERIODE


def test_dashboard_lines_match_totals(run):
    """Le calculateur du tableau de bord part des lignes agrégées : leur somme doit retrouver les totaux du pipeline."""
    _, _, data = run
    q = data["scope3"]
    assert sum(x["transport_t"] or 0 for x in q["lignes"]) == pytest.approx(data["summary"]["scope3"]["transport_t"], abs=0.5)
    for t in q["tanneries"]:
        assert sum(x["depense_eur"] for x in q["lignes"] if x["tannerie"] == t["code"]) == pytest.approx(t["depense_eur"], abs=1)
        assert t["scope12_t"] > 0
