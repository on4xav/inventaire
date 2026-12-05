#!/usr/bin/env python3
"""
Serveur d'inventaire pour Raspberry Pi (réseau local).

- Reçoit les saisies des téléphones (appli Inventaire) : POST /api/saisies
- Page web de suivi : http://<ip-du-pi>:5000/
- Exports CSV (séparateur ';', lisibles dans Excel) : totaux et détail
- Plusieurs inventaires successifs : bouton "Nouvel inventaire" sur la page
- Photos des produits : dossier photos/ à côté du script, export en .zip

Base de données : inventaire.db (SQLite) à côté de ce script.
"""
import csv
import io
import os
import re
import sqlite3
import zipfile
from datetime import datetime

from flask import (Flask, Response, g, jsonify, redirect, render_template_string, request,
                   send_from_directory, url_for)

DOSSIER = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("INVENTAIRE_DB", os.path.join(DOSSIER, "inventaire.db"))
PORT = int(os.environ.get("INVENTAIRE_PORT", "5000"))
PHOTOS = os.environ.get("INVENTAIRE_PHOTOS", os.path.join(DOSSIER, "photos"))
os.makedirs(PHOTOS, exist_ok=True)
ID_VALIDE = re.compile(r"[A-Za-z0-9-]{1,64}")

# Quantités converties en pièces :
#   gros carton = quantite × cartons_par_gros × par_carton ; carton = quantite × par_carton
GROS = "SUM(CASE WHEN unite = 'gros' THEN quantite ELSE 0 END)"
CARTONS = "SUM(CASE WHEN unite = 'carton' THEN quantite ELSE 0 END)"
VRAC = "SUM(CASE WHEN unite IN ('gros', 'carton') THEN 0 ELSE quantite END)"
PIECES_LIGNE = ("CASE WHEN unite = 'gros' THEN quantite * cartons_par_gros * par_carton "
                "WHEN unite = 'carton' THEN quantite * par_carton ELSE quantite END")
PIECES = f"SUM({PIECES_LIGNE})"
# Valorisation : pièces × prix unitaire (par pièce)
VALEUR = f"ROUND(SUM(({PIECES_LIGNE}) * prix), 2)"


def euros(v):
    """1234.5 → « 1 234,50 € »"""
    return f"{v or 0:,.2f} €".replace(",", " ").replace(".", ",")


def nombre_csv(v):
    """1234.5 → « 1234,50 » (Excel en français)"""
    return f"{v or 0:.2f}".replace(".", ",")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20 Mo par requête


def chemin_photo(ident):
    return os.path.join(PHOTOS, f"{ident}.jpg")


def ids_avec_photo():
    return {f[:-4] for f in os.listdir(PHOTOS) if f.endswith(".jpg")}


def nom_photo(reference, ident):
    return f"{re.sub(r'[^A-Za-z0-9._-]', '_', reference)[:40]}_{ident[:8]}.jpg"


# ---------------------------------------------------------------- base de données

def db():
    if "db" not in g:
        g.db = sqlite3.connect(BASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def fermer_db(_exc):
    c = g.pop("db", None)
    if c is not None:
        c.close()


def initialiser():
    c = sqlite3.connect(BASE)
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS inventaires (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            nom     TEXT NOT NULL,
            debut   TEXT NOT NULL,
            actif   INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS saisies (
            id          TEXT PRIMARY KEY,          -- identifiant unique créé par le téléphone
            inventaire  INTEGER NOT NULL REFERENCES inventaires(id),
            date        TEXT NOT NULL,             -- date de la saisie sur le téléphone
            recu        TEXT NOT NULL,             -- date de réception sur le Pi
            reference   TEXT NOT NULL,
            quantite    INTEGER NOT NULL,
            source      TEXT,
            appareil    TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_saisies_inv ON saisies(inventaire, reference);
        """
    )
    # Ajout de la colonne emplacement sur les bases créées avant cette version
    colonnes = [r[1] for r in c.execute("PRAGMA table_info(saisies)")]
    if "emplacement" not in colonnes:
        c.execute("ALTER TABLE saisies ADD COLUMN emplacement TEXT NOT NULL DEFAULT ''")
    if "unite" not in colonnes:
        c.execute("ALTER TABLE saisies ADD COLUMN unite TEXT NOT NULL DEFAULT 'piece'")
        c.execute("ALTER TABLE saisies ADD COLUMN par_carton INTEGER NOT NULL DEFAULT 0")
        c.execute("ALTER TABLE saisies ADD COLUMN sous_pieces INTEGER")
        colonnes.append("unite")
    if "cartons_par_gros" not in colonnes:
        c.execute("ALTER TABLE saisies ADD COLUMN cartons_par_gros INTEGER NOT NULL DEFAULT 0")
    if "categorie" not in colonnes:
        c.execute("ALTER TABLE saisies ADD COLUMN categorie TEXT NOT NULL DEFAULT ''")
        c.execute("ALTER TABLE saisies ADD COLUMN prix REAL NOT NULL DEFAULT 0")
    if c.execute("SELECT COUNT(*) FROM inventaires WHERE actif = 1").fetchone()[0] == 0:
        maintenant = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "INSERT INTO inventaires (nom, debut, actif) VALUES (?, ?, 1)",
            (f"Inventaire du {maintenant[:10]}", maintenant),
        )
    c.commit()
    c.close()


def inventaire_actif():
    return db().execute("SELECT * FROM inventaires WHERE actif = 1").fetchone()


# ---------------------------------------------------------------- API pour l'appli

@app.get("/api/ping")
def ping():
    inv = inventaire_actif()
    return jsonify(ok=True, inventaire=inv["nom"])


@app.post("/api/saisies")
def recevoir():
    donnees = request.get_json(force=True, silent=True) or {}
    appareil = str(donnees.get("appareil", ""))[:60]
    inv = inventaire_actif()
    recu = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    for s in donnees.get("saisies", []):
        try:
            ident = str(s["id"])
            ref = str(s["reference"]).strip()
            qte = int(s["quantite"])
            unite = s.get("unite") if s.get("unite") in ("gros", "carton") else "piece"
            par_carton = int(s.get("par_carton") or 0)
            par_gros = int(s.get("cartons_par_gros") or 0)
            sp = s.get("sous_pieces")
            sous_pieces = int(sp) if sp not in (None, "") else None
            categorie = str(s.get("categorie") or "").strip()[:60]
            prix = max(0.0, float(s.get("prix") or 0))
        except (KeyError, ValueError, TypeError):
            continue
        if not ident or not ref:
            continue
        # Même id renvoyé = même saisie : comptée une seule fois, mise à jour si elle a été corrigée
        cur = db().execute(
            "INSERT INTO saisies (id, inventaire, date, recu, reference, quantite, source, appareil, emplacement, "
            "unite, par_carton, sous_pieces, cartons_par_gros, categorie, prix) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET reference = excluded.reference, quantite = excluded.quantite, "
            "emplacement = excluded.emplacement, unite = excluded.unite, par_carton = excluded.par_carton, "
            "sous_pieces = excluded.sous_pieces, cartons_par_gros = excluded.cartons_par_gros, "
            "categorie = excluded.categorie, prix = excluded.prix",
            (ident, inv["id"], str(s.get("date", recu)), recu, ref, qte, str(s.get("source", "")), appareil,
             str(s.get("emplacement", "")).strip()[:60], unite, par_carton, sous_pieces, par_gros, categorie, prix),
        )
        n += cur.rowcount
    db().commit()
    return jsonify(ok=True, recues=n)


@app.delete("/api/saisies/<ident>")
def supprimer(ident):
    cur = db().execute("DELETE FROM saisies WHERE id = ?", (ident,))
    db().commit()
    if ID_VALIDE.fullmatch(ident) and os.path.exists(chemin_photo(ident)):
        os.remove(chemin_photo(ident))
    if cur.rowcount == 0:
        return jsonify(ok=False, erreur="inconnue"), 404
    return jsonify(ok=True)


@app.post("/api/photos/<ident>")
def recevoir_photo(ident):
    if not ID_VALIDE.fullmatch(ident):
        return jsonify(ok=False, erreur="id invalide"), 400
    if db().execute("SELECT 1 FROM saisies WHERE id = ?", (ident,)).fetchone() is None:
        return jsonify(ok=False, erreur="saisie inconnue"), 404
    donnees = request.get_data()
    if not donnees.startswith(b"\xff\xd8"):
        return jsonify(ok=False, erreur="pas un JPEG"), 400
    tmp = chemin_photo(ident) + ".tmp"
    with open(tmp, "wb") as f:
        f.write(donnees)
    os.replace(tmp, chemin_photo(ident))
    return jsonify(ok=True)


@app.get("/photo/<ident>.jpg")
def voir_photo(ident):
    if not ID_VALIDE.fullmatch(ident):
        return "Introuvable", 404
    return send_from_directory(PHOTOS, f"{ident}.jpg")


# ---------------------------------------------------------------- page web

PAGE = """<!doctype html>
<html lang="fr"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="10">
<title>Inventaire</title>
<style>
 body{font-family:system-ui,sans-serif;margin:0;background:#f4f6f9;color:#1d2733}
 header{background:#1F5FAD;color:#fff;padding:14px 18px}
 header h1{margin:0;font-size:20px} header small{opacity:.85}
 main{padding:14px 18px;max-width:1100px}
 .chiffres{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:14px}
 .carte{background:#fff;border-radius:8px;padding:10px 16px;box-shadow:0 1px 3px #0002}
 .carte b{display:block;font-size:24px}
 .boutons a,.boutons button{display:inline-block;margin:0 6px 8px 0;padding:8px 12px;border-radius:6px;
   background:#1F5FAD;color:#fff;text-decoration:none;border:0;font-size:14px;cursor:pointer}
 .boutons .secondaire{background:#fff;color:#1F5FAD;border:1px solid #1F5FAD}
 table{border-collapse:collapse;width:100%;background:#fff;margin-bottom:18px;box-shadow:0 1px 3px #0002}
 th,td{padding:6px 10px;border-bottom:1px solid #e3e7ee;text-align:left;font-size:14px}
 th{background:#e9eef6} td.n{text-align:right;font-variant-numeric:tabular-nums}
 .cols{display:grid;grid-template-columns:1fr 1fr;gap:18px} @media(max-width:800px){.cols{grid-template-columns:1fr}}
 form.nouveau{display:inline}
 img.mini{height:42px;width:56px;object-fit:cover;border-radius:4px;vertical-align:middle}
 form.filtre{margin-bottom:12px;font-size:15px} form.filtre select{font-size:15px;padding:4px}
</style></head><body>
<header><h1>{{ inv.nom }}{% if cat is not none %} — {{ cat or "(sans catégorie)" }}{% endif %}</h1><small>commencé le {{ inv.debut }} — page actualisée toutes les 10 s</small></header>
<main>
 <form class="filtre" method="get">Catégorie :
  <select name="categorie" onchange="this.form.submit()">
   <option value="*" {% if cat is none %}selected{% endif %}>Toutes</option>
   {% for c in categories %}<option value="{{ c }}" {% if cat == c %}selected{% endif %}>{{ c or "(sans catégorie)" }}</option>{% endfor %}
  </select></form>
 <div class="chiffres">
  <div class="carte"><b>{{ stats.refs }}</b>références</div>
  <div class="carte"><b>{{ stats.pieces }}</b>pièces</div>
  <div class="carte"><b>{{ euros(stats.valeur) }}</b>valeur du stock{% if stats.sans_prix %} ({{ stats.sans_prix }} saisie(s) sans prix){% endif %}</div>
  <div class="carte"><b>{{ stats.saisies }}</b>saisies</div>
  <div class="carte"><b>{{ stats.appareils }}</b>téléphone(s)</div>
 </div>
 <div class="boutons">
  <a href="{{ url_for('export', inv_id=inv.id, genre='totaux', categorie=filtre) }}">⬇ CSV totaux</a>
  <a href="{{ url_for('export', inv_id=inv.id, genre='categories', categorie=filtre) }}" class="secondaire">⬇ CSV par catégorie</a>
  <a href="{{ url_for('export', inv_id=inv.id, genre='emplacements', categorie=filtre) }}" class="secondaire">⬇ CSV par emplacement</a>
  <a href="{{ url_for('export', inv_id=inv.id, genre='detail', categorie=filtre) }}" class="secondaire">⬇ CSV détail</a>
  {% if stats_photos %}<a href="{{ url_for('export_photos', inv_id=inv.id) }}" class="secondaire">⬇ Photos ({{ stats_photos }})</a>{% endif %}
  <form class="nouveau" method="post" action="{{ url_for('nouveau') }}"
        onsubmit="var n=prompt('Nom du nouvel inventaire ?','Inventaire du {{ aujourdhui }}'); if(!n) return false; this.nom.value=n;">
   <input type="hidden" name="nom"><button class="secondaire">Nouvel inventaire</button>
  </form>
 </div>
 {% if par_cat|length > 1 or cat is none %}<h3>Par catégorie</h3>
 <table><tr><th>Catégorie</th><th>Références</th><th>Total pièces</th><th>Valeur</th><th>Saisies sans prix</th></tr>
 {% for c in par_cat %}<tr><td><a href="?categorie={{ c.categorie|urlencode }}">{{ c.categorie or "(sans catégorie)" }}</a></td><td class="n">{{ c.refs }}</td><td class="n">{{ c.pieces }}</td><td class="n"><b>{{ euros(c.valeur) }}</b></td><td class="n">{{ c.sans_prix or "" }}</td></tr>
 {% else %}<tr><td colspan="5">Aucune saisie pour l'instant</td></tr>{% endfor %}
 </table>{% endif %}
 <div class="cols">
  <div><h3>Totaux par référence</h3>
   <table><tr><th>Photo</th><th>Référence</th><th>Catégorie</th><th>Gros ctn</th><th>Cartons</th><th>Pièces vrac</th><th>Total pièces</th><th>Prix</th><th>Valeur</th></tr>
   {% for t in totaux %}<tr><td>{% if photo_ref.get(t.reference) %}<a href="{{ url_for('voir_photo', ident=photo_ref[t.reference]) }}" target="_blank"><img class="mini" src="{{ url_for('voir_photo', ident=photo_ref[t.reference]) }}" loading="lazy"></a>{% endif %}</td>
     <td>{{ t.reference }}</td><td>{{ t.categorie }}</td><td class="n">{{ t.gros }}</td><td class="n">{{ t.cartons }}</td><td class="n">{{ t.vrac }}</td><td class="n"><b>{{ t.total }}</b></td><td class="n">{% if t.prix %}{{ euros(t.prix) }}{% endif %}</td><td class="n">{% if t.prix %}{{ euros(t.valeur) }}{% endif %}</td></tr>
   {% else %}<tr><td colspan="9">Aucune saisie pour l'instant</td></tr>{% endfor %}
   </table></div>
  <div><h3>Dernières saisies</h3>
   <table><tr><th>Heure</th><th>Référence</th><th>Emplacement</th><th>Qté</th><th>Téléphone</th><th></th></tr>
   {% for s in dernieres %}<tr><td>{{ s.date[11:] }}</td><td>{{ s.reference }}</td><td>{{ s.emplacement }}</td><td class="n">{% if s.unite == 'gros' %}{{ s.quantite }} gros × {{ s.cartons_par_gros }} × {{ s.par_carton }}{% elif s.unite == 'carton' %}{{ s.quantite }} ctn × {{ s.par_carton }}{% else %}{{ s.quantite }} pc{% if s.sous_pieces is not none %} + {{ s.sous_pieces }} s-p{% endif %}{% endif %}</td><td>{{ s.appareil }}</td>
     <td>{% if s.id in avec_photo %}<a href="{{ url_for('voir_photo', ident=s.id) }}" target="_blank">📷</a>{% endif %}</td></tr>
   {% endfor %}
   </table></div>
 </div>
 {% if anciens %}<h3>Inventaires précédents</h3>
 <table><tr><th>Nom</th><th>Début</th><th>Saisies</th><th>Exports</th></tr>
 {% for a in anciens %}<tr><td>{{ a.nom }}</td><td>{{ a.debut }}</td><td class="n">{{ a.nb }}</td>
  <td><a href="{{ url_for('export', inv_id=a.id, genre='totaux') }}">totaux</a> ·
      <a href="{{ url_for('export', inv_id=a.id, genre='detail') }}">détail</a> ·
      <a href="{{ url_for('export_photos', inv_id=a.id) }}">photos</a></td></tr>{% endfor %}
 </table>{% endif %}
</main></body></html>"""


def filtre_categorie():
    """?categorie=X : None = toutes (paramètre absent ou « * »), "" = sans catégorie."""
    c = request.args.get("categorie")
    return None if c is None or c == "*" else c


def condition(inv_id, cat):
    """Clause WHERE + paramètres pour un inventaire, éventuellement limité à une catégorie."""
    if cat is None:
        return "inventaire = ?", (inv_id,)
    return "inventaire = ? AND categorie = ?", (inv_id, cat)


@app.get("/")
def accueil():
    inv = inventaire_actif()
    cat = filtre_categorie()
    where, params = condition(inv["id"], cat)
    stats = db().execute(
        f"SELECT COUNT(DISTINCT reference) refs, COALESCE({PIECES},0) pieces, COUNT(*) saisies, "
        f"COUNT(DISTINCT appareil) appareils, COALESCE({VALEUR},0) valeur, "
        f"SUM(CASE WHEN prix > 0 THEN 0 ELSE 1 END) sans_prix FROM saisies WHERE {where}",
        params,
    ).fetchone()
    totaux = db().execute(
        f"SELECT reference, MAX(categorie) categorie, {GROS} gros, {CARTONS} cartons, {VRAC} vrac, {PIECES} total, "
        f"MAX(prix) prix, {VALEUR} valeur, COUNT(*) nb FROM saisies WHERE {where} "
        "GROUP BY reference ORDER BY reference",
        params,
    ).fetchall()
    par_cat = db().execute(
        f"SELECT categorie, COUNT(DISTINCT reference) refs, {PIECES} pieces, {VALEUR} valeur, "
        "SUM(CASE WHEN prix > 0 THEN 0 ELSE 1 END) sans_prix "
        f"FROM saisies WHERE {where} GROUP BY categorie ORDER BY categorie = '', categorie",
        params,
    ).fetchall()
    categories = [r[0] for r in db().execute(
        "SELECT DISTINCT categorie FROM saisies WHERE inventaire = ? ORDER BY categorie = '', categorie", (inv["id"],)
    )]
    dernieres = db().execute(
        f"SELECT * FROM saisies WHERE {where} ORDER BY recu DESC, date DESC LIMIT 30", params
    ).fetchall()
    anciens = db().execute(
        "SELECT i.*, (SELECT COUNT(*) FROM saisies s WHERE s.inventaire = i.id) nb "
        "FROM inventaires i WHERE actif = 0 ORDER BY id DESC"
    ).fetchall()
    avec_photo = ids_avec_photo()
    photo_ref, n_photos = {}, 0
    for r in db().execute(f"SELECT id, reference FROM saisies WHERE {where} ORDER BY date DESC", params):
        if r["id"] in avec_photo:
            n_photos += 1
            photo_ref.setdefault(r["reference"], r["id"])  # photo la plus récente de chaque référence
    return render_template_string(
        PAGE, inv=inv, stats=stats, totaux=totaux, dernieres=dernieres, anciens=anciens,
        avec_photo=avec_photo, photo_ref=photo_ref, stats_photos=n_photos,
        cat=cat, filtre=None if cat is None else cat, categories=categories, par_cat=par_cat, euros=euros,
        aujourdhui=datetime.now().strftime("%Y-%m-%d"),
    )


@app.post("/nouveau")
def nouveau():
    nom = (request.form.get("nom") or "").strip() or f"Inventaire du {datetime.now():%Y-%m-%d}"
    c = db()
    c.execute("UPDATE inventaires SET actif = 0")
    c.execute(
        "INSERT INTO inventaires (nom, debut, actif) VALUES (?, ?, 1)",
        (nom[:80], datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    c.commit()
    return redirect(url_for("accueil"))


@app.get("/export/<int:inv_id>/<genre>.csv")
def export(inv_id, genre):
    inv = db().execute("SELECT * FROM inventaires WHERE id = ?", (inv_id,)).fetchone()
    if inv is None or genre not in ("totaux", "detail", "emplacements", "categories"):
        return "Introuvable", 404
    cat = filtre_categorie()
    where, params = condition(inv_id, cat)
    sortie = io.StringIO()
    w = csv.writer(sortie, delimiter=";", lineterminator="\r\n")
    if genre == "totaux":
        w.writerow(["reference", "categorie", "gros_cartons", "cartons", "pieces_vrac", "total_pieces",
                    "prix_unitaire", "valeur", "nb_saisies"])
        for r in db().execute(
            f"SELECT reference, MAX(categorie), {GROS}, {CARTONS}, {VRAC}, {PIECES}, MAX(prix), {VALEUR}, COUNT(*) "
            f"FROM saisies WHERE {where} GROUP BY reference ORDER BY reference", params
        ):
            l = list(r)
            w.writerow(l[:6] + [nombre_csv(l[6]) if l[6] else "", nombre_csv(l[7]), l[8]])
        t = db().execute(f"SELECT {PIECES}, {VALEUR}, COUNT(*) FROM saisies WHERE {where}", params).fetchone()
        w.writerow(["", "TOTAL", "", "", "", t[0] or 0, "", nombre_csv(t[1]), t[2]])
    elif genre == "categories":
        w.writerow(["categorie", "nb_references", "total_pieces", "valeur", "saisies_sans_prix"])
        for r in db().execute(
            f"SELECT categorie, COUNT(DISTINCT reference), {PIECES}, {VALEUR}, "
            f"SUM(CASE WHEN prix > 0 THEN 0 ELSE 1 END) FROM saisies WHERE {where} "
            "GROUP BY categorie ORDER BY categorie = '', categorie", params
        ):
            w.writerow([r[0] or "(sans catégorie)", r[1], r[2], nombre_csv(r[3]), r[4]])
        t = db().execute(
            f"SELECT COUNT(DISTINCT reference), {PIECES}, {VALEUR}, SUM(CASE WHEN prix > 0 THEN 0 ELSE 1 END) "
            f"FROM saisies WHERE {where}", params
        ).fetchone()
        w.writerow(["TOTAL", t[0], t[1] or 0, nombre_csv(t[2]), t[3] or 0])
    elif genre == "emplacements":
        w.writerow(["emplacement", "reference", "gros_cartons", "cartons", "pieces_vrac", "total_pieces", "valeur"])
        for r in db().execute(
            f"SELECT emplacement, reference, {GROS}, {CARTONS}, {VRAC}, {PIECES}, {VALEUR} FROM saisies WHERE {where} "
            "GROUP BY emplacement, reference ORDER BY emplacement, reference", params
        ):
            l = list(r)
            w.writerow(l[:6] + [nombre_csv(l[6])])
    else:
        w.writerow(["date", "emplacement", "categorie", "reference", "unite", "quantite", "cartons_par_gros",
                    "pieces_par_carton", "total_pieces", "sous_pieces", "prix_unitaire", "valeur",
                    "source", "telephone", "recu", "photo"])
        avec_photo = ids_avec_photo()
        for r in db().execute(
            "SELECT date, emplacement, categorie, reference, "
            "CASE unite WHEN 'gros' THEN 'gros carton' WHEN 'carton' THEN 'carton' ELSE 'pièce' END, "
            "quantite, CASE WHEN unite = 'gros' THEN cartons_par_gros END, "
            "CASE WHEN unite IN ('gros', 'carton') THEN par_carton END, "
            f"{PIECES_LIGNE}, sous_pieces, prix, ({PIECES_LIGNE}) * prix, "
            f"source, appareil, recu, id FROM saisies WHERE {where} ORDER BY date", params
        ):
            l = list(r)
            ident = l.pop()
            prix, valeur = l[10], l[11]
            l[10] = nombre_csv(prix) if prix else ""
            l[11] = nombre_csv(valeur) if prix else ""
            w.writerow(l + [nom_photo(r["reference"], ident) if ident in avec_photo else ""])
    suffixe = "" if cat is None else "_" + (cat or "sans_categorie")
    nom = f"{inv['nom']}_{genre}{suffixe}".replace(" ", "_").replace("/", "-").replace('"', "")
    return Response(
        "﻿" + sortie.getvalue(),  # BOM : accents corrects dans Excel
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{nom}.csv"'},
    )


@app.get("/export/<int:inv_id>/photos.zip")
def export_photos(inv_id):
    inv = db().execute("SELECT * FROM inventaires WHERE id = ?", (inv_id,)).fetchone()
    if inv is None:
        return "Introuvable", 404
    avec_photo = ids_avec_photo()
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w", zipfile.ZIP_STORED) as z:  # JPEG déjà compressé
        for r in db().execute("SELECT id, reference FROM saisies WHERE inventaire = ?", (inv_id,)):
            if r["id"] in avec_photo:
                z.write(chemin_photo(r["id"]), nom_photo(r["reference"], r["id"]))
    nom = f"{inv['nom']}_photos".replace(" ", "_").replace("/", "-")
    return Response(tampon.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{nom}.zip"'})


initialiser()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
