#!/usr/bin/env python3
"""
Serveur d'inventaire pour Raspberry Pi (réseau local).

- Reçoit les saisies des téléphones (appli Inventaire) : POST /api/saisies
- Page web de suivi : http://<ip-du-pi>:5000/
- Exports CSV (séparateur ';', lisibles dans Excel) : totaux et détail
- Plusieurs inventaires successifs : bouton "Nouvel inventaire" sur la page

Base de données : inventaire.db (SQLite) à côté de ce script.
"""
import csv
import io
import os
import sqlite3
from datetime import datetime

from flask import Flask, Response, g, jsonify, redirect, render_template_string, request, url_for

DOSSIER = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("INVENTAIRE_DB", os.path.join(DOSSIER, "inventaire.db"))
PORT = int(os.environ.get("INVENTAIRE_PORT", "5000"))

app = Flask(__name__)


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
        except (KeyError, ValueError, TypeError):
            continue
        if not ident or not ref:
            continue
        # Même id renvoyé = même saisie : comptée une seule fois, mise à jour si elle a été corrigée
        cur = db().execute(
            "INSERT INTO saisies (id, inventaire, date, recu, reference, quantite, source, appareil) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET reference = excluded.reference, quantite = excluded.quantite",
            (ident, inv["id"], str(s.get("date", recu)), recu, ref, qte, str(s.get("source", "")), appareil),
        )
        n += cur.rowcount
    db().commit()
    return jsonify(ok=True, recues=n)


@app.delete("/api/saisies/<ident>")
def supprimer(ident):
    cur = db().execute("DELETE FROM saisies WHERE id = ?", (ident,))
    db().commit()
    if cur.rowcount == 0:
        return jsonify(ok=False, erreur="inconnue"), 404
    return jsonify(ok=True)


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
</style></head><body>
<header><h1>{{ inv.nom }}</h1><small>commencé le {{ inv.debut }} — page actualisée toutes les 10 s</small></header>
<main>
 <div class="chiffres">
  <div class="carte"><b>{{ stats.refs }}</b>références</div>
  <div class="carte"><b>{{ stats.pieces }}</b>pièces</div>
  <div class="carte"><b>{{ stats.saisies }}</b>saisies</div>
  <div class="carte"><b>{{ stats.appareils }}</b>téléphone(s)</div>
 </div>
 <div class="boutons">
  <a href="{{ url_for('export', inv_id=inv.id, genre='totaux') }}">⬇ CSV totaux</a>
  <a href="{{ url_for('export', inv_id=inv.id, genre='detail') }}" class="secondaire">⬇ CSV détail</a>
  <form class="nouveau" method="post" action="{{ url_for('nouveau') }}"
        onsubmit="var n=prompt('Nom du nouvel inventaire ?','Inventaire du {{ aujourdhui }}'); if(!n) return false; this.nom.value=n;">
   <input type="hidden" name="nom"><button class="secondaire">Nouvel inventaire</button>
  </form>
 </div>
 <div class="cols">
  <div><h3>Totaux par référence</h3>
   <table><tr><th>Référence</th><th>Quantité</th><th>Saisies</th></tr>
   {% for t in totaux %}<tr><td>{{ t.reference }}</td><td class="n">{{ t.total }}</td><td class="n">{{ t.nb }}</td></tr>
   {% else %}<tr><td colspan="3">Aucune saisie pour l'instant</td></tr>{% endfor %}
   </table></div>
  <div><h3>Dernières saisies</h3>
   <table><tr><th>Heure</th><th>Référence</th><th>Qté</th><th>Téléphone</th></tr>
   {% for s in dernieres %}<tr><td>{{ s.date[11:] }}</td><td>{{ s.reference }}</td><td class="n">{{ s.quantite }}</td><td>{{ s.appareil }}</td></tr>
   {% endfor %}
   </table></div>
 </div>
 {% if anciens %}<h3>Inventaires précédents</h3>
 <table><tr><th>Nom</th><th>Début</th><th>Saisies</th><th>Exports</th></tr>
 {% for a in anciens %}<tr><td>{{ a.nom }}</td><td>{{ a.debut }}</td><td class="n">{{ a.nb }}</td>
  <td><a href="{{ url_for('export', inv_id=a.id, genre='totaux') }}">totaux</a> ·
      <a href="{{ url_for('export', inv_id=a.id, genre='detail') }}">détail</a></td></tr>{% endfor %}
 </table>{% endif %}
</main></body></html>"""


@app.get("/")
def accueil():
    inv = inventaire_actif()
    stats = db().execute(
        "SELECT COUNT(DISTINCT reference) refs, COALESCE(SUM(quantite),0) pieces, COUNT(*) saisies, "
        "COUNT(DISTINCT appareil) appareils FROM saisies WHERE inventaire = ?",
        (inv["id"],),
    ).fetchone()
    totaux = db().execute(
        "SELECT reference, SUM(quantite) total, COUNT(*) nb FROM saisies WHERE inventaire = ? "
        "GROUP BY reference ORDER BY reference",
        (inv["id"],),
    ).fetchall()
    dernieres = db().execute(
        "SELECT * FROM saisies WHERE inventaire = ? ORDER BY recu DESC, date DESC LIMIT 30", (inv["id"],)
    ).fetchall()
    anciens = db().execute(
        "SELECT i.*, (SELECT COUNT(*) FROM saisies s WHERE s.inventaire = i.id) nb "
        "FROM inventaires i WHERE actif = 0 ORDER BY id DESC"
    ).fetchall()
    return render_template_string(
        PAGE, inv=inv, stats=stats, totaux=totaux, dernieres=dernieres, anciens=anciens,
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
    if inv is None or genre not in ("totaux", "detail"):
        return "Introuvable", 404
    sortie = io.StringIO()
    w = csv.writer(sortie, delimiter=";", lineterminator="\r\n")
    if genre == "totaux":
        w.writerow(["reference", "quantite_totale", "nb_saisies"])
        for r in db().execute(
            "SELECT reference, SUM(quantite), COUNT(*) FROM saisies WHERE inventaire = ? "
            "GROUP BY reference ORDER BY reference", (inv_id,)
        ):
            w.writerow(list(r))
    else:
        w.writerow(["date", "reference", "quantite", "source", "telephone", "recu"])
        for r in db().execute(
            "SELECT date, reference, quantite, source, appareil, recu FROM saisies "
            "WHERE inventaire = ? ORDER BY date", (inv_id,)
        ):
            w.writerow(list(r))
    nom = f"{inv['nom']}_{genre}".replace(" ", "_").replace("/", "-")
    return Response(
        "﻿" + sortie.getvalue(),  # BOM : accents corrects dans Excel
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{nom}.csv"'},
    )


initialiser()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
