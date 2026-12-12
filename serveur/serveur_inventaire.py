#!/usr/bin/env python3
"""
Serveur d'inventaire pour Raspberry Pi (réseau local).

- Reçoit les saisies des téléphones (appli Inventaire) : POST /api/saisies
- Page web de suivi : http://<ip-du-pi>:5000/
- Exports CSV (séparateur ';', lisibles dans Excel) : totaux et détail
- Plusieurs inventaires successifs : bouton "Nouvel inventaire" sur la page
- Photos des produits : dossier photos/ à côté du script, export en .zip
- Fiches articles (nom, catégorie, prix, conditionnement, emplacement habituel) modifiables
  sur la page « Articles » ; les téléphones les récupèrent automatiquement (GET /api/articles)
- Bouton « Mettre à jour » : git pull du dépôt puis redémarrage automatique du serveur
- Page « Maintenance » : logo affiché en haut à droite (dossier donnees/, hors git)
- Accueil : choix entre le point de vente (caisse) et l'inventaire
- Caisse (ébauche) : articles en tuiles, scan, ticket, encaissement, ticket imprimable, journal des ventes

Base de données : inventaire.db (SQLite) à côté de ce script.
"""
import csv
import hashlib
import hmac
import base64
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import shutil
import socket
import threading
import time
import unicodedata
import zipfile
from datetime import datetime, timedelta
from urllib.parse import quote
import html as html_mod
import urllib.parse
import urllib.request

from flask import (Flask, Response, g, jsonify, redirect, render_template_string, request,
                   send_file, send_from_directory, url_for)

DOSSIER = os.path.dirname(os.path.abspath(__file__))
DEPOT = os.path.dirname(DOSSIER)  # racine du dépôt git (serveur/ est dedans)
BASE = os.environ.get("INVENTAIRE_DB", os.path.join(DOSSIER, "inventaire.db"))
PORT = int(os.environ.get("INVENTAIRE_PORT", "5000"))
PHOTOS = os.environ.get("INVENTAIRE_PHOTOS", os.path.join(DOSSIER, "photos"))
os.makedirs(PHOTOS, exist_ok=True)
# Réglages et fichiers propres à l'installation (logo…), jamais écrasés par une mise à jour
DONNEES = os.environ.get("INVENTAIRE_DONNEES", os.path.join(DOSSIER, "donnees"))
os.makedirs(DONNEES, exist_ok=True)
LOGO_FORMATS = {"png", "jpg", "jpeg", "gif", "webp", "svg"}
LOGO_TAILLE_MAX = 2 * 1024 * 1024
PHOTOS_ARTICLES = os.path.join(DONNEES, "articles")
os.makedirs(PHOTOS_ARTICLES, exist_ok=True)
PHOTO_ARTICLE_MAX = 10 * 1024 * 1024
CODE_VALIDE = re.compile(r"[A-Za-z0-9.\-_/]{1,40}")

# ---------------------------------------------------------------- codes-barres EAN-13
_EAN_L = ["0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011"]
_EAN_G = ["0100111", "0110011", "0011011", "0100001", "0011101", "0111001", "0000101", "0010001", "0001001", "0010111"]
_EAN_R = ["1110010", "1100110", "1101100", "1000010", "1011100", "1001110", "1010000", "1000100", "1001000", "1110100"]
_EAN_PARITE = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"]


def ean13_controle(douze):
    """Chiffre de contrôle d'un EAN-13 à partir des 12 premiers chiffres."""
    s = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(douze))
    return str((10 - s % 10) % 10)


def est_ean13(code):
    return len(code) == 13 and code.isdigit() and ean13_controle(code[:12]) == code[12]


def ean13_svg(code, module=2, hauteur=70):
    """Dessin SVG d'un EAN-13 (barres + chiffres), sans bibliothèque externe."""
    if not est_ean13(code):
        return ""
    gauche = "".join((_EAN_L if p == "L" else _EAN_G)[int(c)] for p, c in zip(_EAN_PARITE[int(code[0])], code[1:7]))
    droite = "".join(_EAN_R[int(c)] for c in code[7:])
    motif = "101" + gauche + "01010" + droite + "101"
    longues = set(range(0, 3)) | set(range(45, 50)) | set(range(92, 95))  # barres de garde
    marge = 11 * module
    largeur = marge + 95 * module + 7 * module
    barres = []
    for i, b in enumerate(motif):
        if b == "1":
            h = hauteur + (8 if i in longues else 0)
            barres.append(f'<rect x="{marge + i * module}" y="0" width="{module}" height="{h}"/>')
    t = hauteur + 20
    x_g, x_d = marge + 3 * module, marge + 50 * module
    chiffres = (f'<text x="{marge - 4}" y="{t}" text-anchor="end">{code[0]}</text>'
                f'<text x="{x_g + 21 * module}" y="{t}" text-anchor="middle" letter-spacing="{module * 2.2}">{code[1:7]}</text>'
                f'<text x="{x_d + 21 * module}" y="{t}" text-anchor="middle" letter-spacing="{module * 2.2}">{code[7:]}</text>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {largeur} {t + 4}" width="{largeur}" height="{t + 4}" '
            f'font-family="monospace" font-size="{module * 8}" fill="#000">'
            f'<rect width="100%" height="100%" fill="#fff"/>{"".join(barres)}{chiffres}</svg>')


def prochain_code_interne():
    """Code EAN-13 interne suivant (plage 20…, réservée à l'usage interne d'un commerce)."""
    plus_grand = 0
    for (code,) in db().execute("SELECT code_barre FROM articles WHERE code_barre LIKE '20%'"):
        if est_ean13(code):
            plus_grand = max(plus_grand, int(code[2:12]))
    douze = "20" + str(plus_grand + 1).zfill(10)
    return douze + ean13_controle(douze)


def nom_photo_article(ref, ext):
    return hashlib.sha1(ref.encode("utf-8")).hexdigest()[:16] + "." + ext


def url_photo_article(nom):
    chemin = os.path.join(PHOTOS_ARTICLES, nom)
    if not nom or not os.path.exists(chemin):
        return None
    return f"/article-photo/{nom}?v={int(os.path.getmtime(chemin))}"
ID_VALIDE = re.compile(r"[A-Za-z0-9-]{1,64}")

# Quantités converties en pièces :
#   palette = quantite × par_palette × (cartons_par_gros, ou 1 pour une palette de cartons) × par_carton
#   gros carton = quantite × cartons_par_gros × par_carton ; carton = quantite × par_carton
PALETTES = "SUM(CASE WHEN unite = 'palette' THEN quantite ELSE 0 END)"
GROS = "SUM(CASE WHEN unite = 'gros' THEN quantite ELSE 0 END)"
CARTONS = "SUM(CASE WHEN unite = 'carton' THEN quantite ELSE 0 END)"
VRAC = "SUM(CASE WHEN unite IN ('palette', 'gros', 'carton') THEN 0 ELSE quantite END)"
PIECES_LIGNE = ("CASE WHEN unite = 'palette' THEN quantite * par_palette * "
                "(CASE WHEN cartons_par_gros > 0 THEN cartons_par_gros ELSE 1 END) * par_carton "
                "WHEN unite = 'gros' THEN quantite * cartons_par_gros * par_carton "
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
# Serveur local (jamais exposé à Internet) : jusqu'à 2 Go par envoi, pour pouvoir restaurer une sauvegarde
# avec ses photos ; les envois de photos et de CSV ont leurs propres limites plus basses.
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024 * 1024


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
    # Fiches articles (référentiel, gardé d'un inventaire à l'autre)
    nouvelle_table = c.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'articles'"
    ).fetchone()[0] == 0
    c.execute(
        """CREATE TABLE IF NOT EXISTS articles (
            reference        TEXT PRIMARY KEY,
            nom              TEXT NOT NULL DEFAULT '',
            categorie        TEXT NOT NULL DEFAULT '',
            prix             REAL NOT NULL DEFAULT 0,
            par_carton       INTEGER NOT NULL DEFAULT 0,
            cartons_par_gros INTEGER NOT NULL DEFAULT 0,
            emplacement      TEXT NOT NULL DEFAULT '',   -- emplacement habituel
            modifie          INTEGER NOT NULL DEFAULT 0  -- horodatage (ms) de la dernière modification
        )"""
    )
    # Liste des catégories (alimente les menus déroulants)
    c.execute("CREATE TABLE IF NOT EXISTS categories (nom TEXT PRIMARY KEY COLLATE NOCASE)")
    # Emplacements préparés (proposés sur les téléphones) + journal des renommages à leur transmettre
    c.execute("CREATE TABLE IF NOT EXISTS emplacements (nom TEXT PRIMARY KEY COLLATE NOCASE)")
    c.execute(
        """CREATE TABLE IF NOT EXISTS emplacements_renommages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ancien TEXT NOT NULL, nouveau TEXT NOT NULL)"""
    )
    # Articles supprimés : transmis aux téléphones pour qu'ils les retirent aussi
    c.execute("CREATE TABLE IF NOT EXISTS articles_supprimes (reference TEXT PRIMARY KEY, quand INTEGER NOT NULL)")
    c.execute(
        """CREATE TRIGGER IF NOT EXISTS article_recree AFTER INSERT ON articles
           BEGIN DELETE FROM articles_supprimes WHERE reference = NEW.reference; END"""
    )
    c.execute("INSERT OR IGNORE INTO categories (nom) SELECT DISTINCT categorie FROM saisies WHERE categorie != ''")
    colonnes_art = [r[1] for r in c.execute("PRAGMA table_info(articles)")]
    if "code_barre" not in colonnes_art:
        c.execute("ALTER TABLE articles ADD COLUMN code_barre TEXT NOT NULL DEFAULT ''")
    if "photo" not in colonnes_art:
        c.execute("ALTER TABLE articles ADD COLUMN photo TEXT NOT NULL DEFAULT ''")
    if "prix_vente" not in colonnes_art:
        c.execute("ALTER TABLE articles ADD COLUMN prix_vente REAL NOT NULL DEFAULT 0")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_code_barre ON articles(code_barre) WHERE code_barre != ''")
    # Point de vente : ventes et lignes de ticket
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS ventes (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            date         TEXT NOT NULL,
            total        REAL NOT NULL,
            paiement     TEXT NOT NULL,             -- especes, carte, virement
            recu         REAL,                      -- espèces reçues
            rendu        REAL,
            statut       TEXT NOT NULL DEFAULT 'ok' -- ok ou annulee
        );
        CREATE TABLE IF NOT EXISTS ventes_lignes (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            vente         INTEGER NOT NULL REFERENCES ventes(id),
            reference     TEXT NOT NULL,
            nom           TEXT NOT NULL DEFAULT '',
            quantite      INTEGER NOT NULL,
            prix_unitaire REAL NOT NULL,
            total         REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ventes_date ON ventes(date);
        CREATE TABLE IF NOT EXISTS reglages (cle TEXT PRIMARY KEY, valeur TEXT NOT NULL DEFAULT '');
        -- Mouvements de stock (en pièces) depuis le comptage de l'inventaire : ventes (-), annulations (+)
        CREATE TABLE IF NOT EXISTS mouvements (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            date        TEXT NOT NULL,
            inventaire  INTEGER NOT NULL,
            reference   TEXT NOT NULL,
            emplacement TEXT NOT NULL DEFAULT '',
            quantite    INTEGER NOT NULL,
            type        TEXT NOT NULL,          -- vente, annulation
            vente       INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_mouv_inv ON mouvements(inventaire, reference);
        -- Demandes de recomptage (stock négatif après une vente, ou demandées à la main)
        CREATE TABLE IF NOT EXISTS recomptages (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            reference   TEXT NOT NULL,
            emplacement TEXT NOT NULL DEFAULT '',
            demande     TEXT NOT NULL,
            motif       TEXT NOT NULL DEFAULT '',
            statut      TEXT NOT NULL DEFAULT 'ouvert',   -- ouvert, fait, resolu (par transfert), annule
            fait        TEXT
        );
        """
    )
    if "autre" not in [r[1] for r in c.execute("PRAGMA table_info(mouvements)")]:
        # Transferts : emplacement d'origine / de destination de l'autre côté du mouvement
        c.execute("ALTER TABLE mouvements ADD COLUMN autre TEXT NOT NULL DEFAULT ''")
    if "stock_min" not in [r[1] for r in c.execute("PRAGMA table_info(articles)")]:
        c.execute("ALTER TABLE articles ADD COLUMN stock_min INTEGER NOT NULL DEFAULT 0")
    if "recomptage" not in [r[1] for r in c.execute("PRAGMA table_info(saisies)")]:
        c.execute("ALTER TABLE saisies ADD COLUMN recomptage INTEGER NOT NULL DEFAULT 0")
    # Palettes : colis par palette (gros cartons s'il y en a, sinon cartons)
    if "par_palette" not in [r[1] for r in c.execute("PRAGMA table_info(saisies)")]:
        c.execute("ALTER TABLE saisies ADD COLUMN par_palette INTEGER NOT NULL DEFAULT 0")
    if "par_palette" not in [r[1] for r in c.execute("PRAGMA table_info(articles)")]:
        c.execute("ALTER TABLE articles ADD COLUMN par_palette INTEGER NOT NULL DEFAULT 0")
    # Taux de TVA par article (vide = taux par défaut des réglages) ; gardé sur chaque ligne de ticket
    if "taux_tva" not in [r[1] for r in c.execute("PRAGMA table_info(articles)")]:
        c.execute("ALTER TABLE articles ADD COLUMN taux_tva REAL")
    if "taux_tva" not in [r[1] for r in c.execute("PRAGMA table_info(ventes_lignes)")]:
        c.execute("ALTER TABLE ventes_lignes ADD COLUMN taux_tva REAL")
    # Site de chaque emplacement : magasin ou dépôt (choisi au lancement de l'appli d'inventaire)
    if "site" not in [r[1] for r in c.execute("PRAGMA table_info(emplacements)")]:
        c.execute("ALTER TABLE emplacements ADD COLUMN site TEXT NOT NULL DEFAULT 'depot'")
        caisse = c.execute("SELECT valeur FROM reglages WHERE cle = 'emplacement_caisse'").fetchone()
        if caisse and caisse[0]:
            c.execute("INSERT OR IGNORE INTO emplacements (nom) VALUES (?)", (caisse[0],))
            c.execute("UPDATE emplacements SET site = 'magasin' WHERE nom = ?", (caisse[0],))
    if nouvelle_table:
        # Première fois : on crée les fiches à partir des saisies déjà reçues (la plus récente l'emporte)
        maintenant_ms = int(time.time() * 1000)
        for r in c.execute(
            "SELECT reference, categorie, prix, MAX(par_carton), MAX(cartons_par_gros) FROM saisies "
            "GROUP BY reference"
        ).fetchall():
            c.execute(
                "INSERT OR IGNORE INTO articles (reference, categorie, prix, par_carton, cartons_par_gros, modifie) "
                "VALUES (?, ?, ?, ?, ?, ?)", (r[0], r[1] or "", r[2] or 0, r[3] or 0, r[4] or 0, maintenant_ms)
            )
    c.execute("INSERT OR IGNORE INTO categories (nom) SELECT DISTINCT categorie FROM articles WHERE categorie != ''")
    if c.execute("SELECT COUNT(*) FROM inventaires WHERE actif = 1").fetchone()[0] == 0:
        maintenant = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "INSERT INTO inventaires (nom, debut, actif) VALUES (?, ?, 1)",
            (f"Inventaire du {maintenant[:10]}", maintenant),
        )
    c.commit()
    c.close()


def cle_naturelle(s):
    """Tri naturel : A-2 avant A-10."""
    return [(0, int(m), "") if m.isdigit() else (1, 0, m) for m in re.findall(r"\d+|\D+", s.lower())]


def reglage(cle, defaut=""):
    r = db().execute("SELECT valeur FROM reglages WHERE cle = ?", (cle,)).fetchone()
    return r[0] if r else defaut


def ecrire_reglage(cle, valeur):
    db().execute("INSERT INTO reglages (cle, valeur) VALUES (?, ?) ON CONFLICT(cle) DO UPDATE SET valeur = excluded.valeur",
                 (cle, valeur))
    db().commit()


def stock_actuel(inv_id):
    """{(référence, emplacement): {"compte", "vendu", "transf", "mouv", "stock", "depuis"}} en pièces.

    compte = pièces comptées ; vendu = ventes/annulations (négatif) ; transf = transferts reçus/envoyés ;
    stock = compte + vendu + transf. Un recomptage remplace tout ce qui précède pour cet article à cet
    emplacement : on ne garde que les saisies et mouvements datés à partir du recomptage ("depuis")."""
    depuis = {}
    # recomptage > 0 : demande de recomptage (peut tenir en plusieurs saisies) ; -1 : « remplace l'ancien comptage »
    for r in db().execute("SELECT reference, emplacement, MIN(date) FROM saisies WHERE inventaire = ? AND recomptage != 0 "
                          "GROUP BY reference, emplacement, CASE WHEN recomptage > 0 THEN recomptage ELSE id END",
                          (inv_id,)):
        cle = (r[0], r[1])
        if r[2] > depuis.get(cle, ""):
            depuis[cle] = r[2]
    vide = lambda: {"compte": 0, "vendu": 0, "transf": 0, "recu": 0, "envoye": 0}
    res = {}
    for ref, empl, date, pieces in db().execute(
            f"SELECT reference, emplacement, date, {PIECES_LIGNE} FROM saisies WHERE inventaire = ?", (inv_id,)):
        if date >= depuis.get((ref, empl), ""):
            res.setdefault((ref, empl), vide())["compte"] += pieces or 0
    for ref, empl, date, q, genre in db().execute(
            "SELECT reference, emplacement, date, quantite, type FROM mouvements WHERE inventaire = ?", (inv_id,)):
        if date >= depuis.get((ref, empl), ""):
            v = res.setdefault((ref, empl), vide())
            v["transf" if genre == "transfert" else "vendu"] += q or 0
            if genre == "transfert":
                v["recu" if (q or 0) > 0 else "envoye"] += abs(q or 0)
    for cle, v in res.items():
        v["mouv"] = v["vendu"] + v["transf"]
        v["stock"] = v["compte"] + v["mouv"]
        v["depuis"] = depuis.get(cle)
    return res


def stock_a(inv_id, ref, empl):
    v = stock_actuel(inv_id).get((ref, empl))
    return v["stock"] if v else 0


def recomptages_ouverts():
    return db().execute("SELECT * FROM recomptages WHERE statut = 'ouvert' ORDER BY id").fetchall()


def demander_recomptage(ref, empl, motif):
    """Ouvre une demande de recomptage (une seule ouverte à la fois par article et emplacement)."""
    r = db().execute("SELECT id FROM recomptages WHERE reference = ? AND emplacement = ? AND statut = 'ouvert'",
                     (ref, empl)).fetchone()
    if r:
        return r[0], False
    cur = db().execute("INSERT INTO recomptages (reference, emplacement, demande, motif) VALUES (?, ?, ?, ?)",
                       (ref, empl, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), motif[:200]))
    return cur.lastrowid, True


def transferer(ref, source, destination, q):
    """Déplace q pièces de source vers destination. Renvoie (ok, message)."""
    if not ref or q <= 0:
        return False, "Article ou quantité invalide."
    if source == destination:
        return False, "L'emplacement d'origine et la destination sont identiques."
    inv = inventaire_actif()["id"]
    maintenant = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db().executemany("INSERT INTO mouvements (date, inventaire, reference, emplacement, quantite, type, autre) "
                     "VALUES (?, ?, ?, ?, ?, 'transfert', ?)",
                     [(maintenant, inv, ref, source, -q, destination), (maintenant, inv, ref, destination, q, source)])
    message = f"{q} pièce(s) de {ref} transférée(s) de « {source or '—'} » vers « {destination or '—'} »."
    stocks = stock_actuel(inv)
    s_dest = stocks.get((ref, destination), {}).get("stock", 0)
    if s_dest >= 0:  # le transfert explique le stock négatif : plus besoin de recompter
        db().execute("UPDATE recomptages SET statut = 'resolu', fait = ? WHERE reference = ? AND emplacement = ? "
                     "AND statut = 'ouvert' AND motif LIKE 'Stock négatif%'", (maintenant, ref, destination))
    s_src = stocks.get((ref, source), {}).get("stock", 0)
    if s_src < 0:
        demander_recomptage(ref, source, f"Stock négatif ({s_src}) après un transfert")
        message += f" ⚠ Le stock de « {source} » devient négatif ({s_src}) : recomptage demandé."
    db().commit()
    return True, message


def liste_emplacements(site=None):
    if site:
        return sorted((r[0] for r in db().execute("SELECT nom FROM emplacements WHERE site = ?", (site,))),
                      key=cle_naturelle)
    return sorted((r[0] for r in db().execute("SELECT nom FROM emplacements")), key=cle_naturelle)


def sites_emplacements():
    """{emplacement: 'magasin' | 'depot'} pour les téléphones et la page web."""
    return {r[0]: r[1] for r in db().execute("SELECT nom, site FROM emplacements")}


def site_valide(v, defaut="depot"):
    return v if v in ("magasin", "depot") else defaut


def harmoniser_categories():
    """Une catégorie écrite autrement sur un article (« Bougies Intérieures » / « Bougies intérieures »,
    accents, espaces) reprend le nom de la liste des catégories ; une catégorie inconnue y est ajoutée."""
    connues = {}
    for (nom,) in db().execute("SELECT nom FROM categories"):
        connues.setdefault(normaliser_entete(nom), nom)
    change = False
    for table in ("articles", "saisies"):
        for (cat,) in db().execute(f"SELECT DISTINCT categorie FROM {table} WHERE categorie != ''").fetchall():
            cle = normaliser_entete(cat)
            if cle not in connues:
                db().execute("INSERT OR IGNORE INTO categories (nom) VALUES (?)", (cat.strip(),))
                connues[cle] = cat.strip()
                change = True
            if connues[cle] != cat:
                db().execute(f"UPDATE {table} SET categorie = ? WHERE categorie = ?", (connues[cle], cat))
                if table == "articles":  # les téléphones reprennent la fiche corrigée
                    db().execute("UPDATE articles SET modifie = ? WHERE categorie = ?",
                                 (int(time.time() * 1000), connues[cle]))
                change = True
    if change:
        db().commit()


def liste_categories():
    harmoniser_categories()
    return [r[0] for r in db().execute("SELECT nom FROM categories ORDER BY nom COLLATE NOCASE")]


def menu(actif):
    """Barre de boutons commune à toutes les pages."""
    entrees = [("demarrage", "/", "🏠", "Accueil"), ("caisse", "/caisse", "🛒", "Caisse"),
               ("accueil", "/inventaire", "📦", "Inventaire"), ("stock", "/stock", "📊", "Stock"),
               ("transfert", "/transfert", "🔁", "Transfert"),
               ("articles", "/articles", "🏷️", "Articles"), ("rapport", "/rapport", "📑", "Rapport"),
               ("categories", "/categories", "🗂️", "Catégories"),
               ("emplacements", "/emplacements", "📍", "Emplacements"), ("maj", "/maj", "🔄", "Mise à jour"),
               ("maintenance", "/maintenance", "🛠️", "Maintenance")]
    html = ['<nav class="menu">']
    for cle, lien, icone, libelle in entrees:
        pastille = '<span class="pastille"></span>' if cle == "maj" and _maj["retard"] else ""
        html.append(f'<a href="{lien}" class="{"actif" if cle == actif else ""}">'
                    f'<span class="icone">{icone}</span>{libelle}{pastille}</a>')
    html.append("</nav>")
    return "".join(html)


LOGOS = {"logo": "logo de la société", "logo_magasin": "logo du magasin"}


def chemin_logo(quel="logo"):
    """Fichier du logo s'il y en a un (donnees/logo.<ext> ou donnees/logo_magasin.<ext>)."""
    for nom in os.listdir(DONNEES):
        base, _, ext = nom.rpartition(".")
        if base == quel and ext.lower() in LOGO_FORMATS:
            return os.path.join(DONNEES, nom)
    return None


def url_logo(quel="logo"):
    f = chemin_logo(quel)
    return f"/logo{'/magasin' if quel == 'logo_magasin' else ''}?v={int(os.path.getmtime(f))}" if f else None


CHAMPS_SOCIETE = [("nom", "Nom de la société", "ex. Cliteur SRL"), ("adresse", "Adresse", "Rue, numéro\nCode postal Ville"),
                  ("tva", "N° de TVA / d'entreprise", "BE 0xxx.xxx.xxx"), ("telephone", "Téléphone", ""),
                  ("email", "E-mail", ""), ("site", "Site web", "www.cliteur.be"), ("iban", "IBAN", "BE.. .... .... ....")]


TAUX_TVA_BELGES = [21, 12, 6, 0]
TAUX_BELGES_FLOAT = [21.0, 12.0, 6.0, 0.0]


def tva_defaut():
    try:
        return float(reglage("tva_defaut") or reglage("rapport_tva") or 21)
    except ValueError:
        return 21.0


def taux_de(article, defaut=None):
    """Taux de TVA d'un article (ou du défaut s'il n'en a pas)."""
    t = article["taux_tva"] if article is not None and "taux_tva" in article.keys() else None
    return t if t is not None else (tva_defaut() if defaut is None else defaut)


def fmt_taux(t):
    return f"{t:g}".replace(".", ",") + " %"


def societe():
    """Coordonnées de la société (Maintenance) : en-tête des rapports, tickets…"""
    return {cle: reglage("societe_" + cle) for cle, _, _ in CHAMPS_SOCIETE}


CHAMPS_MAGASIN = [("nom", "Nom du magasin", "ex. Cliteur — magasin"), ("adresse", "Adresse du magasin", "Rue, numéro\nCode postal Ville"),
                  ("telephone", "Téléphone du magasin", ""), ("email", "E-mail du magasin", ""),
                  ("horaires", "Heures d'ouverture", "Lu-Ve 9h-18h\nSa 9h-13h"),
                  ("message", "Message en bas du ticket", "Merci de votre visite !")]


def magasin_infos():
    """Coordonnées du magasin (Maintenance → Société) : tickets de caisse et rapport du magasin."""
    return {cle: reglage("magasin_" + cle) for cle, _, _ in CHAMPS_MAGASIN}


def logo_html():
    """Balise du logo pour l'en-tête (version dans l'adresse pour que le navigateur recharge un nouveau logo)."""
    f = chemin_logo()
    if not f:
        return ""
    return f'<img class="logo" src="/logo?v={int(os.path.getmtime(f))}" alt="Logo">'


def inventaire_actif():
    return db().execute("SELECT * FROM inventaires WHERE actif = 1").fetchone()


# ---------------------------------------------------------------- API pour l'appli

@app.get("/api/ping")
def ping():
    inv = inventaire_actif()
    return jsonify(ok=True, inventaire=inv["nom"], inventaire_id=inv["id"])


@app.get("/api/saisies/ids")
def api_saisies_ids():
    """Identifiants des saisies de l'inventaire en cours : le téléphone retire de sa liste celles qui n'y sont plus
    (stock remis à zéro, nouvel inventaire, anciens inventaires supprimés)."""
    inv = inventaire_actif()
    return jsonify(inventaire_id=inv["id"], inventaire=inv["nom"],
                   ids=[r[0] for r in db().execute("SELECT id FROM saisies WHERE inventaire = ?", (inv["id"],))])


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
            unite = s.get("unite") if s.get("unite") in ("palette", "gros", "carton") else "piece"
            par_palette = int(s.get("par_palette") or 0)
            par_carton = int(s.get("par_carton") or 0)
            par_gros = int(s.get("cartons_par_gros") or 0)
            sp = s.get("sous_pieces")
            sous_pieces = int(sp) if sp not in (None, "") else None
            categorie = str(s.get("categorie") or "").strip()[:60]
            prix = max(0.0, float(s.get("prix") or 0))
            recomptage = max(-1, int(s.get("recomptage") or 0))  # -1 = remplace les comptages précédents
        except (KeyError, ValueError, TypeError):
            continue
        if not ident or not ref:
            continue
        # Même id renvoyé = même saisie : comptée une seule fois, mise à jour si elle a été corrigée
        cur = db().execute(
            "INSERT INTO saisies (id, inventaire, date, recu, reference, quantite, source, appareil, emplacement, "
            "unite, par_carton, sous_pieces, cartons_par_gros, categorie, prix, recomptage, par_palette) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET reference = excluded.reference, quantite = excluded.quantite, "
            "emplacement = excluded.emplacement, unite = excluded.unite, par_carton = excluded.par_carton, "
            "sous_pieces = excluded.sous_pieces, cartons_par_gros = excluded.cartons_par_gros, "
            "categorie = excluded.categorie, prix = excluded.prix, recomptage = excluded.recomptage, "
            "par_palette = excluded.par_palette",
            (ident, inv["id"], str(s.get("date", recu)), recu, ref, qte, str(s.get("source", "")), appareil,
             str(s.get("emplacement", "")).strip()[:60], unite, par_carton, sous_pieces, par_gros, categorie, prix,
             recomptage, par_palette),
        )
        n += cur.rowcount
        if recomptage > 0:  # la demande de recomptage est satisfaite
            db().execute("UPDATE recomptages SET statut = 'fait', fait = ? WHERE id = ? AND statut = 'ouvert'",
                         (recu, recomptage))
        maj_article_depuis_telephone(ref, categorie, prix, par_carton, par_gros, par_palette)
        if categorie:
            db().execute("INSERT OR IGNORE INTO categories (nom) VALUES (?)", (categorie,))
    db().commit()
    return jsonify(ok=True, recues=n)


def maj_article_depuis_telephone(ref, categorie, prix, par_carton, par_gros, par_palette=0):
    """La fiche suit ce que le téléphone envoie (catégorie, prix, conditionnement connu)."""
    a = db().execute("SELECT * FROM articles WHERE reference = ?", (ref,)).fetchone()
    maintenant_ms = int(time.time() * 1000)
    if a is None:
        db().execute(
            "INSERT INTO articles (reference, categorie, prix, par_carton, cartons_par_gros, par_palette, modifie) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (ref, categorie, prix, par_carton, par_gros, par_palette, maintenant_ms)
        )
        return
    nouveau = {  # vide / 0 envoyé par un téléphone pas encore synchronisé : on garde la fiche
        "categorie": categorie or a["categorie"],
        "prix": prix or a["prix"],
        "par_carton": par_carton or a["par_carton"],
        "cartons_par_gros": par_gros or a["cartons_par_gros"],
        "par_palette": par_palette or a["par_palette"],
    }
    if any(a[k] != v for k, v in nouveau.items()):
        db().execute(
            "UPDATE articles SET categorie = ?, prix = ?, par_carton = ?, cartons_par_gros = ?, par_palette = ?, "
            "modifie = ? WHERE reference = ?",
            (nouveau["categorie"], nouveau["prix"], nouveau["par_carton"], nouveau["cartons_par_gros"],
             nouveau["par_palette"], maintenant_ms, ref),
        )


@app.get("/api/articles")
def api_articles():
    """Fiches articles modifiées depuis ?depuis=<ms> (toutes si absent), pour les téléphones."""
    try:
        depuis = int(request.args.get("depuis", "0"))
    except ValueError:
        depuis = 0
    lignes = db().execute(
        "SELECT * FROM articles WHERE modifie > ? ORDER BY modifie", (depuis,)
    ).fetchall()
    version = db().execute(
        "SELECT MAX((SELECT COALESCE(MAX(modifie), 0) FROM articles), "
        "(SELECT COALESCE(MAX(quand), 0) FROM articles_supprimes))").fetchone()[0]
    supprimes = [r[0] for r in db().execute("SELECT reference FROM articles_supprimes WHERE quand > ?", (depuis,))]
    try:
        depuis_ren = int(request.args.get("renommages_depuis", "0"))
    except ValueError:
        depuis_ren = 0
    renommages = [dict(r) for r in db().execute(
        "SELECT id, ancien, nouveau FROM emplacements_renommages WHERE id > ? ORDER BY id", (depuis_ren,))]
    return jsonify(version=version, articles=[dict(r) for r in lignes], supprimes=supprimes,
                   categories=liste_categories(),
                   recomptages=[{"id": r["id"], "reference": r["reference"], "emplacement": r["emplacement"],
                                 "demande": r["demande"], "motif": r["motif"],
                                 "site": site_de(r["emplacement"], reglage("emplacement_caisse"))} for r in recomptages_ouverts()],
                   emplacements=liste_emplacements(), sites=sites_emplacements(), renommages=renommages)


@app.post("/api/emplacements")
def api_emplacements():
    """Le téléphone envoie les emplacements qu'il a ajoutés / supprimés ; réponse : la liste complète."""
    d = request.get_json(force=True, silent=True) or {}
    sites = d.get("sites") if isinstance(d.get("sites"), dict) else {}
    for nom in d.get("suppressions", []):
        db().execute("DELETE FROM emplacements WHERE nom = ?", (str(nom).strip(),))
    for nom in d.get("ajouts", []):
        n = str(nom).strip()[:60]
        if n:
            db().execute("INSERT OR IGNORE INTO emplacements (nom, site) VALUES (?, ?)",
                         (n, site_valide(sites.get(str(nom)) or sites.get(n))))
    db().commit()
    return jsonify(ok=True, emplacements=liste_emplacements(), sites=sites_emplacements())


@app.delete("/api/saisies/<ident>")
def supprimer(ident):
    r = db().execute("SELECT recomptage FROM saisies WHERE id = ?", (ident,)).fetchone()
    cur = db().execute("DELETE FROM saisies WHERE id = ?", (ident,))
    if r and r[0] and r[0] > 0 and not db().execute("SELECT 1 FROM saisies WHERE recomptage = ?", (r[0],)).fetchone():
        # le recomptage a été effacé sur le téléphone : la demande redevient ouverte
        db().execute("UPDATE recomptages SET statut = 'ouvert', fait = NULL WHERE id = ? AND statut = 'fait'", (r[0],))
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
 :root{--bleu:#1F5FAD;--bleu-f:#163f78;--bleu-c:#e8f0fb;--fond:#eef2f7;--texte:#1b2430;--gris:#64748b;
   --bord:#e3e8ef;--orange:#E07A1F;--vert:#2E7D32;--rouge:#C62828;--ombre:0 1px 2px #0f172a0d,0 4px 14px #0f172a0f}
 *{box-sizing:border-box}
 body{font-family:"Segoe UI",Roboto,system-ui,-apple-system,sans-serif;margin:0;background:var(--fond);color:var(--texte);
   font-size:15px;line-height:1.45}
 a{color:var(--bleu)}
 /* ---- en-tête ---- */
 header{background:linear-gradient(135deg,#2468bd 0%,var(--bleu) 45%,var(--bleu-f) 100%);color:#fff;
   padding:18px max(18px,calc((100% - 1400px)/2)) 16px;box-shadow:0 2px 10px #0f172a26}
 header::after{content:"";display:block;clear:both}
 header h1{margin:0;font-size:24px;font-weight:700;letter-spacing:-.2px}
 header small{opacity:.8;font-size:13px}
 img.logo{float:right;max-height:70px;max-width:230px;margin:0 0 8px 18px;background:#fff;border-radius:12px;
   padding:6px 10px;box-shadow:0 2px 8px #0003}
 .menu{display:flex;gap:6px;flex-wrap:wrap;margin-top:14px}
 .menu a{position:relative;display:inline-flex;align-items:center;gap:6px;padding:8px 13px;border-radius:999px;
   background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.28);color:#fff;text-decoration:none;
   font-weight:600;font-size:14.5px;transition:background .15s,transform .15s}
 .menu a:hover{background:rgba(255,255,255,.24);transform:translateY(-1px)}
 .menu a.actif{background:#fff;color:var(--bleu);border-color:#fff;box-shadow:0 3px 10px #0f172a33}
 .menu .icone{font-size:16px;line-height:1}
 .menu .pastille{position:absolute;top:-3px;right:-3px;width:12px;height:12px;border-radius:50%;
   background:#FF9800;border:2px solid var(--bleu)}
 .bandeau{background:#FFF4D6;border-bottom:1px solid #EBCB75;padding:11px max(18px,calc((100% - 1400px)/2));font-size:15px}
 .bandeau a{font-weight:700;color:var(--bleu)}
 main{max-width:1400px;margin:0 auto;padding:22px 18px 40px}
 /* ---- chiffres ---- */
 .chiffres{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px;margin-bottom:18px}
 .carte{position:relative;background:#fff;border-radius:14px;padding:16px 18px 14px;box-shadow:var(--ombre);
   border-top:4px solid var(--bleu);overflow:hidden}
 .carte b{display:block;font-size:28px;font-weight:700;letter-spacing:-.5px;line-height:1.15}
 .carte span.lib{color:var(--gris);font-size:13px;text-transform:uppercase;letter-spacing:.4px;font-weight:600}
 .carte .ic{position:absolute;right:14px;top:12px;font-size:26px;opacity:.9}
 .carte .sous{display:block;color:var(--orange);font-size:12.5px;margin-top:3px}
 .carte.valeur{border-top-color:var(--vert)} .carte.valeur b{color:var(--vert)}
 .carte.pieces{border-top-color:var(--orange)} .carte.app{border-top-color:#7b61c9}
 /* ---- barre d'outils ---- */
 .outils{display:flex;flex-wrap:wrap;align-items:center;gap:10px;background:#fff;border-radius:14px;padding:12px 14px;
   box-shadow:var(--ombre);margin-bottom:22px}
 .outils .espace{flex:1}
 form.filtre{display:flex;align-items:center;gap:8px;margin:0;font-weight:600;color:var(--gris);font-size:14px}
 .boutons{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
 .boutons a,.boutons button{display:inline-flex;align-items:center;gap:6px;padding:9px 14px;border-radius:9px;
   background:var(--bleu);color:#fff;text-decoration:none;border:1px solid var(--bleu);font-size:14px;font-weight:600;
   cursor:pointer;font-family:inherit;transition:background .15s,box-shadow .15s}
 .boutons a:hover,.boutons button:hover{background:var(--bleu-f);box-shadow:0 2px 8px #1f5fad40}
 .boutons .secondaire{background:#fff;color:var(--bleu);border-color:#c9d6e8}
 .boutons .secondaire:hover{background:var(--bleu-c);box-shadow:none}
 form.nouveau{display:inline}
 /* ---- blocs et tableaux ---- */
 .bloc{background:#fff;border-radius:14px;box-shadow:var(--ombre);margin-bottom:22px;overflow:hidden}
 .form-transfert{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;padding:14px 18px}
 .form-transfert.grand select,.form-transfert.grand input{font-size:17px;min-height:46px}
 .sens{display:flex;gap:8px;padding:14px 18px 0;flex-wrap:wrap}
 .sites-stock{display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap}
 .sites-stock a{padding:10px 20px;border-radius:999px;background:#fff;box-shadow:var(--ombre);text-decoration:none;color:var(--bleu);font-weight:700;font-size:16px}
 .sites-stock a.actif{background:var(--bleu);color:#fff}
 .sens button{padding:10px 18px;border-radius:999px;border:1px solid #c9d6e8;background:#fff;color:var(--bleu);font-weight:700;
   font-size:15px;cursor:pointer;font-family:inherit}
 .sens button.actif{background:var(--bleu);color:#fff;border-color:var(--bleu)}
 .tr-dispo{padding:0 18px 16px;font-size:15.5px;min-height:20px}
 .form-transfert label{font-weight:700;font-size:13px;color:var(--gris)}
 .form-transfert select,.form-transfert input{margin-top:4px;min-height:40px}
 .deplacer{background:#fff8e6;border:1px solid #f0d48a;border-radius:10px;padding:10px 14px;margin:8px 0 4px;
   display:flex;flex-direction:column;gap:6px;max-width:520px}
 form.fiche .deplacer label.coche{display:flex;margin:0;font-weight:500;text-transform:none;letter-spacing:0;color:var(--texte);font-size:15px}
 form.fiche .deplacer input{width:auto;margin:0}
 .empl-ligne{margin:3px 0;white-space:nowrap} .calcul{font-size:12px;color:var(--gris);margin-left:4px}
 .bloc.alerte-rouge{border-left:6px solid var(--rouge)} .bloc.alerte-orange{border-left:6px solid var(--orange)}
 .bloc-titre{display:flex;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid var(--bord)}
 .bloc-titre h3{margin:0;font-size:17px}
 .compte{background:var(--bleu-c);color:var(--bleu);font-weight:700;font-size:12.5px;padding:2px 9px;border-radius:999px}
 .defile{overflow-x:auto}
 .bloc table{box-shadow:none;border-radius:0;margin:0}
 .cols{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1fr);gap:22px;align-items:start}
 .cols > .bloc{margin-bottom:22px}
 @media(max-width:1150px){.cols{grid-template-columns:1fr}}
 h3{font-size:17px}
 table{border-collapse:separate;border-spacing:0;width:100%;background:#fff;margin-bottom:22px;border-radius:12px;
   box-shadow:var(--ombre);overflow:hidden}
 th{background:#f7f9fc;color:var(--gris);font-size:12px;text-transform:uppercase;letter-spacing:.45px;font-weight:700;
   text-align:left;padding:10px 12px;border-bottom:1px solid var(--bord);white-space:nowrap}
 td{padding:10px 12px;border-bottom:1px solid #eef1f5;text-align:left;font-size:14.5px;vertical-align:middle}
 tr:last-child td{border-bottom:0}
 tbody tr:hover td,table tr:hover td{background:#f7faff}
 th.n,td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
 td.vide{color:#c0c8d2}
 td.ref{min-width:210px}
 .ref-code{font-weight:700;font-size:15px;white-space:nowrap}
 td.code{white-space:nowrap;font-weight:700}
 input.recherche{font-size:15px;padding:8px 12px;border:1px solid #c9d3df;border-radius:9px;min-width:240px;font-family:inherit}
 input.recherche:focus{outline:2px solid #1f5fad55;border-color:var(--bleu)}
 .boutons .danger{background:#fff;color:var(--rouge);border-color:#efc2c2}
 .boutons .danger:hover{background:#fdeeee;box-shadow:none}
 .nom{color:var(--gris);font-size:13px}
 a.lien{color:var(--bleu);text-decoration:none;font-weight:700} a.lien:hover{text-decoration:underline}
 .puce{display:inline-block;background:#f1f4f8;border:1px solid var(--bord);border-radius:999px;padding:2px 10px;
   font-size:13px;white-space:nowrap}
 .puce.cat{background:var(--bleu-c);border-color:#d3e1f5;color:var(--bleu);font-weight:600;text-decoration:none}
 .qte{font-weight:700}
 .part{height:6px;background:#eef2f7;border-radius:4px;overflow:hidden;margin-top:5px;min-width:80px}
 .part span{display:block;height:100%;background:linear-gradient(90deg,var(--vert),#5bb062);border-radius:4px}
 .total td{background:#f7f9fc;font-weight:700}
 .rien{padding:26px 18px;text-align:center;color:var(--gris)}
 img.mini{height:44px;width:58px;object-fit:cover;border-radius:8px;vertical-align:middle;box-shadow:0 1px 3px #0002}
 /* ---- formulaires et autres pages ---- */
 select{font-size:15px;padding:8px 10px;border:1px solid #c9d3df;border-radius:9px;background:#fff;font-family:inherit;color:var(--texte)}
 input,textarea{font-family:inherit}
 .cartes{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:14px;align-items:start}
 .carte-maint{background:#fff;border-radius:14px;padding:18px 20px;box-shadow:var(--ombre)}
 .carte-maint.zone-danger{border-top:5px solid var(--rouge)}
 /* Maintenance en tuiles : fermées = titre + résumé ; ouverte = pleine largeur */
 .cartes .carte-maint{padding:0;overflow:hidden;transition:box-shadow .15s}
 .cartes .carte-maint:not(.ouverte):hover{box-shadow:0 6px 18px #0f172a24}
 .cartes .carte-maint.ouverte{grid-column:1 / -1}
 .cartes.tuiles{align-items:stretch;grid-auto-flow:row dense}
 .cartes.tuiles .carte-maint:not(.ouverte){display:flex} .cartes.tuiles .carte-maint:not(.ouverte) .tete-maint{height:100%}
 .tete-maint{display:grid;grid-template-columns:1fr auto;grid-template-rows:auto auto;column-gap:10px;width:100%;
   text-align:left;background:none;border:0;padding:16px 18px;cursor:pointer;font-family:inherit;color:var(--texte)}
 .titre-maint{font-size:17px;font-weight:800}
 .resume-maint{grid-row:2;font-size:13.5px;color:var(--gris);margin-top:3px}
 .chevron{grid-row:1 / 3;grid-column:2;align-self:center;font-size:26px;color:var(--bleu);transition:transform .15s}
 .carte-maint.ouverte .chevron{transform:rotate(90deg)}
 .corps-maint{display:none;padding:0 20px 18px;border-top:1px solid var(--bord)}
 .corps-maint > :first-child{margin-top:14px}
 .carte-maint.ouverte .corps-maint{display:block}
 .infos-serveur{width:100%;border-collapse:collapse;font-size:14.5px}
 .infos-serveur th{text-align:left;color:var(--gris);font-weight:600;padding:7px 12px 7px 0;width:190px;vertical-align:top;
   text-transform:none;letter-spacing:0;background:none;font-size:14px}
 .infos-serveur td{padding:7px 0;border-bottom:1px solid #eef2f7}
 .jauge{display:inline-block;width:120px;height:9px;border-radius:9px;background:#e6ebf2;vertical-align:middle;margin-right:8px;overflow:hidden}
 .jauge span{display:block;height:100%;background:var(--bleu);border-radius:9px}
 .bloc-cle{margin-top:14px;padding:12px 14px;background:#f6f8fb;border-radius:10px;display:flex;flex-direction:column;gap:4px}
 #form-impr .soc-grille>div,#form-impr div[class^="si-"]{display:flex;flex-direction:column;gap:6px}
 #form-impr input:not([type=checkbox]),#form-impr select{padding:9px 12px;max-width:520px}
 #form-impr .coche{flex-direction:row}
 .soc-sous{margin:14px 0 10px;font-size:16px;color:var(--bleu);border-bottom:1px solid var(--bord);padding-bottom:6px}
 .soc-grille{display:grid;grid-template-columns:minmax(220px,1fr) minmax(260px,1.4fr);gap:28px;align-items:start}
 @media (max-width:760px){.soc-grille{grid-template-columns:1fr}}
 .liste-sauv{margin-top:10px;display:flex;flex-direction:column;gap:4px;font-size:14.5px}
 .carte-maint pre.code{background:#0f172a;color:#e2e8f0;border-radius:8px;padding:10px 12px;font-size:12.5px;
   white-space:pre-wrap;word-break:break-all;margin:8px 0}
 .carte-maint .lib{font-size:13px;font-weight:700;color:var(--gris);margin-top:4px}
 .pastille{font-weight:700;border-radius:999px;padding:3px 10px;font-size:14px}
 .pastille.ok{background:#e8f5e9;color:var(--vert)} .pastille.attente{background:#fff3e0;color:var(--orange)}
 .pastille.arret{background:#eef2f7;color:var(--gris)}
 .pile{display:flex;flex-direction:column;gap:8px;max-width:340px}
 .pile input[type=password]{padding:10px 12px;font-size:16px}
 .coche{display:flex;gap:8px;align-items:center;font-weight:600}
 .coche input{width:auto}
 .plein-rouge{background:var(--rouge)!important;color:#fff!important;padding:11px 14px!important;font-size:16px!important}
 .carte-maint h3{margin:0 0 6px;font-size:18px} .carte-maint p{margin:4px 0 10px}
 .carte-maint.avenir{background:transparent;box-shadow:none;border:2px dashed #c9d3df;color:#8a97a6}
 .apercu{display:flex;align-items:center;justify-content:center;height:110px;border:2px dashed #c9d3df;
   border-radius:10px;margin:10px 0;background:#f8fafc;color:#8a97a6}
 .apercu img{max-height:96px;max-width:90%}
 .ligne-cat{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
 .ligne-cat input{font-size:15px;padding:8px 10px;border:1px solid #c9d3df;border-radius:9px}
 .petit{padding:7px 12px;font-size:14px;border-radius:8px;border:1px solid var(--bleu);background:#fff;color:var(--bleu);
   cursor:pointer;font-weight:600;font-family:inherit}
 .petit:hover{background:var(--bleu-c)}
 .petit.rouge{border-color:var(--rouge);color:var(--rouge)} .petit.rouge:hover{background:#fdeeee}
 .petit.plein{background:var(--bleu);color:#fff} .petit.plein:hover{background:var(--bleu-f)}
 form.fiche{background:#fff;border-radius:14px;padding:6px 22px 22px;box-shadow:var(--ombre);max-width:640px}
 form.fiche label{display:block;margin:14px 0 4px;font-weight:700;font-size:13px;color:var(--gris);text-transform:uppercase;letter-spacing:.4px}
 form.fiche input,form.fiche select{font-size:16px;padding:9px 11px;width:100%;max-width:440px;border:1px solid #c9d3df;border-radius:9px}
 form.fiche input:focus,form.fiche select:focus,.ligne-cat input:focus{outline:2px solid #1f5fad55;border-color:var(--bleu)}
 form.fiche > button{display:block}
 .tuiles-accueil{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:22px;margin:16px 0 26px}
 .tuile-accueil{display:flex;flex-direction:column;gap:6px;padding:34px 30px;border-radius:20px;color:#fff;text-decoration:none;
   box-shadow:0 8px 26px #0f172a2e;transition:transform .15s,box-shadow .15s;min-height:240px}
 .tuile-accueil:hover{transform:translateY(-3px);box-shadow:0 14px 34px #0f172a3d}
 .tuile-accueil.caisse{background:linear-gradient(135deg,#2E7D32,#1b5e20)}
 .tuile-accueil.inventaire{background:linear-gradient(135deg,#2468bd,#163f78)}
 .tuile-accueil.mobile{background:linear-gradient(135deg,#7b3fa8,#4a2370)}
 .tuile-accueil .grande-ic{font-size:60px;line-height:1}
 .tuile-accueil b{font-size:30px;margin-top:8px} .tuile-accueil span{font-size:16px;opacity:.9}
 .tuile-accueil em{margin-top:auto;font-style:normal;background:rgba(255,255,255,.18);border-radius:999px;padding:6px 14px;
   align-self:flex-start;font-size:14px;font-weight:600}
 .raccourcis{display:flex;flex-wrap:wrap;gap:10px}
 .raccourcis a{background:#fff;border-radius:12px;padding:12px 16px;box-shadow:var(--ombre);text-decoration:none;font-weight:600;color:var(--texte)}
 .raccourcis a:hover{color:var(--bleu)}
 .fiche-grille{display:grid;grid-template-columns:minmax(0,640px) minmax(0,440px);gap:22px;align-items:start;margin-bottom:22px}
 @media(max-width:1150px){.fiche-grille{grid-template-columns:1fr}}
 .code-svg{background:#fff;border:1px solid var(--bord);border-radius:10px;padding:10px;text-align:center;overflow:auto}
 .code-svg svg{max-width:100%;height:auto}
 form.fiche button,.gros{margin-top:18px;padding:11px 20px;font-size:16px;border-radius:10px;border:0;
   background:var(--bleu);color:#fff;cursor:pointer;font-weight:600;font-family:inherit}
 .ok{background:#e6f5e9;border:1px solid #a6d6b0;padding:11px 15px;border-radius:10px;margin-bottom:14px}
 .barre-suppr{display:flex;flex-wrap:wrap;gap:10px;align-items:center;padding:12px 18px;border-top:1px solid var(--bord)}
 .barre-suppr input[type=password]{padding:8px 12px;font-size:15px;max-width:200px}
 .erreur{background:#fdeaea;border:1px solid #e8aaaa;padding:11px 15px;border-radius:10px;margin-bottom:14px}
 pre{background:#1b2430;color:#e9eef6;padding:12px;border-radius:10px;overflow:auto;font-size:13px}
 @media(max-width:640px){.chiffres{grid-template-columns:1fr 1fr;gap:10px} .carte{padding:12px 14px}
   .carte .ic{font-size:20px} img.logo{max-height:44px;max-width:120px;margin-left:10px}
   header h1{font-size:20px} .menu a{padding:8px 12px;font-size:14px} .carte b{font-size:24px}}
</style></head><body>
<header>{{ logo|safe }}<h1>{{ inv.nom }}{% if cat is not none %} — {{ cat or "(sans catégorie)" }}{% endif %}</h1>
 <small>commencé le {{ inv.debut }} · actualisé toutes les 10 s</small>
 {{ menu|safe }}</header>
{% if maj.retard %}<div class="bandeau">🔄 Une mise à jour du serveur est disponible ({{ maj.retard }} modification(s)).
 <a href="{{ url_for('page_maj') }}">Voir / installer</a></div>{% endif %}
<main>
 {% if message %}<div class="{{ 'erreur' if echec else 'ok' }}">{{ message }}</div>{% endif %}
 <div class="chiffres">
  <div class="carte"><span class="ic">🏷️</span><b>{{ stats.refs }}</b><span class="lib">références</span></div>
  <div class="carte pieces"><span class="ic">📦</span><b>{{ stats.pieces }}</b><span class="lib">pièces</span></div>
  <div class="carte valeur"><span class="ic">💶</span><b>{{ euros(stats.valeur) }}</b><span class="lib">valeur du stock</span>
   {% if stats.sans_prix %}<span class="sous">⚠ {{ stats.sans_prix }} saisie(s) sans prix</span>{% endif %}</div>
  <div class="carte"><span class="ic">✍️</span><b>{{ stats.saisies }}</b><span class="lib">saisies</span></div>
  <div class="carte app"><span class="ic">📱</span><b>{{ stats.appareils }}</b><span class="lib">téléphone(s)</span></div>
 </div>
 <div class="outils">
  <form class="filtre" method="get">Catégorie
   <select name="categorie" onchange="this.form.submit()">
    <option value="*" {% if cat is none %}selected{% endif %}>Toutes</option>
    {% for c in categories %}<option value="{{ c }}" {% if cat == c %}selected{% endif %}>{{ c or "(sans catégorie)" }}</option>{% endfor %}
   </select></form>
  <div class="boutons">
   <a href="{{ url_for('export', inv_id=inv.id, genre='totaux', categorie=filtre) }}">⬇ Totaux</a>
   <a href="{{ url_for('export', inv_id=inv.id, genre='categories', categorie=filtre) }}" class="secondaire">⬇ Par catégorie</a>
   <a href="{{ url_for('export', inv_id=inv.id, genre='emplacements', categorie=filtre) }}" class="secondaire">⬇ Par emplacement</a>
   <a href="{{ url_for('export', inv_id=inv.id, genre='detail', categorie=filtre) }}" class="secondaire">⬇ Détail</a>
   {% if stats_photos %}<a href="{{ url_for('export_photos', inv_id=inv.id) }}" class="secondaire">⬇ Photos ({{ stats_photos }})</a>{% endif %}
  </div>
  <span class="espace"></span>
  <div class="boutons">
   <form class="nouveau" method="post" action="{{ url_for('nouveau') }}"
         onsubmit="var n=prompt('Nom du nouvel inventaire ?','Inventaire du {{ aujourdhui }}'); if(!n) return false; this.nom.value=n;">
    <input type="hidden" name="nom"><button class="secondaire">＋ Nouvel inventaire</button>
   </form>
  </div>
 </div>
 <div class="cols">
  {% if par_cat|length > 1 or cat is none %}<section class="bloc"><div class="bloc-titre"><h3>Par catégorie</h3><span class="compte">{{ par_cat|length }}</span></div>
  <div class="defile"><table>
  <tr><th>Catégorie</th><th class="n">Références</th><th class="n">Pièces</th><th class="n">Valeur</th><th>Part de la valeur</th><th class="n">Sans prix</th></tr>
  {% for c in par_cat %}<tr><td><a class="puce cat" href="?categorie={{ c.categorie|urlencode }}">{{ c.categorie or "(sans catégorie)" }}</a></td>
   <td class="n">{{ c.refs }}</td><td class="n">{{ c.pieces }}</td><td class="n"><b>{{ euros(c.valeur) }}</b></td>
   <td>{% set pct = ((c.valeur or 0) / stats.valeur * 100) if stats.valeur else 0 %}<div class="part"><span style="width:{{ '%.0f'|format(pct) }}%"></span></div>
    <span class="nom">{{ '%.0f'|format(pct) }} %</span></td>
   <td class="n {{ '' if c.sans_prix else 'vide' }}">{{ c.sans_prix or "—" }}</td></tr>
  {% else %}<tr><td colspan="6" class="rien">Aucune saisie pour l'instant</td></tr>{% endfor %}
  </table></div></section>{% endif %}
  <section class="bloc"><div class="bloc-titre"><h3>Dernières saisies</h3><span class="compte">{{ dernieres|length }}</span></div>
   <div class="defile"><table>
   <tr><th>Heure</th><th>Article</th><th>Emplacement</th><th class="n">Quantité</th><th>Téléphone</th>{% if avec_photo %}<th></th>{% endif %}</tr>
   {% for s in dernieres %}<tr><td class="nom">{{ s.date[11:16] }}</td><td class="code">{{ s.reference }}</td>
    <td>{% if s.emplacement %}<span class="puce">📍 {{ s.emplacement }}</span>{% else %}<span class="vide">—</span>{% endif %}</td>
    <td class="n qte">{% if s.unite == 'palette' %}{{ s.quantite }} pal. × {{ s.par_palette }}{% if s.cartons_par_gros %} × {{ s.cartons_par_gros }}{% endif %} × {{ s.par_carton }}{% elif s.unite == 'gros' %}{{ s.quantite }} gros × {{ s.cartons_par_gros }} × {{ s.par_carton }}{% elif s.unite == 'carton' %}{{ s.quantite }} ctn × {{ s.par_carton }}{% else %}{{ s.quantite }} pc{% if s.sous_pieces is not none %} + {{ s.sous_pieces }} s-p{% endif %}{% endif %}</td>
    <td class="nom">{{ s.appareil }}</td>
    {% if avec_photo %}<td>{% if s.id in avec_photo %}<a href="{{ url_for('voir_photo', ident=s.id) }}" target="_blank">📷</a>{% endif %}</td>{% endif %}</tr>
   {% else %}<tr><td colspan="6" class="rien">En attente des premières saisies…</td></tr>{% endfor %}
   </table></div></section>
 </div>
  <section class="bloc"><div class="bloc-titre"><h3>Totaux par référence</h3><span class="compte">{{ totaux|length }}</span></div>
   <div class="defile"><table>
   <tr>{% if vignettes %}<th>Photo</th>{% endif %}<th>Article</th><th>Catégorie</th><th class="n">Palettes</th><th class="n">Gros ctn</th><th class="n">Cartons</th>
    <th class="n">Vrac</th><th class="n">Total pcs</th><th class="n">Prix</th><th class="n">Valeur</th></tr>
   {% for t in totaux %}<tr>
    {% if vignettes %}<td>{% if vignettes.get(t.reference) %}<a href="{{ vignettes[t.reference] }}" target="_blank"><img class="mini" src="{{ vignettes[t.reference] }}" loading="lazy"></a>{% endif %}</td>{% endif %}
    <td class="ref"><a class="lien ref-code" href="{{ url_for('article', ref=t.reference) }}" title="Modifier la fiche">{{ t.reference }}</a>
     {% if noms.get(t.reference) %}<div class="nom">{{ noms[t.reference] }}</div>{% endif %}</td>
    <td>{% if t.categorie %}<span class="puce">{{ t.categorie }}</span>{% endif %}</td>
    <td class="n {{ '' if t.palettes else 'vide' }}">{{ t.palettes or "—" }}</td>
    <td class="n {{ '' if t.gros else 'vide' }}">{{ t.gros or "—" }}</td>
    <td class="n {{ '' if t.cartons else 'vide' }}">{{ t.cartons or "—" }}</td>
    <td class="n {{ '' if t.vrac else 'vide' }}">{{ t.vrac or "—" }}</td>
    <td class="n"><b>{{ t.total }}</b></td>
    <td class="n {{ '' if t.prix else 'vide' }}">{{ euros(t.prix) if t.prix else "—" }}</td>
    <td class="n">{% if t.prix %}<b>{{ euros(t.valeur) }}</b>{% else %}<span class="vide">—</span>{% endif %}</td></tr>
   {% else %}<tr><td colspan="9" class="rien">Aucune saisie pour l'instant</td></tr>{% endfor %}
   </table></div></section>
 {% if anciens %}
 <section class="bloc" id="anciens"><div class="bloc-titre"><h3>Inventaires précédents</h3><span class="compte">{{ anciens|length }}</span></div>
  <form method="post" action="/inventaires/supprimer" id="form-anciens"
    onsubmit="const n = this.querySelectorAll('input[name=ids]:checked').length;
      if (!n) { alert('Cochez d\\'abord les inventaires à supprimer.'); return false; }
      return confirm('Supprimer définitivement ' + n + ' inventaire(s) et leurs saisies / photos ?\\nFaites un export avant si besoin.');">
  <div class="defile"><table>
  <tr><th style="width:34px"><input type="checkbox" title="Tout cocher"
     onclick="document.querySelectorAll('#form-anciens input[name=ids]').forEach(c => c.checked = this.checked)"></th>
   <th>Nom</th><th>Début</th><th class="n">Saisies</th><th>Exports</th></tr>
  {% for a in anciens %}<tr><td><input type="checkbox" name="ids" value="{{ a.id }}"></td>
   <td><b>{{ a.nom }}</b></td><td class="nom">{{ a.debut }}</td><td class="n">{{ a.nb }}</td>
   <td><a class="petit" style="text-decoration:none" href="{{ url_for('export', inv_id=a.id, genre='totaux') }}">⬇ Totaux</a>
       <a class="petit" style="text-decoration:none" href="{{ url_for('export', inv_id=a.id, genre='detail') }}">⬇ Détail</a>
       <a class="petit" style="text-decoration:none" href="{{ url_for('export_photos', inv_id=a.id) }}">⬇ Photos</a></td></tr>{% endfor %}
  </table></div>
  <div class="barre-suppr">
   {% if mdp_defini %}<input type="password" name="mdp" placeholder="Mot de passe" required autocomplete="current-password">{% endif %}
   <button class="petit rouge">🗑 Supprimer les inventaires cochés</button>
   <span class="nom">{% if mdp_defini %}Même mot de passe que la remise à zéro du stock.{% else %}Astuce : définissez un mot de passe dans
    <a class="lien" href="/maintenance">Maintenance</a> pour protéger cette suppression.{% endif %}
    L'inventaire en cours ne peut pas être supprimé ; les ventes sont gardées.</span>
  </div></form></section>{% endif %}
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


@app.get("/inventaire")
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
        f"SELECT reference, MAX(categorie) categorie, {PALETTES} palettes, {GROS} gros, {CARTONS} cartons, {VRAC} vrac, {PIECES} total, "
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
    categories = liste_categories() + [""]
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
    vignettes = {ref: url_for("voir_photo", ident=i) for ref, i in photo_ref.items()}
    for r in db().execute("SELECT reference, photo FROM articles WHERE photo != ''"):
        if r["reference"] not in vignettes:
            u = url_photo_article(r["photo"])
            if u:
                vignettes[r["reference"]] = u
    return render_template_string(
        PAGE, inv=inv, stats=stats, totaux=totaux, dernieres=dernieres, anciens=anciens,
        avec_photo=avec_photo, photo_ref=photo_ref, stats_photos=n_photos,
        vignettes={t["reference"]: vignettes[t["reference"]] for t in totaux if t["reference"] in vignettes},
        cat=cat, filtre=None if cat is None else cat, categories=categories, par_cat=par_cat, euros=euros,
        noms={r[0]: r[1] for r in db().execute("SELECT reference, nom FROM articles WHERE nom != ''")},
        maj=etat_maj(), menu=menu("accueil"), logo=logo_html(), mdp_defini=bool(reglage("mdp_stock")),
        message=request.args.get("ok") or request.args.get("err"), echec=bool(request.args.get("err")),
        aujourdhui=datetime.now().strftime("%Y-%m-%d"),
    )


@app.post("/inventaires/supprimer")
def inventaires_supprimer():
    if reglage("mdp_stock") and not mdp_correct(request.form.get("mdp") or ""):
        return redirect(url_for("accueil", err="Mot de passe incorrect : rien n'a été supprimé.") + "#anciens")
    actif = inventaire_actif()["id"]
    ids = [int(i) for i in request.form.getlist("ids") if i.isdigit() and int(i) != actif]
    n = photos = 0
    for inv_id in ids:
        for (ident,) in db().execute("SELECT id FROM saisies WHERE inventaire = ?", (inv_id,)).fetchall():
            if ID_VALIDE.fullmatch(ident) and os.path.exists(chemin_photo(ident)):
                os.remove(chemin_photo(ident))
                photos += 1
        db().execute("DELETE FROM saisies WHERE inventaire = ?", (inv_id,))
        db().execute("DELETE FROM mouvements WHERE inventaire = ?", (inv_id,))
        n += db().execute("DELETE FROM inventaires WHERE id = ? AND actif = 0", (inv_id,)).rowcount
    db().commit()
    return redirect(url_for("accueil", ok=f"{n} ancien(s) inventaire(s) supprimé(s) ✓"
                                          + (f" ({photos} photo(s) effacée(s))" if photos else "")))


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
        w.writerow(["reference", "categorie", "palettes", "gros_cartons", "cartons", "pieces_vrac", "total_pieces",
                    "prix_unitaire", "valeur", "nb_saisies"])
        for r in db().execute(
            f"SELECT reference, MAX(categorie), {PALETTES}, {GROS}, {CARTONS}, {VRAC}, {PIECES}, MAX(prix), {VALEUR}, "
            f"COUNT(*) FROM saisies WHERE {where} GROUP BY reference ORDER BY reference", params
        ):
            l = list(r)
            w.writerow(l[:7] + [nombre_csv(l[7]) if l[7] else "", nombre_csv(l[8]), l[9]])
        t = db().execute(f"SELECT {PIECES}, {VALEUR}, COUNT(*) FROM saisies WHERE {where}", params).fetchone()
        w.writerow(["", "TOTAL", "", "", "", "", t[0] or 0, "", nombre_csv(t[1]), t[2]])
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
        w.writerow(["emplacement", "reference", "palettes", "gros_cartons", "cartons", "pieces_vrac", "total_pieces",
                    "valeur"])
        for r in db().execute(
            f"SELECT emplacement, reference, {PALETTES}, {GROS}, {CARTONS}, {VRAC}, {PIECES}, {VALEUR} FROM saisies "
            f"WHERE {where} GROUP BY emplacement, reference ORDER BY emplacement, reference", params
        ):
            l = list(r)
            w.writerow(l[:7] + [nombre_csv(l[7])])
    else:
        w.writerow(["date", "emplacement", "categorie", "reference", "unite", "quantite", "colis_par_palette", "cartons_par_gros",
                    "pieces_par_carton", "total_pieces", "sous_pieces", "prix_unitaire", "valeur",
                    "source", "telephone", "recu", "photo"])
        avec_photo = ids_avec_photo()
        for r in db().execute(
            "SELECT date, emplacement, categorie, reference, "
            "CASE unite WHEN 'palette' THEN 'palette' WHEN 'gros' THEN 'gros carton' WHEN 'carton' THEN 'carton' "
            "ELSE 'pièce' END, quantite, CASE WHEN unite = 'palette' THEN par_palette END, "
            "CASE WHEN unite = 'gros' OR (unite = 'palette' AND cartons_par_gros > 0) THEN cartons_par_gros END, "
            "CASE WHEN unite IN ('palette', 'gros', 'carton') THEN par_carton END, "
            f"{PIECES_LIGNE}, sous_pieces, prix, ({PIECES_LIGNE}) * prix, "
            f"source, appareil, recu, id FROM saisies WHERE {where} ORDER BY date", params
        ):
            l = list(r)
            ident = l.pop()
            prix, valeur = l[11], l[12]
            l[11] = nombre_csv(prix) if prix else ""
            l[12] = nombre_csv(valeur) if prix else ""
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


# ---------------------------------------------------------------- fiches articles

ENTETE = """<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{titre}</title>""" + \
    PAGE[PAGE.index("<style>"):PAGE.index("</style>") + 8] + """</head><body>
<header>{logo}<h1>{titre}</h1>
 {nav}</header>
<main>"""

def entete(titre, actif):
    return ENTETE.replace("{titre}", titre).replace("{nav}", menu(actif)).replace("{logo}", logo_html())


PAGE_ARTICLES = """
 <style>
  /* En-tête, barre d'outils et titres des colonnes restent visibles pendant le défilement */
  @media (min-height:560px) {
   header{position:sticky;top:0;z-index:20}
   .colle{position:sticky;top:var(--h-entete,0px);z-index:15;background:var(--fond);margin:-12px 0 0;padding:12px 0}
   .colle .outils{margin-bottom:0}
   table.fixe{overflow:visible}
   table.fixe th{position:sticky;top:calc(var(--h-entete,0px) + var(--h-outils,0px));z-index:10;
     box-shadow:0 1px 0 var(--bord)}
  }
 </style>
 {% if message %}<div class="ok">{{ message }}</div>{% endif %}
 <div class="colle">
 <div class="outils">
  <form class="filtre" method="get">
   <input class="recherche" name="q" value="{{ q }}" placeholder="🔍 Rechercher (référence, nom)">
   Catégorie <select name="categorie" onchange="this.form.submit()">
    <option value="*" {% if cat is none %}selected{% endif %}>Toutes</option>
    {% for c in categories %}<option value="{{ c }}" {% if cat == c %}selected{% endif %}>{{ c or "(sans catégorie)" }}</option>{% endfor %}
   </select> <button class="petit">Filtrer</button></form>
  <span class="espace"></span>
  <div class="boutons"><button type="button" class="bascule-edition" id="bascule-edition">✎ Modifier dans le tableau</button>
   <a href="{{ url_for('article', ref='') }}">＋ Nouvel article</a>
   <form id="selection" method="post" action="/articles/supprimer" style="display:inline"
         onsubmit="var n=document.querySelectorAll('input[name=refs]:checked').length;
                   if(!n){alert('Cochez d\\'abord les articles à supprimer.');return false;}
                   return confirm('Supprimer définitivement '+n+' article(s) ?');">
    <button class="danger">🗑 Supprimer les articles cochés</button></form></div>
 </div>
 <form class="lot" id="lot" method="post" action="/articles/modifier-lot">
  <b>Pour les articles cochés :</b>
  <select name="champ" id="lot-champ">
   <option value="categorie">Catégorie</option><option value="emplacement">Emplacement habituel</option>
   <option value="prix_vente">Prix de vente</option><option value="prix">Prix d'achat</option>
   <option value="par_carton">Pièces par carton</option><option value="cartons_par_gros">Cartons par gros carton</option>
   <option value="par_palette">Colis par palette</option><option value="stock_min">Stock minimum</option>
   <option value="taux_tva">Taux de TVA</option>
  </select>
  <select name="valeur_taux_tva" class="lot-v" data-pour="taux_tva"><option value="">défaut ({{ fmt_taux(tva_defaut) }})</option>
   {% for t in taux_belges %}<option value="{{ t|int }}">{{ t|int }} %</option>{% endfor %}</select>
  <select name="valeur_categorie" class="lot-v" data-pour="categorie"><option value="">(aucune)</option>
   {% for c in categories if c %}<option value="{{ c }}">{{ c }}</option>{% endfor %}</select>
  <select name="valeur_emplacement" class="lot-v" data-pour="emplacement"><option value="">(aucun)</option>
   {% for e in emplacements %}<option value="{{ e }}">{{ e }}</option>{% endfor %}</select>
  <input name="valeur" class="lot-v" data-pour="autre" placeholder="valeur" style="width:110px" inputmode="decimal">
  <input type="hidden" name="retour" value="{{ request.full_path }}">
  <button class="petit plein">Appliquer</button>
  <span class="nom">Cochez des lignes (ou tout, case en haut à gauche).</span>
 </form>
 </div>
 <script>
 (function () {   // hauteurs réelles (le menu peut passer sur deux lignes, le logo varie)
   const h = document.querySelector('header'), o = document.querySelector('.colle'), r = document.documentElement.style;
   const maj = () => { r.setProperty('--h-entete', h.offsetHeight + 'px'); r.setProperty('--h-outils', o.offsetHeight + 'px'); };
   maj(); if (window.ResizeObserver) { const ro = new ResizeObserver(maj); ro.observe(h); ro.observe(o); }
   window.addEventListener('load', maj);
 })();
 </script>
 <table class="fixe"><tr><th><input type="checkbox" title="Tout cocher"
   onclick="document.querySelectorAll('input[name=refs]').forEach(function(c){c.checked=this.checked}.bind(this))"></th>
  <th class="ed-cache">Photo</th><th>Référence</th><th>Nom</th><th>Catégorie</th><th class="n">Prix achat</th><th class="n">Prix vente</th><th class="n">TVA</th><th>Conditionnement</th>
  <th>Emplacement habituel</th><th class="ed-seul n">Stock min.</th><th class="ed-cache">Compté (inventaire en cours)</th></tr>
 {% for a in liste %}<tr><td><input type="checkbox" name="refs" value="{{ a.reference }}" form="selection"></td>
  <td class="ed-cache">{% if photos.get(a.reference) %}<img class="mini" src="{{ photos[a.reference] }}" loading="lazy">{% endif %}</td>
  <td><a class="lien ref-code" href="{{ url_for('article', ref=a.reference) }}">{{ a.reference }}</a>
   {% if a.code_barre %}<div class="nom" style="font-family:monospace">▮▯▮ {{ a.code_barre }}</div>{% endif %}</td>
  <td><span class="aff">{{ a.nom }}</span><input class="ed" data-ref="{{ a.reference }}" data-champ="nom" value="{{ a.nom }}" style="min-width:150px"></td>
  <td><span class="aff">{% if a.categorie %}<span class="puce">{{ a.categorie }}</span>{% endif %}</span>
   <select class="ed" data-ref="{{ a.reference }}" data-champ="categorie"><option value="">(aucune)</option>
    {% for c in categories if c %}<option value="{{ c }}" {% if a.categorie == c %}selected{% endif %}>{{ c }}</option>{% endfor %}</select></td>
  <td class="n"><span class="aff">{% if a.prix %}{{ euros(a.prix) }}{% else %}<span class="vide">—</span>{% endif %}</span>
   <input class="ed num" data-ref="{{ a.reference }}" data-champ="prix" value="{{ ('%.4f'|format(a.prix)).rstrip('0').rstrip('.').replace('.', ',') if a.prix else '' }}" inputmode="decimal"></td>
  <td class="n"><span class="aff">{% if a.prix_vente %}<b>{{ euros(a.prix_vente) }}</b>{% else %}<span class="vide">—</span>{% endif %}</span>
   <input class="ed num" data-ref="{{ a.reference }}" data-champ="prix_vente" value="{{ ('%.2f'|format(a.prix_vente)).replace('.', ',') if a.prix_vente else '' }}" inputmode="decimal"></td>
  <td class="n"><span class="aff {{ '' if a.taux_tva is not none else 'nom' }}">{{ fmt_taux(a.taux_tva if a.taux_tva is not none else tva_defaut) }}</span>
   <select class="ed" data-ref="{{ a.reference }}" data-champ="taux_tva">
    <option value="" {% if a.taux_tva is none %}selected{% endif %}>défaut ({{ fmt_taux(tva_defaut) }})</option>
    {% for t in taux_belges %}<option value="{{ t|int }}" {% if a.taux_tva is not none and a.taux_tva == t %}selected{% endif %}>{{ t|int }} %</option>{% endfor %}</select></td>
  <td><span class="aff">{% if a.par_palette %}{{ a.par_palette }} {{ 'gros ctn' if a.cartons_par_gros else 'ctn' }}/pal. · {% endif %}{% if a.cartons_par_gros %}{{ a.cartons_par_gros }} ctn × {% endif %}{% if a.par_carton %}{{ a.par_carton }} pcs{% endif %}</span>
   <span class="ed cond"><label>pcs/ctn<input class="ed num petitnum" data-ref="{{ a.reference }}" data-champ="par_carton" value="{{ a.par_carton or '' }}" inputmode="numeric"></label>
    <label>ctn/gros<input class="ed num petitnum" data-ref="{{ a.reference }}" data-champ="cartons_par_gros" value="{{ a.cartons_par_gros or '' }}" inputmode="numeric"></label>
    <label>colis/pal<input class="ed num petitnum" data-ref="{{ a.reference }}" data-champ="par_palette" value="{{ a.par_palette or '' }}" inputmode="numeric"></label></span></td>
  <td><span class="aff">{{ a.emplacement }}</span>
   <select class="ed" data-ref="{{ a.reference }}" data-champ="emplacement"><option value="">(aucun)</option>
    {% for e in emplacements %}<option value="{{ e }}" {% if a.emplacement == e %}selected{% endif %}>{{ e }}</option>{% endfor %}
    {% if a.emplacement and a.emplacement not in emplacements %}<option value="{{ a.emplacement }}" selected>{{ a.emplacement }}</option>{% endif %}</select></td>
  <td class="ed-seul n"><input class="ed num petitnum" data-ref="{{ a.reference }}" data-champ="stock_min" value="{{ a.stock_min or '' }}" inputmode="numeric"></td>
  <td class="n ed-cache">{% if a.pieces is not none %}{{ a.pieces }} pcs{% else %}<span class="nom">pas encore</span>{% endif %}</td></tr>
 {% else %}<tr><td colspan="12">Aucun article{% if q or cat is not none %} pour ce filtre{% endif %}.</td></tr>{% endfor %}
 </table>
 <p class="nom">{{ liste|length }} article(s). Les fiches sont aussi créées automatiquement quand un téléphone envoie une saisie.
  <span class="ed-seul-inline">Mode modification : chaque case est enregistrée dès qu'on la quitte (vert = enregistré).
  Entrée = case du dessous.</span></p>
 <style>
  .ed, .ed-seul, .ed-seul-inline, .lot{display:none}
  body.edition .ed{display:inline-block} body.edition .aff{display:none}
  body.edition .ed-seul{display:table-cell} body.edition .ed-seul-inline{display:inline} body.edition .lot{display:flex}
  body.edition th.ed-seul{display:table-cell} body.edition .ed-cache{display:none}
  input.ed, select.ed{font:inherit;font-size:14px;padding:5px 7px;border:1px solid #c9d6e8;border-radius:7px;background:#fff;max-width:100%}
  input.ed.num{width:84px;text-align:right} input.ed.petitnum{width:58px}
  .cond{white-space:nowrap} .cond label{display:inline-flex;flex-direction:column;font-size:10.5px;color:var(--gris);margin-right:4px}
  .ed.ok{border-color:var(--vert);background:#e8f5e9;transition:background .6s} .ed.ko{border-color:var(--rouge);background:#fdecea}
  .ed.enregistre{border-color:var(--bleu)}
  .lot{gap:8px;align-items:center;flex-wrap:wrap;background:#fff;border-radius:12px;padding:10px 14px;margin-top:10px;box-shadow:var(--ombre)}
  .lot select,.lot input{font:inherit;font-size:14px;padding:6px 8px;border:1px solid #c9d6e8;border-radius:8px}
  .bascule-edition{font:inherit;font-weight:700;border:1px solid var(--bleu);background:#fff;color:var(--bleu);border-radius:10px;
    padding:9px 14px;cursor:pointer;margin-right:6px}
  body.edition .bascule-edition{background:var(--bleu);color:#fff}
 </style>
 <script>
 (function () {
   const corps = document.body, bouton = document.getElementById('bascule-edition');
   const memo = { get() { try { return localStorage.getItem('articles-edition') === '1'; } catch (e) { return false; } },
                  set(v) { try { localStorage.setItem('articles-edition', v ? '1' : '0'); } catch (e) {} } };
   function mode(actif) { corps.classList.toggle('edition', actif); memo.set(actif);
     bouton.textContent = actif ? '✔ Terminer les modifications' : '✎ Modifier dans le tableau';
     window.dispatchEvent(new Event('resize')); }
   bouton.addEventListener('click', () => mode(!corps.classList.contains('edition')));
   mode(memo.get());
   // enregistrement case par case
   document.querySelectorAll('.ed[data-champ]').forEach(el => {
     el.dataset.initial = el.value;
     const envoyer = async () => {
       if (el.value === el.dataset.initial) return;
       el.classList.remove('ok', 'ko'); el.classList.add('enregistre');
       try {
         const r = await fetch('/api/article/' + encodeURIComponent(el.dataset.ref) + '/champ', {method: 'POST',
           headers: {'Content-Type': 'application/json'}, body: JSON.stringify({champ: el.dataset.champ, valeur: el.value})});
         const d = await r.json();
         el.classList.remove('enregistre');
         if (!d.ok) throw new Error(d.erreur || 'erreur');
         if (d.valeur !== undefined && el.tagName === 'INPUT') el.value = d.valeur;
         el.dataset.initial = el.value; el.title = '';
         el.classList.add('ok'); setTimeout(() => el.classList.remove('ok'), 1500);
       } catch (e) { el.classList.remove('enregistre'); el.classList.add('ko'); el.title = e.message; }
     };
     el.addEventListener(el.tagName === 'SELECT' ? 'change' : 'blur', envoyer);
     if (el.tagName === 'INPUT') el.addEventListener('keydown', e => {
       if (e.key === 'Enter') {   // case du dessous, comme dans un tableur
         e.preventDefault();
         const tous = [...document.querySelectorAll('.ed[data-champ="' + el.dataset.champ + '"]')];
         const suivant = tous[tous.indexOf(el) + 1];
         if (suivant) { suivant.focus(); suivant.select && suivant.select(); } else el.blur();
       } else if (e.key === 'Escape') { el.value = el.dataset.initial; el.blur(); }
     });
   });
   // modification en lot
   const champ = document.getElementById('lot-champ');
   const majLot = () => document.querySelectorAll('.lot-v').forEach(v => {
     const pour = v.dataset.pour; v.style.display = (pour === champ.value || (pour === 'autre' && !['categorie', 'emplacement', 'taux_tva'].includes(champ.value))) ? '' : 'none'; });
   champ.addEventListener('change', majLot); majLot();
   document.getElementById('lot').addEventListener('submit', e => {
     const refs = [...document.querySelectorAll('input[name=refs]:checked')].map(c => c.value);
     if (!refs.length) { e.preventDefault(); alert('Cochez d’abord les articles à modifier.'); return; }
     if (!confirm('Modifier ' + refs.length + ' article(s) ?')) { e.preventDefault(); return; }
     refs.forEach(r => { const i = document.createElement('input'); i.type = 'hidden'; i.name = 'refs'; i.value = r; e.target.appendChild(i); });
   });
 })();
 </script>
</main></body></html>"""

PAGE_ARTICLE = """
 {% if erreur %}<div class="erreur">{{ erreur }}</div>{% endif %}
 {% if message %}<div class="ok">{{ message }}</div>{% endif %}
 <div class="fiche-grille">
 <form class="fiche" method="post">
  <label>Référence</label>
  {% if a.reference %}<input value="{{ a.reference }}" disabled><input type="hidden" name="reference" value="{{ a.reference }}">
  {% else %}<input name="reference" value="{{ saisie.reference or '' }}" required autofocus>{% endif %}
  <label>Nom / désignation</label><input name="nom" value="{{ a.nom }}">
  <label>Catégorie</label>
  <div class="ligne-cat">
   <select name="categorie" style="min-width:240px">
    <option value="" {% if not a.categorie %}selected{% endif %}>(aucune)</option>
    {% for c in categories %}<option value="{{ c }}" {% if a.categorie == c %}selected{% endif %}>{{ c }}</option>{% endfor %}
    {% if a.categorie and a.categorie not in categories %}<option value="{{ a.categorie }}" selected>{{ a.categorie }}</option>{% endif %}
   </select>
   <a class="lien" href="/categories">Gérer les catégories</a>
  </div>
  <label>Prix d'achat par pièce (€) — valorisation du stock</label><input name="prix" value="{{ prix_txt }}" inputmode="decimal" placeholder="0,00">
  <label>Prix de vente (€) — caisse</label><input name="prix_vente" value="{{ prix_vente_txt }}" inputmode="decimal" placeholder="0,00">
  <label>Taux de TVA</label>
  <select name="taux_tva" style="max-width:260px">
   <option value="" {% if a.taux_tva is none %}selected{% endif %}>Par défaut ({{ fmt_taux(tva_defaut) }})</option>
   {% for t in taux_belges %}<option value="{{ t|int }}" {% if a.taux_tva is not none and a.taux_tva == t %}selected{% endif %}>{{ t|int }} %</option>{% endfor %}
   {% if a.taux_tva is not none and a.taux_tva not in taux_belges %}<option value="{{ a.taux_tva }}" selected>{{ fmt_taux(a.taux_tva) }}</option>{% endif %}
  </select>
  <label>Pièces par carton</label><input name="par_carton" value="{{ a.par_carton or '' }}" inputmode="numeric">
  <label>Cartons par gros carton</label><input name="cartons_par_gros" value="{{ a.cartons_par_gros or '' }}" inputmode="numeric">
  <label>Colis par palette (gros cartons s'il y en a, sinon cartons)</label>
  <input name="par_palette" value="{{ a.par_palette or '' }}" inputmode="numeric" placeholder="vide = pas de palette">
  <label>Stock minimum au magasin (pièces) — alerte à la caisse</label>
  <input name="stock_min" value="{{ a.stock_min or '' }}" inputmode="numeric" placeholder="0 = pas d'alerte">
  <label>Emplacement habituel</label>
  <div class="ligne-cat">
   <select name="emplacement" id="empl-habituel" data-avant="{{ a.emplacement }}" style="min-width:240px">
    <option value="" {% if not a.emplacement %}selected{% endif %}>(aucun)</option>
    {% for e in emplacements %}<option value="{{ e }}" {% if a.emplacement == e %}selected{% endif %}>{{ e }}</option>{% endfor %}
    {% if a.emplacement and a.emplacement not in emplacements %}<option value="{{ a.emplacement }}" selected>{{ a.emplacement }}</option>{% endif %}
   </select>
   <a class="lien" href="/emplacements">Gérer les emplacements</a>
  </div>
  {% set en_stock = stock_art|selectattr("stock", "gt", 0)|list %}
  {% if en_stock %}<div id="deplacer" class="deplacer" style="display:none">
   <b>📦 Déplacer aussi le stock vers <span id="vers"></span> ?</b>
   <div class="nom">Changer l'emplacement habituel ne déplace pas les pièces. Cochez seulement si les pièces ont
    vraiment été déplacées (un transfert sera enregistré).</div>
   {% for s in en_stock %}<label class="coche"><input type="checkbox" name="deplacer" value="{{ s.emplacement }}">
     {{ s.stock }} pcs actuellement à « {{ s.emplacement or 'sans emplacement' }} »{% if s.emplacement == magasin and magasin %} (magasin){% endif %}</label>{% endfor %}
  </div>
  <script>
  (function () {
    const sel = document.getElementById('empl-habituel'), zone = document.getElementById('deplacer');
    const maj = () => {
      const change = sel.value !== sel.dataset.avant && sel.value !== '';
      zone.style.display = change ? '' : 'none';
      document.getElementById('vers').textContent = '« ' + sel.value + ' »';
      zone.querySelectorAll('input').forEach(c => { c.disabled = !change || c.value === sel.value;
        c.parentNode.style.opacity = c.disabled && change ? .45 : 1; });
    };
    sel.addEventListener('change', maj); maj();
  })();
  </script>{% endif %}
  <label>Code-barres</label>
  <input name="code_barre" value="{{ a.code_barre or '' }}" placeholder="Scanner ou taper le code existant" autocomplete="off">
  {% if not a.code_barre %}<label style="text-transform:none;letter-spacing:0;font-weight:600;color:var(--texte);font-size:15px">
   <input type="checkbox" name="generer" style="width:auto"> Pas de code ? En générer un automatiquement (code interne 20…)</label>{% endif %}
  <button>Enregistrer</button>
  <p class="nom">La catégorie et le prix sont aussi appliqués aux saisies de l'inventaire en cours.
   Les téléphones récupèrent la fiche automatiquement.</p>
 </form>
 {% if a.reference %}<aside>
  <div class="carte-maint">
   <h3>▮▯▮ Code-barres</h3>
   {% if svg %}<div class="code-svg">{{ svg|safe }}</div>
    <div class="boutons" style="margin-top:10px">
     <a href="{{ url_for('etiquette', ref=a.reference) }}" target="_blank">🖨 Imprimer l'étiquette</a></div>
   {% elif a.code_barre %}<p style="font-family:monospace;font-size:20px;margin:10px 0">{{ a.code_barre }}</p>
    <p class="nom">Code enregistré (le dessin n'est proposé que pour les codes EAN-13).</p>
   {% else %}<p class="nom">Aucun code-barres. Tapez le code existant dans la fiche, ou cochez « générer automatiquement ».</p>
    <form method="post" action="{{ url_for('article_code_auto', ref=a.reference) }}">
     <button class="petit plein">⚡ Générer un code maintenant</button></form>{% endif %}
  </div>
  <div class="carte-maint" style="margin-top:18px">
   <h3>📷 Photo</h3>
   <div class="apercu" style="height:auto;min-height:150px;padding:8px">
    {% if photo %}<a href="{{ photo }}" target="_blank"><img src="{{ photo }}" style="max-height:260px;max-width:100%;border-radius:8px"></a>
    {% else %}Aucune photo{% endif %}</div>
   <form method="post" action="{{ url_for('article_photo', ref=a.reference) }}" enctype="multipart/form-data" class="ligne-cat">
    <input type="file" name="photo" accept="image/jpeg,image/png,image/webp" capture="environment" required>
    <button class="petit plein">{{ 'Remplacer' if photo else 'Envoyer' }}</button></form>
   {% if photo %}<form method="post" action="{{ url_for('article_photo_supprimer', ref=a.reference) }}" style="margin-top:8px"
         onsubmit="return confirm('Retirer la photo ?');"><button class="petit rouge">Retirer la photo</button></form>{% endif %}
   <p class="nom">JPEG, PNG ou WebP, 10 Mo maximum. Sur un téléphone, le bouton propose l'appareil photo.</p>
  </div>
 </aside>{% endif %}
 </div>
 {% if a.reference %}<form method="post" action="{{ url_for('article_supprimer', ref=a.reference) }}"
   onsubmit="return confirm(this.dataset.msg);" style="margin-top:18px"
   data-msg="Supprimer définitivement l'article {{ a.reference }} ?{% if saisies %}&#10;Ses {{ saisies|length }} saisie(s) de l'inventaire en cours sont gardées.{% endif %}">
  <button class="petit rouge" style="padding:9px 14px">🗑 Supprimer cet article</button></form>{% endif %}
 {% if a.reference %}<h3>Stock actuel</h3>
 <table><tr><th>Emplacement</th><th class="n">Compté ici</th><th class="n">Ventes</th><th class="n">Reçu / envoyé</th><th class="n">Stock</th><th></th></tr>
 {% for s in stock_art %}<tr><td>{{ s.emplacement or "(sans emplacement)" }}{% if s.emplacement == magasin and magasin %} <span class="puce">magasin</span>{% endif %}
   {% if s.depuis %}<div class="nom">recompté le {{ s.depuis[8:10] }}/{{ s.depuis[5:7] }} {{ s.depuis[11:16] }}</div>{% endif %}</td>
  <td class="n">{{ s.compte }}</td><td class="n">{{ s.vendu if s.vendu else "—" }}</td>
  <td class="n">{% if s.recu %}+{{ s.recu }}{% endif %}{% if s.recu and s.envoye %} / {% endif %}{% if s.envoye %}−{{ s.envoye }}{% endif %}{% if not s.recu and not s.envoye %}—{% endif %}</td>
  <td class="n"><b style="color:{{ 'var(--rouge)' if s.stock < 0 else 'inherit' }}">{{ s.stock }}</b></td>
  <td>{% if s.emplacement in a_recompter %}<span class="puce" style="color:var(--rouge)">⚠ recomptage demandé</span>
   {% else %}<form method="post" action="/recomptage" style="display:inline">
    <input type="hidden" name="reference" value="{{ a.reference }}"><input type="hidden" name="emplacement" value="{{ s.emplacement }}">
    <input type="hidden" name="retour" value="/article/{{ a.reference }}"><button class="petit">🔢 Demander un recomptage</button></form>{% endif %}</td></tr>
 {% else %}<tr><td colspan="6" class="rien">Aucun stock pour cet article (pas encore compté, ou tout vendu / déplacé).</td></tr>{% endfor %}
 </table>
 <p class="nom"><a class="lien" href="/transfert?ref={{ a.reference|urlencode }}">🔁 Transférer vers le magasin</a></p>{% endif %}
 {% if saisies %}<h3>Saisies de l'inventaire en cours</h3>
 <table><tr><th>Date</th><th>Emplacement</th><th>Quantité</th><th>Pièces</th><th>Valeur</th><th>Téléphone</th></tr>
 {% for s in saisies %}<tr><td>{{ s.date }}{% if s.recomptage > 0 %} <span class="puce">🔢 recomptage</span>{% elif s.recomptage < 0 %} <span class="puce">↻ remplace l'ancien comptage</span>{% endif %}</td><td>{{ s.emplacement }}</td>
  <td>{% if s.unite == 'palette' %}{{ s.quantite }} pal. × {{ s.par_palette }}{% if s.cartons_par_gros %} × {{ s.cartons_par_gros }}{% endif %} × {{ s.par_carton }}{% elif s.unite == 'gros' %}{{ s.quantite }} gros × {{ s.cartons_par_gros }} × {{ s.par_carton }}{% elif s.unite == 'carton' %}{{ s.quantite }} ctn × {{ s.par_carton }}{% else %}{{ s.quantite }} pc{% endif %}</td>
  <td class="n">{{ s.pieces }}</td><td class="n">{% if s.prix %}{{ euros(s.valeur) }}{% endif %}</td><td>{{ s.appareil }}</td></tr>{% endfor %}
 </table>
 <p class="nom">Pour corriger une quantité comptée, faites-le sur le téléphone (appui court sur la ligne) :
  c'est lui qui fait foi pour les saisies.</p>{% endif %}
</main></body></html>"""


def supprimer_articles(refs):
    """Supprime des fiches articles (les saisies déjà comptées sont gardées) et prévient les téléphones."""
    maintenant_ms = int(time.time() * 1000)
    n = 0
    for ref in refs:
        p = db().execute("SELECT photo FROM articles WHERE reference = ?", (ref,)).fetchone()
        if p and p[0]:
            try:
                os.remove(os.path.join(PHOTOS_ARTICLES, p[0]))
            except OSError:
                pass
        if db().execute("DELETE FROM articles WHERE reference = ?", (ref,)).rowcount:
            db().execute("INSERT OR REPLACE INTO articles_supprimes (reference, quand) VALUES (?, ?)", (ref, maintenant_ms))
            n += 1
    db().commit()
    return n


@app.post("/article/<path:ref>/supprimer")
def article_supprimer(ref):
    n = supprimer_articles([ref])
    return redirect(url_for("articles", ok=f"Article {ref} supprimé ✓" if n else f"Article {ref} introuvable"))


@app.post("/articles/supprimer")
def articles_supprimer():
    refs = request.form.getlist("refs")
    n = supprimer_articles(refs)
    return redirect(url_for("articles", ok=f"{n} article(s) supprimé(s) ✓"))


@app.get("/articles")
def articles():
    inv = inventaire_actif()
    cat = filtre_categorie()
    q = (request.args.get("q") or "").strip()
    sql = (f"SELECT a.*, (SELECT {PIECES} FROM saisies s WHERE s.reference = a.reference AND s.inventaire = ?) pieces "
           "FROM articles a WHERE 1 = 1")
    params = [inv["id"]]
    if cat is not None:
        sql += " AND a.categorie = ?"
        params.append(cat)
    if q:
        sql += " AND (a.reference LIKE ? OR a.nom LIKE ? OR a.code_barre LIKE ?)"
        params += [f"%{q}%", f"%{q}%", f"%{q}%"]
    liste = db().execute(sql + " ORDER BY a.reference", params).fetchall()
    categories = liste_categories() + [""]
    return render_template_string(
        entete("Articles", "articles") + PAGE_ARTICLES, liste=liste, cat=cat, q=q,
        categories=categories, euros=euros, message=request.args.get("ok"), emplacements=liste_emplacements(),
        fmt_taux=fmt_taux, tva_defaut=tva_defaut(), taux_belges=TAUX_BELGES_FLOAT,
        photos={a["reference"]: u for a in liste if a["photo"] and (u := url_photo_article(a["photo"]))},
    )


CHAMPS_MODIFIABLES = {"nom", "categorie", "prix", "prix_vente", "par_carton", "cartons_par_gros", "par_palette",
                      "stock_min", "emplacement", "taux_tva"}


def valeur_champ(champ, brut):
    """Vérifie et convertit une valeur saisie dans le tableau. -> (valeur, texte à réafficher) ; ValueError si invalide."""
    brut = (brut or "").strip()
    if champ == "nom":
        return brut[:120], brut[:120]
    if champ == "categorie":
        if brut and brut not in liste_categories():
            raise ValueError("catégorie inconnue")
        return brut, brut
    if champ == "emplacement":
        return brut[:60], brut[:60]
    if champ == "taux_tva":  # vide = taux par défaut
        if not brut:
            return None, ""
        v = float(brut.replace("%", "").replace(",", ".").strip())
        if not 0 <= v <= 100:
            raise ValueError("taux entre 0 et 100")
        return v, f"{v:g}"
    if champ in ("prix", "prix_vente"):
        v = float(brut.replace("€", "").replace(" ", "").replace(",", ".") or 0)
        if v < 0:
            raise ValueError("prix négatif")
        v = round(v, 4 if champ == "prix" else 2)
        txt = ("%.4f" % v).rstrip("0").rstrip(".").replace(".", ",") if champ == "prix" else ("%.2f" % v).replace(".", ",")
        return v, (txt if v else "")
    v = int(brut or 0)  # quantités
    if v < 0:
        raise ValueError("nombre négatif")
    return v, (str(v) if v else "")


def appliquer_champ(ref, champ, valeur):
    db().execute(f"UPDATE articles SET {champ} = ?, modifie = ? WHERE reference = ?",
                 (valeur, int(time.time() * 1000), ref))
    if champ in ("categorie", "prix"):  # comme sur la fiche : la valorisation de l'inventaire en cours suit
        db().execute(f"UPDATE saisies SET {champ} = ? WHERE reference = ? AND inventaire = ?",
                     (valeur, ref, inventaire_actif()["id"]))


@app.post("/api/article/<path:ref>/champ")
def api_article_champ(ref):
    d = request.get_json(silent=True) or {}
    champ = d.get("champ")
    if champ not in CHAMPS_MODIFIABLES:
        return jsonify(ok=False, erreur="champ non modifiable"), 400
    if not db().execute("SELECT 1 FROM articles WHERE reference = ?", (ref,)).fetchone():
        return jsonify(ok=False, erreur="article introuvable"), 404
    try:
        valeur, texte = valeur_champ(champ, str(d.get("valeur", "")))
    except ValueError as e:
        return jsonify(ok=False, erreur=str(e) if "could not" not in str(e) and "invalid literal" not in str(e)
                       else "nombre invalide"), 400
    appliquer_champ(ref, champ, valeur)
    db().commit()
    return jsonify(ok=True, valeur=texte)


@app.post("/articles/modifier-lot")
def articles_modifier_lot():
    f = request.form
    champ = f.get("champ")
    refs = f.getlist("refs")
    retour = f.get("retour") or url_for("articles")
    if not retour.startswith("/articles"):
        retour = url_for("articles")
    chemin, _, requete = retour.partition("?")   # sans l'ancien message
    garder = [(k, v) for k, v in urllib.parse.parse_qsl(requete) if k != "ok"]
    retour = chemin + ("?" + urllib.parse.urlencode(garder) if garder else "")
    if champ not in CHAMPS_MODIFIABLES or not refs:
        return redirect(retour)
    brut = f.get("valeur_" + champ) if champ in ("categorie", "emplacement", "taux_tva") else f.get("valeur")
    try:
        valeur, _ = valeur_champ(champ, brut)
    except ValueError:
        sep = "&" if "?" in retour else "?"
        return redirect(retour + sep + "ok=" + quote("⚠ Valeur invalide : rien n'a été modifié."))
    for ref in refs:
        appliquer_champ(ref, champ, valeur)
    db().commit()
    sep = "&" if "?" in retour.rstrip("?") else "?"
    return redirect(retour.rstrip("?") + sep + "ok=" + quote(f"{len(refs)} article(s) modifié(s) ✓"))


@app.route("/article/", defaults={"ref": ""}, methods=["GET", "POST"])
@app.route("/article/<path:ref>", methods=["GET", "POST"])
def article(ref):
    inv = inventaire_actif()
    categories = liste_categories()
    a = db().execute("SELECT * FROM articles WHERE reference = ?", (ref,)).fetchone() if ref else None
    if ref and a is None:
        return "Article introuvable", 404
    erreur = None
    f = request.form
    if request.method == "POST":
        reference = (f.get("reference") or "").strip()[:60]
        try:
            prix = float((f.get("prix") or "0").replace(",", ".").replace(" ", "") or 0)
            prix_vente = float((f.get("prix_vente") or "0").replace(",", ".").replace(" ", "") or 0)
            par_carton = int(f.get("par_carton") or 0)
            par_gros = int(f.get("cartons_par_gros") or 0)
            par_palette = int(f.get("par_palette") or 0)
            stock_min = int(f.get("stock_min") or 0)
            taux_tva = float(f.get("taux_tva").replace(",", ".")) if (f.get("taux_tva") or "").strip() else None
            if taux_tva is not None and not 0 <= taux_tva <= 100:
                raise ValueError
            if prix < 0 or prix_vente < 0 or par_carton < 0 or par_gros < 0 or stock_min < 0 or par_palette < 0:
                raise ValueError
        except ValueError:
            erreur = "Prix ou conditionnement invalide (exemple de prix : 2,50)."
        code = re.sub(r"\s+", "", f.get("code_barre") or "")
        if not code and f.get("generer"):
            code = prochain_code_interne()
        if code and not CODE_VALIDE.fullmatch(code):
            erreur = "Code-barres invalide (chiffres, lettres, - . _ / uniquement)."
        elif len(code) == 13 and code.isdigit() and not est_ean13(code):
            erreur = f"Le code {code} n'est pas un EAN-13 valide (le dernier chiffre de contrôle devrait être {ean13_controle(code[:12])})."
        elif code:
            autre = db().execute("SELECT reference FROM articles WHERE code_barre = ? AND reference != ?",
                                 (code, reference)).fetchone()
            if autre:
                erreur = f"Le code-barres {code} est déjà utilisé par l'article {autre[0]}."
        if not reference:
            erreur = "La référence est obligatoire."
        elif not ref and db().execute("SELECT 1 FROM articles WHERE reference = ?", (reference,)).fetchone():
            erreur = f"L'article {reference} existe déjà."
        if erreur is None:
            categorie = (f.get("categorie") or "").strip()[:60]
            if categorie:
                db().execute("INSERT OR IGNORE INTO categories (nom) VALUES (?)", (categorie,))
            valeurs = ((f.get("nom") or "").strip()[:120], categorie, round(prix, 4), round(prix_vente, 2), par_carton,
                       par_gros, (f.get("emplacement") or "").strip()[:60], code, stock_min, par_palette, taux_tva,
                       int(time.time() * 1000))
            if ref:
                db().execute(
                    "UPDATE articles SET nom = ?, categorie = ?, prix = ?, prix_vente = ?, par_carton = ?, "
                    "cartons_par_gros = ?, emplacement = ?, code_barre = ?, stock_min = ?, par_palette = ?, taux_tva = ?, "
                    "modifie = ? WHERE reference = ?",
                    valeurs + (reference,))
            else:
                db().execute(
                    "INSERT INTO articles (nom, categorie, prix, prix_vente, par_carton, cartons_par_gros, emplacement, "
                    "code_barre, stock_min, par_palette, taux_tva, modifie, reference) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    valeurs + (reference,))
            # Catégorie et prix : appliqués aux saisies de l'inventaire en cours (valorisation à jour)
            db().execute("UPDATE saisies SET categorie = ?, prix = ? WHERE reference = ? AND inventaire = ?",
                         (categorie, round(prix, 4), reference, inv["id"]))
            db().commit()
            if not ref:  # nouvel article : on reste sur sa fiche pour ajouter photo / étiquette
                return redirect(url_for("article", ref=reference, ok=f"Article {reference} créé ✓"))
            # Stock déplacé avec l'emplacement habituel (transferts vers le nouvel emplacement)
            nouvel_empl = (f.get("emplacement") or "").strip()[:60]
            deplaces = []
            if nouvel_empl and nouvel_empl != (a["emplacement"] or ""):
                stocks = stock_actuel(inv["id"])
                for e in dict.fromkeys(f.getlist("deplacer")):
                    q = stocks.get((reference, e), {}).get("stock", 0)
                    if e != nouvel_empl and q > 0:
                        ok, _ = transferer(reference, e, nouvel_empl, q)
                        if ok:
                            deplaces.append(f"{q} pcs de « {e or '—'} »")
            message = f"Fiche {reference} enregistrée ✓"
            if deplaces:
                message += f" — stock déplacé vers « {nouvel_empl} » : {', '.join(deplaces)}"
                return redirect(url_for("article", ref=reference, ok=message))
            return redirect(url_for("articles", ok=message))
    fiche = a or {"reference": "", "nom": "", "categorie": "", "prix": 0, "par_carton": 0,
                  "cartons_par_gros": 0, "emplacement": "", "code_barre": "", "photo": "", "prix_vente": 0,
                  "stock_min": 0, "par_palette": 0, "taux_tva": None}
    if erreur:  # on réaffiche ce qui a été tapé
        fiche = dict(fiche)
        fiche.update({k: f.get(k, "") for k in ("nom", "categorie", "emplacement", "par_carton", "cartons_par_gros",
                                                "code_barre", "stock_min", "par_palette")})
    prix_txt = f.get("prix") if erreur else (nombre_csv(fiche["prix"]) if fiche["prix"] else "")
    prix_vente_txt = f.get("prix_vente") if erreur else (nombre_csv(fiche["prix_vente"]) if fiche["prix_vente"] else "")
    saisies = db().execute(
        f"SELECT *, {PIECES_LIGNE} pieces, ({PIECES_LIGNE}) * prix valeur FROM saisies "
        "WHERE reference = ? AND inventaire = ? ORDER BY date", (ref, inv["id"])
    ).fetchall() if ref else []
    titre = f"Article {ref}" if ref else "Nouvel article"
    a_recompter = {r["emplacement"] for r in recomptages_ouverts() if r["reference"] == ref}
    stock_ailleurs = any(v["stock"] != 0 for (r, e), v in stock_actuel(inv["id"]).items() if r == ref) if ref else False
    return render_template_string(
        entete(titre, "articles") + PAGE_ARTICLE, a=fiche, saisie=f, prix_txt=prix_txt, prix_vente_txt=prix_vente_txt,
        fmt_taux=fmt_taux, tva_defaut=tva_defaut(), taux_belges=TAUX_BELGES_FLOAT,
        categories=categories, saisies=saisies, erreur=erreur, euros=euros, emplacements=liste_emplacements(),
        svg=ean13_svg(fiche["code_barre"] or "") if a else "", photo=url_photo_article(fiche["photo"]) if a else None,
        message=request.args.get("ok"),
        stock_art=sorted(({"emplacement": e, **v} for (r, e), v in stock_actuel(inv["id"]).items()
                          if r == ref and (v["stock"] != 0 or e in a_recompter or not stock_ailleurs)),  # vidés masqués si stock ailleurs
                         key=lambda x: cle_naturelle(x["emplacement"])) if a else [],
        magasin=reglage("emplacement_caisse"),
        a_recompter=a_recompter,
    )


@app.post("/article/<path:ref>/code-auto")
def article_code_auto(ref):
    a = db().execute("SELECT code_barre FROM articles WHERE reference = ?", (ref,)).fetchone()
    if a is None:
        return "Article introuvable", 404
    if not a[0]:
        code = prochain_code_interne()
        db().execute("UPDATE articles SET code_barre = ?, modifie = ? WHERE reference = ?",
                     (code, int(time.time() * 1000), ref))
        db().commit()
        return redirect(url_for("article", ref=ref, ok=f"Code-barres {code} attribué ✓"))
    return redirect(url_for("article", ref=ref))


@app.post("/article/<path:ref>/photo")
def article_photo(ref):
    a = db().execute("SELECT photo FROM articles WHERE reference = ?", (ref,)).fetchone()
    if a is None:
        return "Article introuvable", 404
    fichier = request.files.get("photo")
    if fichier is None or not fichier.filename:
        return redirect(url_for("article", ref=ref))
    erreur = enregistrer_photo_article(ref, fichier.read(PHOTO_ARTICLE_MAX + 1), a[0])
    db().commit()
    return redirect(url_for("article", ref=ref, ok=erreur or "Photo enregistrée ✓"))


def enregistrer_photo_article(ref, donnees, ancienne):
    """Enregistre la photo d'un article (remplace l'ancienne). Renvoie un message d'erreur ou None."""
    if len(donnees) > PHOTO_ARTICLE_MAX:
        return "⚠ Photo trop lourde (10 Mo maximum)."
    if donnees.startswith(b"\xff\xd8"):
        ext = "jpg"
    elif donnees.startswith(b"\x89PNG"):
        ext = "png"
    elif donnees[:4] == b"RIFF" and donnees[8:12] == b"WEBP":
        ext = "webp"
    else:
        return "⚠ Ce fichier n'est pas une photo JPEG, PNG ou WebP."
    if ancienne:
        try:
            os.remove(os.path.join(PHOTOS_ARTICLES, ancienne))
        except OSError:
            pass
    nom = nom_photo_article(ref, ext)
    with open(os.path.join(PHOTOS_ARTICLES, nom), "wb") as f:
        f.write(donnees)
    db().execute("UPDATE articles SET photo = ?, modifie = ? WHERE reference = ?", (nom, int(time.time() * 1000), ref))
    return None


# ---- photos du catalogue en ligne (www.cliteur.be) : rangées par référence sur la page du catalogue
SITE_CATALOGUE = "https://www.cliteur.be/"


def telecharger(url, maxi=PHOTO_ARTICLE_MAX + 1, delai=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (inventaire Cliteur)"})
    with urllib.request.urlopen(req, timeout=delai) as r:
        return r.read(maxi)


def produits_du_catalogue(html, base):
    """Produits de la page du catalogue : [{reference, nom, categorie, par_carton, photo}], dans l'ordre.

    La page est lue comme une suite : titres de rubrique (h2) = catégorie, photos, « Réf. XXX »,
    puis le nom du produit (premier titre h3/h4 après la référence) et « 20Pcs » (pièces par carton).
    Chaque référence prend la dernière photo vue depuis la référence précédente (« Photo à venir » = aucune)."""
    def photo(m):
        tag = m.group(0)
        attr = (re.search(r"\bdata-src\s*=\s*[\"']([^\"']+)", tag, re.I)
                or re.search(r"\bsrc\s*=\s*[\"']([^\"']+)", tag, re.I))
        if not attr or attr.group(1).startswith("data:"):
            return " "
        return f" \x00IMG {urllib.parse.urljoin(base, html_mod.unescape(attr.group(1)))}\x00 "

    def titre(m):
        texte = html_mod.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))
        texte = re.sub(r"\s+", " ", texte).strip()
        return f" \x00{m.group(1).upper()} {texte}\x00 " if texte else " "

    t = re.sub(r"<(script|style|noscript)\b.*?</\1>", " ", html, flags=re.I | re.S)
    t = re.sub(r"<img\b[^>]*>", photo, t, flags=re.I)
    t = re.sub(r"<(h[1-4])\b[^>]*>(.*?)</\1>", lambda m: titre(m) if "\x00IMG" not in m.group(2) else m.group(2),
               t, flags=re.I | re.S)
    t = html_mod.unescape(re.sub(r"<[^>]+>", " ", t))
    produits, vus, doublons = [], set(), []
    categorie, derniere_photo, courant = "", None, None
    motif = re.compile(r"\x00IMG (\S+)\x00|\x00(H[1-4]) ([^\x00]*)\x00|"
                       r"R[ée]f(?:[ée]rence)?\.?\s*:?\s*([A-Za-z0-9][A-Za-z0-9.\-_/]*)|(\d+)\s*(?:pcs|pces|pi[èe]ces)\b",
                       re.I)
    for m in motif.finditer(t):
        if m.group(1):                                   # photo
            derniere_photo = m.group(1)
            courant = None if courant and courant["nom"] else courant
        elif m.group(2):                                 # titre
            niveau, texte = m.group(2).upper(), m.group(3).strip()
            if courant is not None and not courant["nom"] and niveau in ("H3", "H4"):
                courant["nom"] = texte[:120]
            elif niveau == "H2":
                categorie, courant = texte[:60], None
        elif m.group(4):                                 # Réf. XXX
            ref = m.group(4)[:60]
            courant = None
            if ref.lower() in vus:
                doublons.append(ref)
                derniere_photo = None
                continue
            vus.add(ref.lower())
            courant = {"reference": ref, "nom": "", "categorie": categorie, "par_carton": 0, "photo": derniere_photo}
            produits.append(courant)
            derniere_photo = None
        elif m.group(5) and courant is not None and not courant["par_carton"]:
            courant["par_carton"] = int(m.group(5))
    # « Réf. » sans nom, sans photo ni conditionnement : pas un produit (ex. « Réf. TVA » en bas de page)
    produits = [p for p in produits if p["nom"] or p["photo"] or p["par_carton"]]
    produits_du_catalogue.doublons = doublons
    return produits


def photos_du_catalogue(html, base):
    """{référence: url de la photo}."""
    return {p["reference"]: p["photo"] for p in produits_du_catalogue(html, base) if p["photo"]}


def lire_site(site):
    site = (site or SITE_CATALOGUE).strip()
    if not re.match(r"https?://", site):
        site = "https://" + site
    return site, telecharger(site, maxi=8 * 1024 * 1024).decode("utf-8", errors="replace")


def charger_photos_site(trouvees, remplacer):
    """Télécharge les photos {réf: url} sur les articles correspondants. -> (ok, déjà, inconnues, erreurs)"""
    articles = {a["reference"].lower(): a for a in db().execute("SELECT reference, photo FROM articles")}
    a_faire, deja, inconnues = [], 0, []
    for ref, url in trouvees.items():
        a = articles.get(ref.lower())
        if a is None:
            inconnues.append(ref)
        elif a["photo"] and url_photo_article(a["photo"]) and not remplacer:
            deja += 1
        else:
            a_faire.append((a["reference"], a["photo"], url))
    from concurrent.futures import ThreadPoolExecutor

    def charger(tache):
        try:
            return tache, telecharger(tache[2]), None
        except Exception as e:
            return tache, None, str(e)
    ok, erreurs = 0, []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for (ref, ancienne, url), donnees, err in pool.map(charger, a_faire):
            err = err or enregistrer_photo_article(ref, donnees, ancienne)
            if err:
                erreurs.append(ref)
            else:
                ok += 1
    db().commit()
    return ok, deja, inconnues, erreurs


@app.post("/article/<path:ref>/photo/supprimer")
def article_photo_supprimer(ref):
    a = db().execute("SELECT photo FROM articles WHERE reference = ?", (ref,)).fetchone()
    if a and a[0]:
        try:
            os.remove(os.path.join(PHOTOS_ARTICLES, a[0]))
        except OSError:
            pass
        db().execute("UPDATE articles SET photo = '', modifie = ? WHERE reference = ?", (int(time.time() * 1000), ref))
        db().commit()
    return redirect(url_for("article", ref=ref, ok="Photo retirée ✓"))


@app.get("/article-photo/<nom>")
def photo_article(nom):
    if not re.fullmatch(r"[0-9a-f]{16}\.(jpg|png|webp)", nom):
        return "Introuvable", 404
    return send_from_directory(PHOTOS_ARTICLES, nom, max_age=86400)


PAGE_ETIQUETTE = """<!doctype html><html lang="fr"><head><meta charset="utf-8">
<title>Étiquette {{ a.reference }}</title>
<style>
 body{font-family:"Segoe UI",Roboto,system-ui,sans-serif;margin:20px;color:#000}
 .outils{margin-bottom:16px;display:flex;gap:10px;align-items:center;font-size:15px}
 .outils button{padding:9px 16px;font-size:15px;border-radius:8px;border:0;background:#1F5FAD;color:#fff;cursor:pointer}
 .planche{display:flex;flex-wrap:wrap;gap:6mm}
 .etiquette{width:62mm;border:1px dashed #bbb;border-radius:3mm;padding:3mm;text-align:center;box-sizing:border-box;break-inside:avoid}
 .etiquette .ref{font-weight:700;font-size:13pt}
 .etiquette .nom{font-size:9pt;margin:1mm 0 2mm;min-height:2.4em}
 .etiquette svg{width:100%;height:auto}
 @media print{.outils{display:none} body{margin:0} .etiquette{border-color:#ddd}}
</style></head><body>
<form class="outils" method="get">Nombre d'étiquettes
 <input type="number" name="n" value="{{ n }}" min="1" max="200" style="width:70px;font-size:15px;padding:6px">
 <button type="submit" style="background:#fff;color:#1F5FAD;border:1px solid #1F5FAD">Afficher</button>
 <button type="button" onclick="window.print()">🖨 Imprimer</button></form>
<div class="planche">{% for i in range(n) %}<div class="etiquette">
 <div class="ref">{{ a.reference }}</div><div class="nom">{{ a.nom }}</div>{{ svg|safe }}</div>{% endfor %}</div>
</body></html>"""


@app.get("/article/<path:ref>/etiquette")
def etiquette(ref):
    a = db().execute("SELECT * FROM articles WHERE reference = ?", (ref,)).fetchone()
    if a is None or not est_ean13(a["code_barre"]):
        return "Pas de code-barres EAN-13 pour cet article", 404
    try:
        n = max(1, min(200, int(request.args.get("n", "1"))))
    except ValueError:
        n = 1
    return render_template_string(PAGE_ETIQUETTE, a=a, n=n, svg=ean13_svg(a["code_barre"]))


# ---------------------------------------------------------------- gestion des emplacements

PAGE_EMPLACEMENTS = """
 {% if message %}<div class="{{ 'erreur' if echec else 'ok' }}">{{ message }}</div>{% endif %}
 <div class="cartes" style="margin-bottom:16px">
  <div class="carte-maint">
   <h3>Ajouter</h3>
   <p class="nom">Un emplacement par ligne (vous pouvez en coller plusieurs d'un coup).</p>
   <form method="post" action="/emplacements/ajouter">
    <label style="font-size:14px">Site : <select name="site"><option value="depot">🏭 Dépôt</option><option value="magasin">🏪 Magasin</option></select></label>
    <textarea name="noms" rows="4" style="width:100%;box-sizing:border-box;font-size:15px;padding:6px;border:1px solid #b9c4d2;border-radius:6px"
      placeholder="A-1&#10;A-2&#10;Réserve"></textarea>
    <button class="petit plein" style="margin-top:6px">+ Ajouter</button>
   </form>
  </div>
  <div class="carte-maint">
   <h3>Créer une série</h3>
   <p class="nom">Exemple : début « A- », de 1 à 20 → A-1, A-2 … A-20.</p>
   <form method="post" action="/emplacements/serie" class="ligne-cat">
    <input name="prefixe" placeholder="Début (ex. A-)" style="width:120px">
    <input name="de" type="number" min="0" placeholder="De" style="width:70px" required>
    <input name="a" type="number" min="0" placeholder="À" style="width:70px" required>
    <label style="font-size:14px"><input type="checkbox" name="zeros"> 01, 02…</label>
    <select name="site"><option value="depot">🏭 Dépôt</option><option value="magasin">🏪 Magasin</option></select>
    <button class="petit plein">Créer</button>
   </form>
  </div>
 </div>
 <p class="nom">Au lancement de l'appli d'inventaire (téléphone ou web), on choisit <b>Magasin</b> ou <b>Dépôt</b> :
  seuls les emplacements de ce site sont proposés. Les rapports de gestion utilisent aussi ce classement.</p>
 <table><tr><th>Emplacement</th><th>Site</th><th>Saisies (inventaire en cours)</th><th>Articles rangés ici</th><th>Renommer</th><th></th></tr>
 {% for e in liste %}<tr>
  <td><b>{{ e.nom }}</b>{% if e.nom == caisse %} <span class="puce">caisse</span>{% endif %}</td>
  <td><form method="post" action="/emplacements/site" style="margin:0"><input type="hidden" name="nom" value="{{ e.nom }}">
    <select name="site" onchange="this.form.submit()" {{ 'disabled title="L’emplacement de la caisse est toujours au magasin"' if e.nom == caisse else '' }}>
     <option value="depot" {{ 'selected' if e.site == 'depot' else '' }}>🏭 Dépôt</option>
     <option value="magasin" {{ 'selected' if e.site == 'magasin' else '' }}>🏪 Magasin</option></select></form></td>
  <td class="n">{{ e.saisies }}</td><td class="n">{{ e.articles }}</td>
  <td><form method="post" action="/emplacements/renommer" class="ligne-cat">
    <input type="hidden" name="ancien" value="{{ e.nom }}">
    <input name="nouveau" value="{{ e.nom }}" required maxlength="60" style="width:150px">
    <button class="petit">Renommer</button></form></td>
  <td><form method="post" action="/emplacements/supprimer" onsubmit="return confirm(this.dataset.msg);"
       data-msg="Retirer « {{ e.nom }} » de la liste ?&#10;Les saisies déjà faites à cet emplacement ne changent pas.">
    <input type="hidden" name="nom" value="{{ e.nom }}"><button class="petit rouge">Supprimer</button></form></td>
 </tr>{% else %}<tr><td colspan="6">Aucun emplacement défini : ajoutez-en ci-dessus.</td></tr>{% endfor %}
 </table>
 {% if hors_liste %}<p class="nom">Emplacements utilisés dans l'inventaire en cours mais absents de la liste :
  {{ hors_liste|join(", ") }}.
  <form method="post" action="/emplacements/ajouter" style="display:inline">
   <input type="hidden" name="noms" value="{{ hors_liste|join('\n') }}"><button class="petit">Les ajouter à la liste</button></form></p>{% endif %}
 <p class="nom">Les téléphones récupèrent cette liste automatiquement. Renommer un emplacement met aussi à jour
  les saisies de l'inventaire en cours et les fiches articles.</p>
</main></body></html>"""


@app.get("/emplacements")
def emplacements():
    inv = inventaire_actif()
    noms = liste_emplacements()
    saisies = {r[0]: r[1] for r in db().execute(
        "SELECT emplacement, COUNT(*) FROM saisies WHERE inventaire = ? GROUP BY emplacement", (inv["id"],))}
    articles = {r[0]: r[1] for r in db().execute(
        "SELECT emplacement, COUNT(*) FROM articles WHERE emplacement != '' GROUP BY emplacement")}
    connus = {n.lower() for n in noms}
    hors_liste = sorted((e for e in saisies if e and e.lower() not in connus), key=cle_naturelle)
    sites = sites_emplacements()
    liste = [{"nom": n, "site": sites.get(n, "depot"), "saisies": saisies.get(n, 0), "articles": articles.get(n, 0)}
             for n in noms]
    liste.sort(key=lambda e: (e["site"] != "magasin", cle_naturelle(e["nom"])))
    return render_template_string(
        entete("Emplacements", "emplacements") + PAGE_EMPLACEMENTS, liste=liste, hors_liste=hors_liste,
        caisse=reglage("emplacement_caisse"),
        message=request.args.get("ok") or request.args.get("err"), echec=bool(request.args.get("err")),
    )


def ajouter_emplacements(noms, site="depot"):
    n = 0
    for nom in noms:
        nom = nom.strip()[:60]
        if nom:
            n += db().execute("INSERT OR IGNORE INTO emplacements (nom, site) VALUES (?, ?)",
                              (nom, site_valide(site))).rowcount
    db().commit()
    return n


@app.post("/emplacements/site")
def emplacements_site():
    nom, site = request.form.get("nom") or "", site_valide(request.form.get("site"))
    if nom == reglage("emplacement_caisse"):
        site = "magasin"
    db().execute("UPDATE emplacements SET site = ? WHERE nom = ?", (site, nom))
    db().commit()
    return redirect(url_for("emplacements", ok=f"« {nom} » : {SITES[site].lower()} ✓"))


@app.post("/emplacements/ajouter")
def emplacements_ajouter():
    n = ajouter_emplacements((request.form.get("noms") or "").splitlines(), request.form.get("site"))
    return redirect(url_for("emplacements", ok=f"{n} emplacement(s) ajouté(s) ✓"))


@app.post("/emplacements/serie")
def emplacements_serie():
    f = request.form
    try:
        de, a = int(f.get("de", "")), int(f.get("a", ""))
        if a < de or a - de > 499:
            raise ValueError
    except ValueError:
        return redirect(url_for("emplacements", err="Numéros invalides (500 emplacements maximum par série)."))
    prefixe = f.get("prefixe") or ""
    noms = [prefixe + (str(i).zfill(2) if f.get("zeros") else str(i)) for i in range(de, a + 1)]
    n = ajouter_emplacements(noms, f.get("site"))
    return redirect(url_for("emplacements", ok=f"{n} emplacement(s) ajouté(s) : {noms[0]} … {noms[-1]} ✓"))


@app.post("/emplacements/renommer")
def emplacements_renommer():
    ancien = request.form.get("ancien") or ""
    nouveau = (request.form.get("nouveau") or "").strip()[:60]
    if not nouveau:
        return redirect(url_for("emplacements", err="Nom vide."))
    if nouveau == ancien:
        return redirect(url_for("emplacements"))
    inv = inventaire_actif()
    c = db()
    site = (c.execute("SELECT site FROM emplacements WHERE nom = ?", (ancien,)).fetchone() or ["depot"])[0]
    c.execute("DELETE FROM emplacements WHERE nom = ?", (ancien,))
    c.execute("INSERT OR IGNORE INTO emplacements (nom, site) VALUES (?, ?)", (nouveau, site))
    if ancien == reglage("emplacement_caisse"):
        ecrire_reglage("emplacement_caisse", nouveau)
    c.execute("UPDATE saisies SET emplacement = ? WHERE emplacement = ? AND inventaire = ?", (nouveau, ancien, inv["id"]))
    c.execute("UPDATE articles SET emplacement = ?, modifie = ? WHERE emplacement = ?",
              (nouveau, int(time.time() * 1000), ancien))
    c.execute("INSERT INTO emplacements_renommages (ancien, nouveau) VALUES (?, ?)", (ancien, nouveau))
    c.commit()
    return redirect(url_for("emplacements", ok=f"« {ancien} » renommé en « {nouveau} » ✓"))


@app.post("/emplacements/supprimer")
def emplacements_supprimer():
    nom = request.form.get("nom") or ""
    db().execute("DELETE FROM emplacements WHERE nom = ?", (nom,))
    db().commit()
    return redirect(url_for("emplacements", ok=f"« {nom} » retiré de la liste ✓"))


# ---------------------------------------------------------------- gestion des catégories

PAGE_CATEGORIES = """
 {% if message %}<div class="{{ 'erreur' if echec else 'ok' }}">{{ message }}</div>{% endif %}
 <form method="post" action="/categories/ajouter" class="ligne-cat" style="margin-bottom:16px">
  <input name="nom" placeholder="Nouvelle catégorie" required maxlength="60" style="min-width:240px">
  <button class="petit plein">+ Ajouter</button>
 </form>
 <table><tr><th>Catégorie</th><th>Articles</th><th>Pièces comptées</th><th>Valeur</th><th>Renommer</th><th></th></tr>
 {% for c in liste %}<tr>
  <td><b>{{ c.nom }}</b><br><a class="lien" href="/articles?categorie={{ c.nom|urlencode }}" style="font-size:13px">voir les articles</a></td>
  <td class="n">{{ c.articles }}</td><td class="n">{{ c.pieces or 0 }}</td><td class="n">{{ euros(c.valeur) }}</td>
  <td><form method="post" action="/categories/renommer" class="ligne-cat">
    <input type="hidden" name="ancien" value="{{ c.nom }}">
    <input name="nouveau" value="{{ c.nom }}" required maxlength="60" style="width:170px">
    <button class="petit">Renommer</button></form></td>
  <td><form method="post" action="/categories/supprimer" onsubmit="return confirm(this.dataset.msg);"
       data-msg="Supprimer la catégorie « {{ c.nom }} » ?&#10;Ses {{ c.articles }} article(s) deviendront « sans catégorie ». Aucune saisie n'est supprimée.">
    <input type="hidden" name="nom" value="{{ c.nom }}"><button class="petit rouge">Supprimer</button></form></td>
 </tr>{% else %}<tr><td colspan="6">Aucune catégorie pour l'instant : ajoutez-en une ci-dessus.</td></tr>{% endfor %}
 </table>
 <p class="nom">Ces catégories alimentent les menus déroulants (fiches articles, filtres) et sont envoyées aux téléphones.
  Renommer ou supprimer une catégorie met à jour les fiches articles et les saisies.</p>
</main></body></html>"""


@app.get("/categories")
def categories():
    inv = inventaire_actif()
    liste = db().execute(
        f"""SELECT c.nom,
               (SELECT COUNT(*) FROM articles a WHERE a.categorie = c.nom) articles,
               (SELECT {PIECES} FROM saisies s WHERE s.categorie = c.nom AND s.inventaire = ?) pieces,
               (SELECT {VALEUR} FROM saisies s WHERE s.categorie = c.nom AND s.inventaire = ?) valeur
            FROM categories c ORDER BY c.nom COLLATE NOCASE""", (inv["id"], inv["id"])
    ).fetchall()
    return render_template_string(
        entete("Catégories", "categories") + PAGE_CATEGORIES, liste=liste, euros=euros,
        message=request.args.get("ok") or request.args.get("err"), echec=bool(request.args.get("err")),
    )


@app.post("/categories/ajouter")
def categorie_ajouter():
    nom = (request.form.get("nom") or "").strip()[:60]
    if not nom:
        return redirect(url_for("categories", err="Nom vide."))
    cur = db().execute("INSERT OR IGNORE INTO categories (nom) VALUES (?)", (nom,))
    db().commit()
    if cur.rowcount == 0:
        return redirect(url_for("categories", err=f"La catégorie « {nom} » existe déjà."))
    return redirect(url_for("categories", ok=f"Catégorie « {nom} » ajoutée ✓"))


@app.post("/categories/renommer")
def categorie_renommer():
    ancien = request.form.get("ancien") or ""
    nouveau = (request.form.get("nouveau") or "").strip()[:60]
    if not nouveau:
        return redirect(url_for("categories", err="Nom vide."))
    if nouveau == ancien:
        return redirect(url_for("categories"))
    maintenant_ms = int(time.time() * 1000)
    c = db()
    c.execute("UPDATE articles SET categorie = ?, modifie = ? WHERE categorie = ?", (nouveau, maintenant_ms, ancien))
    c.execute("UPDATE saisies SET categorie = ? WHERE categorie = ?", (nouveau, ancien))
    c.execute("DELETE FROM categories WHERE nom = ?", (ancien,))
    c.execute("INSERT OR IGNORE INTO categories (nom) VALUES (?)", (nouveau,))  # si elle existe : fusion
    c.commit()
    return redirect(url_for("categories", ok=f"« {ancien} » renommée en « {nouveau} » ✓"))


@app.post("/categories/supprimer")
def categorie_supprimer():
    nom = request.form.get("nom") or ""
    inv = inventaire_actif()
    maintenant_ms = int(time.time() * 1000)
    c = db()
    c.execute("UPDATE articles SET categorie = '', modifie = ? WHERE categorie = ?", (maintenant_ms, nom))
    c.execute("UPDATE saisies SET categorie = '' WHERE categorie = ? AND inventaire = ?", (nom, inv["id"]))
    c.execute("DELETE FROM categories WHERE nom = ?", (nom,))
    c.commit()
    return redirect(url_for("categories", ok=f"Catégorie « {nom} » supprimée ✓"))


# ---------------------------------------------------------------- accueil : caisse ou inventaire

PAGE_DEMARRAGE = """
 <div class="tuiles-accueil">
  <a class="tuile-accueil caisse" href="/caisse">
   <span class="grande-ic">🛒</span><b>Point de vente</b>
   <span>Encaisser une vente, imprimer le ticket</span>
   <em>{{ jour.nb }} vente(s) aujourd'hui · {{ euros(jour.total) }}</em></a>
  <a class="tuile-accueil mobile" href="/mobile">
   <span class="grande-ic">📱</span><b>Compter avec un iPhone</b>
   <span>Faire l'inventaire depuis un navigateur (iPhone, tablette, PC)</span>
   <em>Magasin ou dépôt · scan des codes-barres</em></a>
 </div>
 <div class="raccourcis">
  <a href="/caisse/ventes">🧾 Ventes du jour</a><a href="/articles">🏷️ Articles ({{ nb_articles }})</a>
  <a href="/categories">🗂️ Catégories</a><a href="/emplacements">📍 Emplacements</a>
  <a href="/maintenance">🛠️ Maintenance</a>
 </div>
</main></body></html>"""


# ---------------------------------------------------------------- version web de l'appli (iPhone, tout navigateur)

STATIQUE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


@app.get("/mobile")
def mobile():
    """Comptage depuis un navigateur de téléphone (iPhone…) : même déroulé que l'appli Android."""
    r = send_from_directory(STATIQUE, "mobile.html")
    r.headers["Cache-Control"] = "no-cache"
    return r


@app.get("/api/mobile")
def api_mobile():
    """Tout ce dont la page /mobile a besoin, en une fois."""
    inv = inventaire_actif()
    articles = [{k: a[k] for k in ("reference", "nom", "categorie", "prix", "par_carton", "cartons_par_gros",
                                   "par_palette", "code_barre", "emplacement")}
                for a in db().execute("SELECT * FROM articles ORDER BY reference")]
    comptes = {}
    for r in db().execute(f"SELECT id, reference, emplacement, {PIECES_LIGNE} FROM saisies WHERE inventaire = ?",
                          (inv["id"],)):
        c = comptes.setdefault(r[1] + "\u0001" + r[2], {"pieces": 0, "ids": []})
        c["pieces"] += r[3] or 0
        c["ids"].append(r[0])
    return jsonify(
        inventaire=inv["nom"], inventaire_id=inv["id"], articles=articles, emplacements=liste_emplacements(),
        sites=sites_emplacements(), categories=liste_categories(), comptes=comptes,
        recomptages=[{"id": r["id"], "reference": r["reference"], "emplacement": r["emplacement"],
                      "motif": r["motif"], "site": site_de(r["emplacement"], reglage("emplacement_caisse"))}
                     for r in recomptages_ouverts()],
    )

# ---------------------------------------------------------------- rapport pour le comptable
ONGLETS_RAPPORT = """ <div class=\"onglets-rapport pas-imprime\">
  {% set per = ('du=' ~ du ~ '&au=' ~ au) if du else '' %}
  <a href=\"/rapport{{ '?' ~ per if per else '' }}\" class=\"{{ 'actif' if onglet == 'gestion' else '' }}\">📊 Gestion (tout)</a>
  <a href=\"/rapport?site=magasin{{ '&' ~ per if per else '' }}\" class=\"{{ 'actif' if onglet == 'magasin' else '' }}\">🏪 Gestion magasin</a>
  <a href=\"/rapport?site=depot{{ '&' ~ per if per else '' }}\" class=\"{{ 'actif' if onglet == 'depot' else '' }}\">🏭 Gestion dépôt</a>
  <a href=\"/rapport/inventaire\" class=\"{{ 'actif' if onglet == 'inventaire' else '' }}\">📦 Rapport d'inventaire</a>
 </div>
"""

SITES = {"magasin": "Magasin", "depot": "Dépôt"}


def site_demande():
    """'magasin', 'depot' ou None (tout) d'après ?site=."""
    s = request.args.get("site", "")
    return s if s in SITES else None


def site_de(empl, magasin):
    """Site d'un emplacement : celui choisi dans Emplacements (l'emplacement de la caisse est toujours au magasin ;
    un emplacement inconnu de la liste compte au dépôt)."""
    if magasin and empl == magasin:
        return "magasin"
    if "carte_sites" not in g:
        g.carte_sites = {nom.lower(): site for nom, site in db().execute("SELECT nom, site FROM emplacements")}
    return g.carte_sites.get((empl or "").lower(), "depot")


def emplacement_des_ventes():
    """{n° de vente: emplacement d'où le stock est sorti} (d'après les mouvements de vente)."""
    return {r[0]: r[1] for r in db().execute(
        "SELECT vente, MIN(emplacement) FROM mouvements WHERE type = 'vente' AND vente IS NOT NULL GROUP BY vente")}

MOIS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
           "novembre", "décembre"]


def periode_rapport():
    """(du, au) en AAAA-MM-JJ ; par défaut : du 1er janvier à aujourd'hui."""
    aujourdhui = datetime.now().date()
    def lire(cle, defaut):
        try:
            return datetime.strptime(request.args.get(cle, ""), "%Y-%m-%d").date()
        except ValueError:
            return defaut
    du, au = lire("du", aujourdhui.replace(month=1, day=1)), lire("au", aujourdhui)
    return (du, au) if du <= au else (au, du)


def donnees_rapport(du, au, site=None):
    debut, fin = du.strftime("%Y-%m-%d"), au.strftime("%Y-%m-%d") + " 23:59:59"
    magasin = reglage("emplacement_caisse") or ""

    def du_site(empl):
        return site is None or site_de(empl or "", magasin) == site

    empl_vente = emplacement_des_ventes() if site else {}
    def vente_du_site(vid):
        return site is None or du_site(empl_vente.get(vid, magasin))
    ventes = [v for v in db().execute("SELECT * FROM ventes WHERE date BETWEEN ? AND ?", (debut, fin))
              if vente_du_site(v["id"])]
    ok = [v for v in ventes if v["statut"] != "annulee"]
    annulees = [v for v in ventes if v["statut"] == "annulee"]
    fiches = {a["reference"]: a for a in db().execute("SELECT * FROM articles")}
    lignes = db().execute(
        "SELECT l.*, v.date FROM ventes_lignes l JOIN ventes v ON v.id = l.vente "
        "WHERE v.statut != 'annulee' AND v.date BETWEEN ? AND ?", (debut, fin)).fetchall()
    lignes = [l for l in lignes if vente_du_site(l["vente"])]
    defaut = tva_defaut()
    # taux de chaque ligne : celui enregistré au moment de la vente, sinon celui de l'article, sinon le défaut
    def taux_ligne(l):
        return l["taux_tva"] if l["taux_tva"] is not None else taux_de(fiches.get(l["reference"]), defaut)
    lignes = [dict(l, taux=taux_ligne(l), htva=l["total"] / (1 + taux_ligne(l) / 100)) for l in lignes]
    ttc = sum(v["total"] for v in ok)
    htva = sum(l["htva"] for l in lignes)
    cout = sum(l["quantite"] * ((fiches.get(l["reference"]) or {"prix": 0})["prix"] or 0) for l in lignes)
    sans_prix_achat = sorted({l["reference"] for l in lignes if not (fiches.get(l["reference"]) and fiches[l["reference"]]["prix"])})
    r = {"ttc": ttc, "htva": htva, "tva": ttc - htva, "nb": len(ok), "panier": ttc / len(ok) if ok else 0,
         "pieces": sum(l["quantite"] for l in lignes), "cout": cout,
         "marge": htva - cout, "taux_marge": (htva - cout) / htva * 100 if htva else 0,
         "annulees_nb": len(annulees), "annulees_total": sum(v["total"] for v in annulees),
         "sans_prix_achat": sans_prix_achat, "defaut": fmt_taux(defaut)}
    # TVA par taux
    taux = {}
    for l in lignes:
        e = taux.setdefault(l["taux"], {"ttc": 0, "htva": 0})
        e["ttc"] += l["total"]
        e["htva"] += l["htva"]
    r["taux"] = [{"taux": fmt_taux(t), "ttc": e["ttc"], "htva": e["htva"], "tva": e["ttc"] - e["htva"]}
                 for t, e in sorted(taux.items(), reverse=True)]
    # par mode de paiement
    modes = {}
    for v in ok:
        m = modes.setdefault(v["paiement"], {"nb": 0, "total": 0})
        m["nb"] += 1
        m["total"] += v["total"]
    r["modes"] = [{"mode": MODES.get(cle, cle), **m} for cle, m in sorted(modes.items(), key=lambda x: -x[1]["total"])]
    # par mois
    mois = {}
    for v in ok:
        cle = v["date"][:7]
        m = mois.setdefault(cle, {"nb": 0, "ttc": 0, "htva": 0})
        m["nb"] += 1
        m["ttc"] += v["total"]
    for l in lignes:
        if l["date"][:7] in mois:
            mois[l["date"][:7]]["htva"] += l["htva"]
    maxi = max((m["ttc"] for m in mois.values()), default=0) or 1
    r["mois"] = [{"libelle": f"{MOIS_FR[int(c[5:7]) - 1]} {c[:4]}", "nb": m["nb"], "ttc": m["ttc"], "htva": m["htva"],
                  "pct": m["ttc"] / maxi * 100} for c, m in sorted(mois.items())]
    # par catégorie et par article
    cats, arts = {}, {}
    for l in lignes:
        f = fiches.get(l["reference"])
        cat = (f["categorie"] if f else "") or "(sans catégorie)"
        c_achat = l["quantite"] * ((f["prix"] if f else 0) or 0)
        for d, cle, extra in ((cats, cat, {}), (arts, l["reference"], {"nom": (f["nom"] if f else "") or l["nom"],
                                                                       "categorie": cat})):
            e = d.setdefault(cle, {"pieces": 0, "ttc": 0, "htva": 0, "cout": 0, **extra})
            e["pieces"] += l["quantite"]
            e["ttc"] += l["total"]
            e["htva"] += l["htva"]
            e["cout"] += c_achat
    for d in (cats, arts):
        for e in d.values():
            e["marge"] = e["htva"] - e["cout"]
            e["part"] = e["ttc"] / ttc * 100 if ttc else 0
    r["categories"] = sorted(({"nom": n, **e} for n, e in cats.items()), key=lambda x: -x["ttc"])
    r["top"] = sorted(({"reference": n, **e} for n, e in arts.items()), key=lambda x: -x["ttc"])[:15]
    # valorisation du stock (aujourd'hui)
    stock_cat, stock_empl, valeur, valeur_vente, sans_prix_stock = {}, {}, 0, 0, set()
    stocks = stock_actuel(inventaire_actif()["id"])
    stock_ref = {}  # stock total de chaque article sur le site
    for (ref, empl), v in stocks.items():
        if du_site(empl):
            stock_ref[ref] = stock_ref.get(ref, 0) + v["stock"]
    for (ref, empl), v in stocks.items():
        if v["stock"] <= 0 or not du_site(empl):
            continue
        f = fiches.get(ref)
        pa, pv = ((f["prix"] or 0), (f["prix_vente"] or 0)) if f else (0, 0)
        if not pa:
            sans_prix_stock.add(ref)
        cat = (f["categorie"] if f else "") or "(sans catégorie)"
        for d, cle in ((stock_cat, cat), (stock_empl, empl or "(sans emplacement)")):
            e = d.setdefault(cle, {"pieces": 0, "valeur": 0, "valeur_vente": 0, "refs": set()})
            e["pieces"] += v["stock"]
            e["valeur"] += v["stock"] * pa
            e["valeur_vente"] += v["stock"] * pv
            e["refs"].add(ref)
        valeur += v["stock"] * pa
        valeur_vente += v["stock"] * pv
    r["stock_categories"] = sorted(({"nom": n, **e, "refs": len(e["refs"])} for n, e in stock_cat.items()),
                                   key=lambda x: -x["valeur"])
    r["stock_emplacements"] = sorted(({"nom": n, **e, "refs": len(e["refs"])} for n, e in stock_empl.items()),
                                     key=lambda x: cle_naturelle(x["nom"]))
    r["stock_valeur"], r["stock_valeur_vente"] = valeur, valeur_vente
    r["stock_pieces"] = sum(e["pieces"] for e in stock_cat.values())
    r["stock_refs"] = len({ref for e in stock_cat.values() for ref in e["refs"]})
    r["sans_prix_stock"] = sorted(sans_prix_stock, key=cle_naturelle)
    r["site"], r["magasin"] = site, magasin
    r["jours"] = (au - du).days + 1
    if site:
        r.update(donnees_site(site, magasin, du_site, debut, fin, fiches, stocks, stock_ref, arts, r["jours"]))
    return r


def donnees_site(site, magasin, du_site, debut, fin, fiches, stocks, stock_ref, ventes_art, jours):
    """Partie propre au magasin ou au dépôt : transferts entre les deux sites, invendus / stock dormant,
    articles à réapprovisionner, couverture du stock."""
    r = {"emplacements_site": [e for e in liste_emplacements() if du_site(e)]}
    # transferts : chaque transfert = 2 lignes de mouvement (sortie et entrée) ; on garde la ligne qui est
    # sur ce site quand l'autre côté est sur l'autre site (les déplacements internes au dépôt sont ignorés)
    flux = {sens: {"pieces": 0, "valeur": 0, "nb": 0, "cats": {}, "arts": {}} for sens in ("entrees", "sorties")}
    for m in db().execute("SELECT * FROM mouvements WHERE type = 'transfert' AND date BETWEEN ? AND ?", (debut, fin)):
        if not du_site(m["emplacement"]) or du_site(m["autre"] or ""):
            continue
        sens = "entrees" if m["quantite"] > 0 else "sorties"
        q = abs(m["quantite"])
        f = fiches.get(m["reference"])
        pa = (f["prix"] if f else 0) or 0
        cat = (f["categorie"] if f else "") or "(sans catégorie)"
        fl = flux[sens]
        fl["pieces"] += q
        fl["valeur"] += q * pa
        fl["nb"] += 1
        c = fl["cats"].setdefault(cat, {"pieces": 0, "valeur": 0, "refs": set()})
        c["pieces"] += q
        c["valeur"] += q * pa
        c["refs"].add(m["reference"])
        a = fl["arts"].setdefault(m["reference"], {"reference": m["reference"], "nom": (f["nom"] if f else "") or "",
                                                   "categorie": cat, "pieces": 0, "valeur": 0, "nb": 0})
        a["pieces"] += q
        a["valeur"] += q * pa
        a["nb"] += 1
    for sens, fl in flux.items():
        fl["refs"] = len(fl["arts"])
        fl["categories"] = sorted(({"nom": n, "pieces": c["pieces"], "valeur": c["valeur"], "refs": len(c["refs"])}
                                   for n, c in fl["cats"].items()), key=lambda x: -x["pieces"])
        top = sorted(fl["arts"].values(), key=lambda x: -x["pieces"])[:20]
        for a in top:
            a["stock"] = stock_ref.get(a["reference"], 0)
            a["vendu"] = (ventes_art.get(a["reference"]) or {}).get("pieces", 0)
            rythme = a["pieces"] / jours  # pièces sorties par jour
            a["couverture"] = int(a["stock"] / rythme) if (sens == "sorties" and rythme and a["stock"] > 0) else None
        fl["top"] = top
        del fl["cats"], fl["arts"]
    r["flux"] = flux
    # stock sans aucune sortie (vente ou transfert vers l'autre site) sur la période
    sortis = set(ventes_art)
    for m in db().execute("SELECT reference, emplacement, autre FROM mouvements WHERE type = 'transfert' AND quantite < 0 "
                          "AND date BETWEEN ? AND ?", (debut, fin)):
        if du_site(m["emplacement"]) and not du_site(m["autre"] or ""):
            sortis.add(m["reference"])
    dormant = []
    for ref, st in stock_ref.items():
        if st > 0 and ref not in sortis:
            f = fiches.get(ref)
            pa = (f["prix"] if f else 0) or 0
            dormant.append({"reference": ref, "nom": (f["nom"] if f else "") or "",
                            "categorie": (f["categorie"] if f else "") or "(sans catégorie)", "pieces": st, "valeur": st * pa,
                            "emplacements": sorted((e for (rf, e), v in stocks.items() if rf == ref and du_site(e) and v["stock"] > 0),
                                                   key=cle_naturelle)})
    dormant.sort(key=lambda x: (-x["valeur"], -x["pieces"]))
    r["dormant"] = dormant[:25]
    r["dormant_nb"] = len(dormant)
    r["dormant_pieces"] = sum(d["pieces"] for d in dormant)
    r["dormant_valeur"] = sum(d["valeur"] for d in dormant)
    r["bas"] = articles_stock_bas(stocks, magasin, fiches) if site == "magasin" else []
    return r


PAGE_RAPPORT = """
 <style>
  .rapport-form{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end;background:#fff;border-radius:14px;padding:14px 18px;
    box-shadow:var(--ombre);margin-bottom:18px}
  .rapport-form label{font-size:13px;font-weight:700;color:var(--gris);display:flex;flex-direction:column;gap:4px}
  .rapport-form input{font:inherit;padding:8px 10px;border:1px solid #c9d6e8;border-radius:8px}
  .rapides{display:flex;gap:6px;flex-wrap:wrap}
  .onglets-rapport{display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap}
  .onglets-rapport a{padding:9px 16px;border-radius:999px;background:#fff;box-shadow:var(--ombre);text-decoration:none;color:var(--bleu);font-weight:700}
  .onglets-rapport a.actif{background:var(--bleu);color:#fff}
  .rapides a{font-size:13px;padding:6px 10px;border-radius:999px;background:#e3ebf7;color:var(--bleu);text-decoration:none;font-weight:600}
  .feuille{background:#fff;border-radius:14px;box-shadow:var(--ombre);padding:34px 40px;max-width:1000px;margin:0 auto;color:#0f172a}
  .feuille .tete{display:flex;justify-content:space-between;align-items:flex-start;gap:20px;border-bottom:3px solid var(--bleu);padding-bottom:16px}
  .feuille .tete img{max-height:70px;max-width:220px}
  .feuille h1{font-size:26px;margin:0 0 4px} .feuille h2{font-size:18px;margin:28px 0 10px;color:var(--bleu);
    border-bottom:1px solid var(--bord);padding-bottom:6px} .feuille .soc{font-size:13.5px;color:#334155;line-height:1.5}
  .kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:20px}
  .kpi{border:1px solid var(--bord);border-radius:12px;padding:12px 14px}
  .kpi b{display:block;font-size:21px;margin-top:2px} .kpi span{font-size:12px;color:var(--gris);text-transform:uppercase;letter-spacing:.04em}
  .kpi small{display:block;font-size:12px;color:var(--gris);margin-top:2px}
  .feuille table{width:100%;border-collapse:collapse;font-size:13.5px;box-shadow:none;border-radius:0}
  .feuille th{background:#f1f5fb;text-align:left;padding:7px 8px;font-size:12px;text-transform:uppercase;letter-spacing:.03em;color:#475569}
  .feuille td{padding:6px 8px;border-bottom:1px solid #eef2f7} .feuille td.n,.feuille th.n{text-align:right;white-space:nowrap}
  .feuille tr.total td{font-weight:800;border-top:2px solid #cbd5e1;background:#fafbfd}
  .barre{height:10px;background:var(--bleu);border-radius:5px;min-width:2px}
  .note{font-size:12px;color:#475569;line-height:1.5;margin-top:26px;border-top:1px solid var(--bord);padding-top:10px}
  .avert{background:#fff8e6;border:1px solid #f0d48a;border-radius:8px;padding:8px 12px;font-size:12.5px;margin-top:8px}
  .deux{display:grid;grid-template-columns:1fr 1fr;gap:22px}
  @media (max-width:800px){.kpis{grid-template-columns:repeat(2,1fr)}.deux{grid-template-columns:1fr}.feuille{padding:20px}}
  @media print{
    @page{size:A4;margin:12mm}
    body{background:#fff} header,.rapport-form,.pas-imprime{display:none!important} main{padding:0;max-width:none}
    .feuille{box-shadow:none;padding:0;max-width:none;border-radius:0}
    .feuille h2{break-after:avoid} .bloc-r{break-inside:avoid}
    .kpis{grid-template-columns:repeat(4,1fr)} .deux{grid-template-columns:1fr 1fr}
    a{color:inherit;text-decoration:none}
  }
 </style>
 """ + ONGLETS_RAPPORT + """
 <form class="rapport-form" method="get">
  {% if r.site %}<input type="hidden" name="site" value="{{ r.site }}">{% endif %}
  <label>Du<input type="date" name="du" value="{{ du }}"></label>
  <label>Au<input type="date" name="au" value="{{ au }}"></label>
  <button class="petit plein">Afficher</button>
  <div class="rapides">
   {% for libelle, d1, d2 in raccourcis %}<a href="?{{ 'site=' ~ r.site ~ '&' if r.site else '' }}du={{ d1 }}&au={{ d2 }}">{{ libelle }}</a>{% endfor %}
  </div>
  <span style="flex:1"></span>
  <button type="button" class="petit plein" onclick="window.print()">🖨 Imprimer / PDF</button>
  <a class="petit" style="text-decoration:none" href="/rapport/journal.csv?du={{ du }}&au={{ au }}{{ '&site=' ~ r.site if r.site else '' }}">⬇ Journal des ventes (CSV)</a>
  <a class="petit" style="text-decoration:none" href="/rapport/stock.csv{{ '?site=' ~ r.site if r.site else '' }}">⬇ Stock valorisé (CSV)</a>
 </form>

 {% if r.site == 'magasin' and not r.emplacements_site %}<p class="avert pas-imprime" style="margin:-6px 0 14px">⚠ Aucun emplacement
  n'est rattaché au magasin : choisissez le site de chaque emplacement dans <a class="lien" href="/emplacements">Emplacements</a>.</p>{% endif %}
 {% if not soc.nom %}<p class="avert pas-imprime" style="margin:-6px 0 14px">🏢 Les coordonnées de la société (en-tête du rapport) se
  remplissent dans <a class="lien" href="/maintenance#societe">Maintenance → Société</a>.</p>{% endif %}
 <div class="feuille">
  <div class="tete">
   <div>
    <h1>Rapport de gestion{% if r.site == 'magasin' %} — Magasin{% elif r.site == 'depot' %} — Dépôt{% endif %}</h1>
    <div style="font-size:16px">Période du <b>{{ du_fr }}</b> au <b>{{ au_fr }}</b></div>
    {% if r.site == 'magasin' and mag.nom %}<div class="soc" style="margin-top:6px"><b>🏪 {{ mag.nom }}</b>{% if mag.adresse %} — {{ mag.adresse.splitlines()|join(', ') }}{% endif %}{% if mag.telephone %} · ☎ {{ mag.telephone }}{% endif %}</div>{% endif %}
    <div class="soc" style="margin-top:6px">Établi le {{ genere }} · {% if r.site == 'magasin' %}{{ r.emplacements_site|length }} emplacement(s) : {{ r.emplacements_site[:12]|join(', ') }}
     {%- elif r.site == 'depot' %}{{ r.emplacements_site|length }} emplacement(s) : {{ r.emplacements_site[:12]|join(', ') }}{% if r.emplacements_site|length > 12 %} …{% endif %}
     {%- else %}ventes de la caisse et stock du serveur d'inventaire{% endif %}</div>
   </div>
   <div style="text-align:right">
    {% if logo %}<img src="{{ logo }}" alt=""><br>{% endif %}
    <div class="soc">{% if soc.nom %}<b>{{ soc.nom }}</b><br>{% endif %}{% if soc.adresse %}{% for l in soc.adresse.splitlines() %}{{ l }}<br>{% endfor %}{% endif %}{% if soc.tva %}TVA {{ soc.tva }}<br>{% endif %}{% if soc.telephone %}☎ {{ soc.telephone }}<br>{% endif %}{% if soc.email %}{{ soc.email }}<br>{% endif %}{% if soc.site %}{{ soc.site }}{% endif %}</div>
   </div>
  </div>

  {% set compteur = namespace(i=0) %}{% macro num() %}{% set compteur.i = compteur.i + 1 %}{{ compteur.i }}{% endmacro %}
  {% if r.site == 'depot' %}<div class="kpis">
   <div class="kpi"><span>Valeur du stock dépôt</span><b>{{ euros(r.stock_valeur) }}</b><small>au prix d'achat · {{ r.stock_pieces }} pcs · {{ r.stock_refs }} réf.</small></div>
   <div class="kpi"><span>Envoyé au magasin</span><b>{{ r.flux.sorties.pieces }} pcs</b><small>{{ euros(r.flux.sorties.valeur) }} au prix d'achat · {{ r.flux.sorties.refs }} réf.</small></div>
   <div class="kpi"><span>Stock dormant</span><b>{{ euros(r.dormant_valeur) }}</b><small>{{ r.dormant_nb }} réf. sans sortie sur la période</small></div>
   {% if r.nb %}<div class="kpi"><span>Ventes depuis le dépôt</span><b>{{ euros(r.ttc) }}</b><small>{{ r.nb }} ticket(s) · HTVA {{ euros(r.htva) }}</small></div>
   {% else %}<div class="kpi"><span>Retours du magasin</span><b>{{ r.flux.entrees.pieces }} pcs</b><small>{{ euros(r.flux.entrees.valeur) }} au prix d'achat</small></div>{% endif %}
  </div>
  {% else %}<div class="kpis">
   <div class="kpi"><span>Chiffre d'affaires TVAC</span><b>{{ euros(r.ttc) }}</b><small>{{ r.nb }} ticket(s)</small></div>
   <div class="kpi"><span>Chiffre d'affaires HTVA</span><b>{{ euros(r.htva) }}</b><small>TVA : {{ euros(r.tva) }}</small></div>
   <div class="kpi"><span>Marge brute estimée</span><b>{{ euros(r.marge) }}</b><small>{{ '%.1f'|format(r.taux_marge) }} % du CA HTVA</small></div>
   <div class="kpi"><span>Valeur du stock{{ ' magasin' if r.site == 'magasin' else '' }}</span><b>{{ euros(r.stock_valeur) }}</b><small>au prix d'achat · {{ r.stock_pieces }} pcs</small></div>
  </div>{% endif %}

  {% if r.site != 'depot' or r.nb %}
  <h2>{{ num() }}. Ventes par mode de paiement</h2>
  <div class="bloc-r"><table><tr><th>Mode</th><th class="n">Tickets</th><th class="n">Montant TVAC</th><th class="n">Part</th></tr>
   {% for m in r.modes %}<tr><td>{{ m.mode }}</td><td class="n">{{ m.nb }}</td><td class="n">{{ euros(m.total) }}</td>
    <td class="n">{{ '%.1f'|format(m.total / r.ttc * 100 if r.ttc else 0) }} %</td></tr>
   {% else %}<tr><td colspan="4" class="nom">Aucune vente sur la période.</td></tr>{% endfor %}
   {% if r.modes %}<tr class="total"><td>Total</td><td class="n">{{ r.nb }}</td><td class="n">{{ euros(r.ttc) }}</td><td class="n">100 %</td></tr>{% endif %}
  </table>
  <p class="soc">Panier moyen : <b>{{ euros(r.panier) }}</b> · {{ r.pieces }} pièce(s) vendue(s)
   {% if r.annulees_nb %} · {{ r.annulees_nb }} vente(s) annulée(s) pour {{ euros(r.annulees_total) }} (non comptées){% endif %}</p></div>

  {% if r.taux %}<div class="bloc-r" style="margin-top:14px"><table><tr><th>Taux de TVA</th><th class="n">Base HTVA</th><th class="n">TVA</th><th class="n">Total TVAC</th></tr>
   {% for t in r.taux %}<tr><td>{{ t.taux }}</td><td class="n">{{ euros(t.htva) }}</td><td class="n">{{ euros(t.tva) }}</td><td class="n">{{ euros(t.ttc) }}</td></tr>{% endfor %}
   <tr class="total"><td>Total</td><td class="n">{{ euros(r.htva) }}</td><td class="n">{{ euros(r.tva) }}</td><td class="n">{{ euros(r.ttc) }}</td></tr>
  </table></div>{% endif %}

  {% if r.mois|length > 1 %}<h2>{{ num() }}. Évolution mensuelle</h2>
  <div class="bloc-r"><table><tr><th>Mois</th><th class="n">Tickets</th><th class="n">CA TVAC</th><th class="n">CA HTVA</th><th style="width:35%"></th></tr>
   {% for m in r.mois %}<tr><td>{{ m.libelle }}</td><td class="n">{{ m.nb }}</td><td class="n">{{ euros(m.ttc) }}</td><td class="n">{{ euros(m.htva) }}</td>
    <td><div class="barre" style="width:{{ m.pct }}%"></div></td></tr>{% endfor %}
  </table></div>{% endif %}

  <h2>{{ num() }}. Ventes par catégorie</h2>
  <div class="bloc-r"><table><tr><th>Catégorie</th><th class="n">Pièces</th><th class="n">CA TVAC</th><th class="n">CA HTVA</th>
   <th class="n">Coût d'achat</th><th class="n">Marge HTVA</th><th class="n">Part du CA</th></tr>
   {% for c in r.categories %}<tr><td>{{ c.nom }}</td><td class="n">{{ c.pieces }}</td><td class="n">{{ euros(c.ttc) }}</td>
    <td class="n">{{ euros(c.htva) }}</td><td class="n">{{ euros(c.cout) }}</td><td class="n">{{ euros(c.marge) }}</td>
    <td class="n">{{ '%.1f'|format(c.part) }} %</td></tr>
   {% else %}<tr><td colspan="7" class="nom">Aucune vente sur la période.</td></tr>{% endfor %}
   {% if r.categories %}<tr class="total"><td>Total</td><td class="n">{{ r.pieces }}</td><td class="n">{{ euros(r.ttc) }}</td>
    <td class="n">{{ euros(r.htva) }}</td><td class="n">{{ euros(r.cout) }}</td><td class="n">{{ euros(r.marge) }}</td><td class="n">100 %</td></tr>{% endif %}
  </table></div>

  {% if r.top %}<h2>{{ num() }}. Articles les plus vendus</h2>
  <div class="bloc-r"><table><tr><th>Référence</th><th>Article</th><th class="n">Pièces</th><th class="n">CA TVAC</th><th class="n">Marge HTVA</th></tr>
   {% for a in r.top %}<tr><td><b>{{ a.reference }}</b></td><td>{{ a.nom }}<div class="soc">{{ a.categorie }}</div></td>
    <td class="n">{{ a.pieces }}</td><td class="n">{{ euros(a.ttc) }}</td><td class="n">{{ euros(a.marge) }}</td></tr>{% endfor %}
  </table></div>{% endif %}

  {% endif %}

  {% if r.site == 'magasin' %}
  <h2>{{ num() }}. Réapprovisionnement depuis le dépôt</h2>
  <div class="bloc-r">
   <p class="soc">Reçu du dépôt : <b>{{ r.flux.entrees.pieces }} pièce(s)</b> ({{ r.flux.entrees.refs }} réf., {{ r.flux.entrees.nb }} transfert(s)),
    soit <b>{{ euros(r.flux.entrees.valeur) }}</b> au prix d'achat.
    {% if r.flux.sorties.pieces %} Renvoyé au dépôt : {{ r.flux.sorties.pieces }} pièce(s) ({{ euros(r.flux.sorties.valeur) }}).{% endif %}
    Vendu sur la période : {{ r.pieces }} pièce(s).</p>
   {% if r.flux.entrees.top %}<table><tr><th>Référence</th><th>Article</th><th class="n">Reçu</th><th class="n">Vendu</th><th class="n">Stock magasin</th></tr>
    {% for a in r.flux.entrees.top %}<tr><td><b>{{ a.reference }}</b></td><td>{{ a.nom }}<div class="soc">{{ a.categorie }}</div></td>
     <td class="n">{{ a.pieces }}</td><td class="n">{{ a.vendu }}</td><td class="n">{{ a.stock }}</td></tr>{% endfor %}
   </table>{% endif %}
  </div>

  {% if r.bas %}<h2>{{ num() }}. À réapprovisionner (stock minimum atteint)</h2>
  <div class="bloc-r"><table><tr><th>Référence</th><th>Article</th><th class="n">Stock magasin</th><th class="n">Minimum</th><th>Disponible au dépôt</th></tr>
   {% for b in r.bas %}<tr><td><b>{{ b.reference }}</b></td><td>{{ b.nom }}</td><td class="n">{{ b.stock }}</td><td class="n">{{ b.stock_min }}</td>
    <td>{% for e, q in b.ailleurs %}{{ e }} : {{ q }}{{ ', ' if not loop.last else '' }}{% else %}<span style="color:#b91c1c">rien en stock</span>{% endfor %}</td></tr>{% endfor %}
  </table></div>{% endif %}

  <h2>{{ num() }}. Invendus sur la période</h2>
  <div class="bloc-r">
   <p class="soc">{{ r.dormant_nb }} article(s) en rayon sans aucune vente du {{ du_fr }} au {{ au_fr }} :
    <b>{{ r.dormant_pieces }} pièce(s)</b> pour <b>{{ euros(r.dormant_valeur) }}</b> au prix d'achat.</p>
   {% if r.dormant %}<table><tr><th>Référence</th><th>Article</th><th class="n">Pièces</th><th class="n">Valeur (achat)</th></tr>
    {% for d in r.dormant %}<tr><td><b>{{ d.reference }}</b></td><td>{{ d.nom }}<div class="soc">{{ d.categorie }}</div></td>
     <td class="n">{{ d.pieces }}</td><td class="n">{{ euros(d.valeur) }}</td></tr>{% endfor %}
   </table>{% if r.dormant_nb > r.dormant|length %}<p class="soc">… et {{ r.dormant_nb - r.dormant|length }} autre(s) (les plus grosses valeurs sont listées).</p>{% endif %}{% endif %}
  </div>
  {% endif %}

  {% if r.site == 'depot' %}
  <h2>{{ num() }}. Sorties vers le magasin</h2>
  <div class="bloc-r">
   <p class="soc">Envoyé au magasin : <b>{{ r.flux.sorties.pieces }} pièce(s)</b> ({{ r.flux.sorties.refs }} réf., {{ r.flux.sorties.nb }} transfert(s)),
    soit <b>{{ euros(r.flux.sorties.valeur) }}</b> au prix d'achat.
    {% if r.flux.entrees.pieces %} Retours du magasin : {{ r.flux.entrees.pieces }} pièce(s) ({{ euros(r.flux.entrees.valeur) }}).{% endif %}</p>
   {% if r.flux.sorties.categories %}<table><tr><th>Catégorie</th><th class="n">Réf.</th><th class="n">Pièces</th><th class="n">Valeur (achat)</th></tr>
    {% for c in r.flux.sorties.categories %}<tr><td>{{ c.nom }}</td><td class="n">{{ c.refs }}</td><td class="n">{{ c.pieces }}</td><td class="n">{{ euros(c.valeur) }}</td></tr>{% endfor %}
    <tr class="total"><td>Total</td><td class="n">{{ r.flux.sorties.refs }}</td><td class="n">{{ r.flux.sorties.pieces }}</td><td class="n">{{ euros(r.flux.sorties.valeur) }}</td></tr>
   </table>{% endif %}
  </div>

  {% if r.flux.sorties.top %}<h2>{{ num() }}. Articles les plus demandés par le magasin</h2>
  <div class="bloc-r"><table><tr><th>Référence</th><th>Article</th><th class="n">Envoyé</th><th class="n">Reste au dépôt</th><th class="n">Couverture</th></tr>
   {% for a in r.flux.sorties.top %}<tr><td><b>{{ a.reference }}</b></td><td>{{ a.nom }}<div class="soc">{{ a.categorie }}</div></td>
    <td class="n">{{ a.pieces }}</td><td class="n">{{ a.stock }}</td>
    <td class="n">{% if a.stock <= 0 %}<b style="color:#b91c1c">épuisé</b>{% elif a.couverture is not none %}{% if a.couverture > 365 %}&gt; 1 an{% else %}{% if a.couverture < 30 %}<b style="color:#b45309">{% endif %}≈ {{ a.couverture }} j{% if a.couverture < 30 %}</b>{% endif %}{% endif %}{% endif %}</td></tr>{% endfor %}
  </table>
  <p class="soc">Couverture : nombre de jours que le stock du dépôt tiendra au rythme des envois de la période ({{ r.jours }} jour(s)).</p></div>{% endif %}

  <h2>{{ num() }}. Stock dormant</h2>
  <div class="bloc-r">
   <p class="soc">{{ r.dormant_nb }} article(s) en stock au dépôt sans aucune sortie (ni envoi au magasin, ni vente) du {{ du_fr }} au {{ au_fr }} :
    <b>{{ r.dormant_pieces }} pièce(s)</b> pour <b>{{ euros(r.dormant_valeur) }}</b> au prix d'achat.</p>
   {% if r.dormant %}<table><tr><th>Référence</th><th>Article</th><th>Emplacement(s)</th><th class="n">Pièces</th><th class="n">Valeur (achat)</th></tr>
    {% for d in r.dormant %}<tr><td><b>{{ d.reference }}</b></td><td>{{ d.nom }}<div class="soc">{{ d.categorie }}</div></td>
     <td>{{ d.emplacements|join(', ') }}</td><td class="n">{{ d.pieces }}</td><td class="n">{{ euros(d.valeur) }}</td></tr>{% endfor %}
   </table>{% if r.dormant_nb > r.dormant|length %}<p class="soc">… et {{ r.dormant_nb - r.dormant|length }} autre(s) (les plus grosses valeurs sont listées).</p>{% endif %}{% endif %}
  </div>
  {% endif %}

  <h2>{{ num() }}. Valorisation du stock{% if r.site == 'magasin' %} du magasin{% elif r.site == 'depot' %} du dépôt{% endif %} au {{ genere_date }}</h2>
  <div class="deux">
   <div class="bloc-r"><table><tr><th>Par catégorie</th><th class="n">Réf.</th><th class="n">Pièces</th><th class="n">Valeur (achat)</th></tr>
    {% for c in r.stock_categories %}<tr><td>{{ c.nom }}</td><td class="n">{{ c.refs }}</td><td class="n">{{ c.pieces }}</td><td class="n">{{ euros(c.valeur) }}</td></tr>
    {% else %}<tr><td colspan="4" class="nom">Pas de stock compté.</td></tr>{% endfor %}
    <tr class="total"><td>Total</td><td class="n">{{ r.stock_refs }}</td><td class="n">{{ r.stock_pieces }}</td><td class="n">{{ euros(r.stock_valeur) }}</td></tr>
   </table></div>
   <div class="bloc-r"><table><tr><th>Par emplacement</th><th class="n">Pièces</th><th class="n">Valeur (achat)</th></tr>
    {% for e in r.stock_emplacements %}<tr><td>{{ e.nom }}</td><td class="n">{{ e.pieces }}</td><td class="n">{{ euros(e.valeur) }}</td></tr>{% endfor %}
    <tr class="total"><td>Total</td><td class="n">{{ r.stock_pieces }}</td><td class="n">{{ euros(r.stock_valeur) }}</td></tr>
   </table>
   <p class="soc">Valeur de vente potentielle du stock : <b>{{ euros(r.stock_valeur_vente) }}</b> TVAC.</p></div>
  </div>

  {% if r.sans_prix_achat or r.sans_prix_stock %}<div class="avert pas-imprime-non">
   ⚠ <b>Prix d'achat manquants</b> : ces articles comptent pour 0 € dans le coût d'achat et la valeur du stock.
   {% if r.sans_prix_stock %}<br>En stock : {{ r.sans_prix_stock[:25]|join(', ') }}{% if r.sans_prix_stock|length > 25 %} … (+{{ r.sans_prix_stock|length - 25 }}){% endif %}{% endif %}
   {% if r.sans_prix_achat %}<br>Vendus : {{ r.sans_prix_achat[:25]|join(', ') }}{% if r.sans_prix_achat|length > 25 %} …{% endif %}{% endif %}
  </div>{% endif %}

  <div class="note">
   <b>Méthode.</b> Chiffre d'affaires : tickets de caisse non annulés de la période (prix de vente TVA comprise).
   HTVA et TVA calculés ligne par ligne avec le taux de TVA de chaque article (enregistré au moment de la vente) ;
   articles sans taux : taux par défaut de {{ r.defaut }}.
   Coût d'achat et marge : pièces vendues × prix d'achat actuel de la fiche article. Stock : dernier comptage
   d'inventaire ± ventes et transferts enregistrés depuis, valorisé au prix d'achat de la fiche, à la date d'établissement du rapport.
   Les ventes hors caisse (factures, ventes en gros) ne sont pas incluses.
   {% if r.site %}<br><b>Sites.</b> Chaque emplacement est rattaché au magasin ou au dépôt (page Emplacements) ; la caisse vend depuis « {{ r.magasin or '—' }} ».
   Les ventes sont attribuées au site d'où le stock est sorti ; seuls les transferts entre le dépôt et le magasin sont comptés
   (les déplacements entre emplacements du dépôt sont ignorés).{% endif %}
  </div>
 </div>
</main></body></html>"""


@app.get("/rapport")
def rapport():
    du, au = periode_rapport()
    r = donnees_rapport(du, au, site_demande())
    j = datetime.now().date()
    premier_mois = j.replace(day=1)
    mois_dernier_fin = premier_mois - timedelta(days=1)
    raccourcis = [("Ce mois", premier_mois, j), ("Mois dernier", mois_dernier_fin.replace(day=1), mois_dernier_fin),
                  ("Cette année", j.replace(month=1, day=1), j),
                  ("Année dernière", j.replace(year=j.year - 1, month=1, day=1), j.replace(year=j.year - 1, month=12, day=31))]
    return render_template_string(
        entete("Rapport", "rapport") + PAGE_RAPPORT, r=r, euros=euros, onglet=r["site"] or "gestion",
        du=du.isoformat(), au=au.isoformat(),
        du_fr=du.strftime("%d/%m/%Y"), au_fr=au.strftime("%d/%m/%Y"),
        genere=datetime.now().strftime("%d/%m/%Y à %H:%M"), genere_date=datetime.now().strftime("%d/%m/%Y"),
        raccourcis=[(l, a.isoformat(), b.isoformat()) for l, a, b in raccourcis],
        logo=("/logo?v=%d" % int(os.path.getmtime(chemin_logo()))) if chemin_logo() else "",
        soc=societe(), mag=magasin_infos(),
    )


# ---- rapport d'inventaire (état d'inventaire valorisé, signé)
def lignes_inventaire(inv_id):
    """Saisies retenues de l'inventaire : un recomptage remplace ce qui précède pour l'article à cet emplacement."""
    fiches = {a["reference"]: a for a in db().execute("SELECT * FROM articles")}
    saisies = db().execute(f"SELECT *, ({PIECES_LIGNE}) pieces FROM saisies WHERE inventaire = ?", (inv_id,)).fetchall()
    debut_recompte = {}
    groupes = {}
    for x in saisies:
        if x["recomptage"]:
            cle_g = (x["reference"], x["emplacement"], x["recomptage"] if x["recomptage"] > 0 else x["id"])
            groupes[cle_g] = min(groupes.get(cle_g, x["date"]), x["date"])
    for (ref, empl, _), d in groupes.items():
        if d > debut_recompte.get((ref, empl), ""):
            debut_recompte[(ref, empl)] = d
    res = {}
    for x in saisies:
        cle = (x["reference"], x["emplacement"])
        if x["date"] < debut_recompte.get(cle, ""):
            continue
        f = fiches.get(x["reference"])
        e = res.setdefault(cle, {"reference": x["reference"], "emplacement": x["emplacement"] or "(sans emplacement)",
                                 "nom": (f["nom"] if f else "") or "", "categorie": ((f["categorie"] if f else "") or x["categorie"]
                                                                                    or "(sans catégorie)"),
                                 "palettes": 0, "gros": 0, "cartons": 0, "vrac": 0, "pieces": 0, "valeur": 0,
                                 "prix": 0, "nb": 0, "recompte": cle in debut_recompte})
        prix = x["prix"] or ((f["prix"] if f else 0) or 0)
        e["prix"] = prix or e["prix"]
        e["pieces"] += x["pieces"] or 0
        e["valeur"] += (x["pieces"] or 0) * prix
        e["nb"] += 1
        e[{"palette": "palettes", "gros": "gros", "carton": "cartons"}.get(x["unite"], "vrac")] += x["quantite"]
    return list(res.values()), fiches, saisies


def detail_quantite(l):
    morceaux = [(l["palettes"], "pal."), (l["gros"], "gros ctn"), (l["cartons"], "ctn")]
    txt = " + ".join(f"{n} {u}" for n, u in morceaux if n)
    if l["vrac"]:
        txt += (" + " if txt else "") + f"{l['vrac']} pcs"
    return txt if (txt and txt != f"{l['pieces']} pcs") else ""


PAGE_RAPPORT_INVENTAIRE = """
 {style}
 """ + ONGLETS_RAPPORT + """
 <form class="rapport-form" method="get">
  <label>Inventaire<select name="inv" style="font:inherit;padding:8px 10px;border:1px solid #c9d6e8;border-radius:8px;min-width:260px">
   {% for i in inventaires %}<option value="{{ i.id }}" {% if i.id == inv.id %}selected{% endif %}>{{ i.nom }}{{ ' (en cours)' if i.actif else '' }}</option>{% endfor %}</select></label>
  <label>Détail groupé par<select name="groupe" style="font:inherit;padding:8px 10px;border:1px solid #c9d6e8;border-radius:8px">
   <option value="emplacement" {% if groupe == 'emplacement' %}selected{% endif %}>Emplacement</option>
   <option value="categorie" {% if groupe == 'categorie' %}selected{% endif %}>Catégorie</option>
   <option value="aucun" {% if groupe == 'aucun' %}selected{% endif %}>Récapitulatif seulement</option></select></label>
  <label style="flex-direction:row;align-items:center;gap:6px"><input type="checkbox" name="non_comptes" value="1" {% if non_comptes %}checked{% endif %}> Articles non comptés</label>
  <button class="petit plein">Afficher</button>
  <span style="flex:1"></span>
  <button type="button" class="petit plein" onclick="window.print()">🖨 Imprimer / PDF</button>
  <a class="petit" style="text-decoration:none" href="/export/{{ inv.id }}/totaux.csv">⬇ Totaux (CSV)</a>
  <a class="petit" style="text-decoration:none" href="/export/{{ inv.id }}/detail.csv">⬇ Détail (CSV)</a>
 </form>

 <div class="feuille">
  <div class="tete">
   <div>
    <h1>État d'inventaire</h1>
    <div style="font-size:16px"><b>{{ inv.nom }}</b></div>
    <div class="soc" style="margin-top:6px">Commencé le {{ debut }}{% if fin %} · dernière saisie le {{ fin }}{% endif %} · établi le {{ genere }}</div>
   </div>
   <div style="text-align:right">
    {% if logo %}<img src="{{ logo }}" alt=""><br>{% endif %}
    <div class="soc">{% if soc.nom %}<b>{{ soc.nom }}</b><br>{% endif %}{% if soc.adresse %}{% for l in soc.adresse.splitlines() %}{{ l }}<br>{% endfor %}{% endif %}{% if soc.tva %}TVA {{ soc.tva }}<br>{% endif %}{% if soc.telephone %}☎ {{ soc.telephone }}<br>{% endif %}{% if soc.email %}{{ soc.email }}<br>{% endif %}{% if soc.site %}{{ soc.site }}{% endif %}</div>
   </div>
  </div>

  <div class="kpis">
   <div class="kpi"><span>Valeur de l'inventaire</span><b>{{ euros(t.valeur) }}</b><small>au prix d'achat HTVA</small></div>
   <div class="kpi"><span>Pièces comptées</span><b>{{ '{:,}'.format(t.pieces).replace(',', ' ') }}</b><small>{{ t.refs }} référence(s)</small></div>
   <div class="kpi"><span>Emplacements</span><b>{{ t.empl }}</b><small>{{ t.saisies }} saisie(s)</small></div>
   <div class="kpi"><span>Comptage</span><b>{{ t.appareils|length }} appareil(s)</b><small>{{ t.appareils|join(', ')|truncate(60) }}</small></div>
  </div>

  <h2>1. Récapitulatif par catégorie</h2>
  <div class="bloc-r"><table><tr><th>Catégorie</th><th class="n">Références</th><th class="n">Pièces</th><th class="n">Valeur</th><th class="n">Part</th></tr>
   {% for c in par_cat %}<tr><td>{{ c.nom }}</td><td class="n">{{ c.refs }}</td><td class="n">{{ c.pieces }}</td><td class="n">{{ euros(c.valeur) }}</td>
    <td class="n">{{ '%.1f'|format(c.valeur / t.valeur * 100 if t.valeur else 0) }} %</td></tr>
   {% else %}<tr><td colspan="5" class="nom">Rien n'a encore été compté dans cet inventaire.</td></tr>{% endfor %}
   <tr class="total"><td>Total</td><td class="n">{{ t.refs }}</td><td class="n">{{ t.pieces }}</td><td class="n">{{ euros(t.valeur) }}</td><td class="n">100 %</td></tr>
  </table></div>

  <h2>2. Récapitulatif par emplacement</h2>
  <div class="bloc-r"><table><tr><th>Emplacement</th><th class="n">Références</th><th class="n">Pièces</th><th class="n">Valeur</th></tr>
   {% for e in par_empl %}<tr><td>{{ e.nom }}</td><td class="n">{{ e.refs }}</td><td class="n">{{ e.pieces }}</td><td class="n">{{ euros(e.valeur) }}</td></tr>{% endfor %}
   <tr class="total"><td>Total</td><td class="n">{{ t.refs }}</td><td class="n">{{ t.pieces }}</td><td class="n">{{ euros(t.valeur) }}</td></tr>
  </table></div>

  {% if groupes %}<h2>3. Détail par {{ 'emplacement' if groupe == 'emplacement' else 'catégorie' }}</h2>
  {% for g in groupes %}<div class="bloc-r groupe-inv">
   <h3>{{ '📍 ' if groupe == 'emplacement' else '' }}{{ g.nom }} <span class="soc">— {{ g.lignes|length }} réf. · {{ g.pieces }} pcs · {{ euros(g.valeur) }}</span></h3>
   <table><tr><th>Référence</th><th>Désignation</th>{% if groupe == 'emplacement' %}<th>Catégorie</th>{% else %}<th>Emplacement</th>{% endif %}
    <th class="n">Quantité</th><th class="n">Pièces</th><th class="n">Prix unit.</th><th class="n">Valeur</th></tr>
    {% for l in g.lignes %}<tr><td><b>{{ l.reference }}</b>{% if l.recompte %} <span class="soc">↻</span>{% endif %}</td><td>{{ l.nom }}</td>
     <td class="soc">{{ l.categorie if groupe == 'emplacement' else l.emplacement }}</td>
     <td class="n soc">{{ dq(l) }}</td><td class="n">{{ l.pieces }}</td>
     <td class="n">{% if l.prix %}{{ euros(l.prix) }}{% else %}<span style="color:var(--rouge)">—</span>{% endif %}</td><td class="n">{{ euros(l.valeur) }}</td></tr>{% endfor %}
    <tr class="total"><td colspan="4">Sous-total {{ g.nom }}</td><td class="n">{{ g.pieces }}</td><td></td><td class="n">{{ euros(g.valeur) }}</td></tr>
   </table></div>{% endfor %}{% endif %}

  {% if sans_prix or (non_comptes and liste_non_comptes) or recomptages %}<h2>Contrôles</h2>
  {% if sans_prix %}<div class="avert">⚠ <b>{{ sans_prix|length }} article(s) compté(s) sans prix d'achat</b> (valorisés à 0 €) :
   {{ sans_prix[:40]|join(', ') }}{% if sans_prix|length > 40 %} …{% endif %}</div>{% endif %}
  {% if recomptages %}<div class="avert">🔢 <b>{{ recomptages|length }} recomptage(s) encore demandé(s)</b> :
   {% for r in recomptages[:20] %}{{ r.reference }} ({{ r.emplacement or '—' }}){{ ', ' if not loop.last }}{% endfor %}</div>{% endif %}
  {% if non_comptes and liste_non_comptes %}<div class="bloc-r" style="margin-top:10px">
   <b>{{ liste_non_comptes|length }} article(s) du catalogue non compté(s)</b> dans cet inventaire :
   <div class="soc" style="columns:3;margin-top:6px">{% for a in liste_non_comptes %}<div>{{ a.reference }} — {{ a.nom|truncate(28) }}</div>{% endfor %}</div></div>{% endif %}
  {% endif %}

  <div class="signatures bloc-r">
   <div><b>Inventaire réalisé par</b><span>Nom : </span><span>Date : </span><span>Signature : </span></div>
   <div><b>Pour accord (responsable)</b><span>Nom : </span><span>Date : </span><span>Signature : </span></div>
  </div>
  <div class="note"><b>Méthode.</b> Quantités comptées avec les téléphones et la page web pendant l'inventaire, converties en pièces
   (palettes, gros cartons et cartons × leur contenance). Un recomptage (↻) remplace le comptage précédent de l'article à cet emplacement.
   Valeur = pièces × prix d'achat unitaire HTVA enregistré pour l'article.</div>
 </div>
</main></body></html>"""


@app.get("/rapport/inventaire")
def rapport_inventaire():
    inventaires = db().execute("SELECT * FROM inventaires ORDER BY id DESC").fetchall()
    try:
        inv = db().execute("SELECT * FROM inventaires WHERE id = ?", (int(request.args.get("inv", 0)),)).fetchone()
    except ValueError:
        inv = None
    inv = inv or inventaire_actif()
    groupe = request.args.get("groupe") if request.args.get("groupe") in ("emplacement", "categorie", "aucun") else "emplacement"
    non_comptes = bool(request.args.get("non_comptes"))
    lignes, fiches, saisies = lignes_inventaire(inv["id"])
    lignes = [l for l in lignes if l["pieces"]]
    par = {}
    for cle, nom_cle in (("categorie", "cat"), ("emplacement", "empl")):
        d = {}
        for l in lignes:
            e = d.setdefault(l[cle], {"nom": l[cle], "refs": set(), "pieces": 0, "valeur": 0, "lignes": []})
            e["refs"].add(l["reference"])
            e["pieces"] += l["pieces"]
            e["valeur"] += l["valeur"]
            e["lignes"].append(l)
        for e in d.values():
            e["refs"] = len(e["refs"])
            e["lignes"].sort(key=lambda x: (cle_naturelle(x["reference"]), cle_naturelle(x["emplacement"])))
        par[nom_cle] = sorted(d.values(), key=lambda x: cle_naturelle(x["nom"]))
    comptees = {l["reference"] for l in lignes}
    t = {"valeur": sum(l["valeur"] for l in lignes), "pieces": sum(l["pieces"] for l in lignes), "refs": len(comptees),
         "empl": len(par["empl"]), "saisies": len(saisies),
         "appareils": sorted({x["appareil"] for x in saisies if x["appareil"]})}
    dates = sorted(x["date"] for x in saisies)
    fr = lambda d: f"{d[8:10]}/{d[5:7]}/{d[:4]}" + (f" {d[11:16]}" if len(d) > 11 else "")
    style = PAGE_RAPPORT[PAGE_RAPPORT.index("<style>"):PAGE_RAPPORT.index("</style>") + 8]
    style = style.replace("</style>", """ .groupe-inv h3{font-size:15px;margin:18px 0 6px}
  .signatures{display:grid;grid-template-columns:1fr 1fr;gap:30px;margin-top:34px}
  .signatures div{border:1px solid var(--bord);border-radius:10px;padding:12px 14px;display:flex;flex-direction:column;gap:14px;min-height:130px}
  .signatures span{border-bottom:1px dotted #94a3b8;padding-bottom:2px;font-size:13px;color:#475569}
 </style>""")
    return render_template_string(
        entete("Rapport d'inventaire", "rapport") + PAGE_RAPPORT_INVENTAIRE.replace("{style}", style),
        onglet="inventaire", inventaires=inventaires, inv=inv, groupe=groupe, non_comptes=non_comptes, euros=euros,
        t=t, par_cat=par["cat"], par_empl=par["empl"], dq=detail_quantite,
        groupes=[] if groupe == "aucun" else (par["empl"] if groupe == "emplacement" else par["cat"]),
        sans_prix=sorted({l["reference"] for l in lignes if not l["prix"]}, key=cle_naturelle),
        recomptages=[r for r in recomptages_ouverts()] if inv["actif"] else [],
        liste_non_comptes=sorted((a for r, a in fiches.items() if r not in comptees), key=lambda a: cle_naturelle(a["reference"])),
        debut=fr(inv["debut"]), fin=fr(dates[-1]) if dates else "", genere=datetime.now().strftime("%d/%m/%Y à %H:%M"),
        logo=("/logo?v=%d" % int(os.path.getmtime(chemin_logo()))) if chemin_logo() else "",
        soc=societe(),
    )


@app.get("/rapport/journal.csv")
def rapport_journal():
    du, au = periode_rapport()
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    w.writerow(["ticket", "date", "paiement", "statut", "reference", "article", "quantite", "prix_unitaire_tvac",
                "total_tvac", "taux_tva", "total_htva", "tva"])
    fiches = {a["reference"]: a for a in db().execute("SELECT reference, taux_tva FROM articles")}
    site, magasin = site_demande(), reglage("emplacement_caisse") or ""
    empl_vente = emplacement_des_ventes() if site else {}
    for l in db().execute(
            "SELECT v.id, v.date, v.paiement, v.statut, l.reference, l.nom, l.quantite, l.prix_unitaire, l.total, l.taux_tva "
            "FROM ventes v JOIN ventes_lignes l ON l.vente = v.id WHERE v.date BETWEEN ? AND ? ORDER BY v.id, l.id",
            (du.isoformat(), au.isoformat() + " 23:59:59")):
        if site and site_de(empl_vente.get(l[0], magasin), magasin) != site:
            continue
        t = l[9] if l[9] is not None else taux_de(fiches.get(l[4]))
        h = l[8] / (1 + t / 100)
        w.writerow([l[0], l[1], MODES.get(l[2], l[2]), "annulée" if l[3] == "annulee" else "", l[4], l[5], l[6],
                    nombre_csv(l[7]), nombre_csv(l[8]), f"{t:g}".replace(".", ","), nombre_csv(h), nombre_csv(l[8] - h)])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=journal_ventes_{site + '_' if site else ''}{du}_{au}.csv"})


@app.get("/rapport/stock.csv")
def rapport_stock():
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    w.writerow(["reference", "article", "categorie", "emplacement", "pieces", "prix_achat", "valeur_achat",
                "prix_vente_tvac", "valeur_vente_tvac"])
    fiches = {a["reference"]: a for a in db().execute("SELECT * FROM articles")}
    total = 0
    site, magasin = site_demande(), reglage("emplacement_caisse") or ""
    for (ref, empl), v in sorted(stock_actuel(inventaire_actif()["id"]).items(),
                                 key=lambda x: (cle_naturelle(x[0][0]), cle_naturelle(x[0][1]))):
        if v["stock"] <= 0 or (site and site_de(empl, magasin) != site):
            continue
        f = fiches.get(ref)
        pa, pv = ((f["prix"] or 0), (f["prix_vente"] or 0)) if f else (0, 0)
        total += v["stock"] * pa
        w.writerow([ref, f["nom"] if f else "", f["categorie"] if f else "", empl, v["stock"], nombre_csv(pa),
                    nombre_csv(v["stock"] * pa), nombre_csv(pv), nombre_csv(v["stock"] * pv)])
    w.writerow(["", "TOTAL", "", "", "", "", nombre_csv(total), "", ""])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=stock_valorise_{(site + '_') if site else ''}{datetime.now():%Y-%m-%d}.csv"})


@app.get("/")
def demarrage():
    inv = inventaire_actif()
    jour = db().execute(
        "SELECT COUNT(*) nb, COALESCE(SUM(total), 0) total FROM ventes WHERE statut = 'ok' AND date LIKE ?",
        (datetime.now().strftime("%Y-%m-%d") + "%",)).fetchone()
    return render_template_string(
        entete("Bienvenue", "demarrage") + PAGE_DEMARRAGE, inv=inv, jour=jour, euros=euros,
        nb_saisies=db().execute("SELECT COUNT(*) FROM saisies WHERE inventaire = ?", (inv["id"],)).fetchone()[0],
        nb_articles=db().execute("SELECT COUNT(*) FROM articles").fetchone()[0],
    )


# ---------------------------------------------------------------- point de vente (ébauche)

PAGE_CAISSE = """
<div class="pos">
 <section class="pos-articles">
  <div class="pos-haut">
   <input id="scan" class="recherche" placeholder="🔍 N° d'article, code-barres ou nom… (3*06885 = 3 pièces)" autocomplete="off" autofocus>
   <button class="petit" id="bascule-pave" title="Pavé numérique">🔢</button>
   <button class="petit" id="ouvrir-transfert" title="Transférer du stock vers le magasin" style="font-size:16px">🔁 Transfert</button>
   <button class="petit" id="ouvrir-tiroir" title="Ouvrir le tiroir-caisse" style="font-size:16px" hidden>💰 Tiroir</button>
   <button class="petit" id="plein-ecran" title="Plein écran (Échap pour quitter)" style="font-size:16px">⛶ Plein écran</button>
  </div>
  <div id="pave" class="pave">
   <div class="pave-touches">
    <button data-t="7">7</button><button data-t="8">8</button><button data-t="9">9</button><button data-t="⌫" class="gris">⌫</button>
    <button data-t="4">4</button><button data-t="5">5</button><button data-t="6">6</button><button data-t="C" class="gris">C</button>
    <button data-t="1">1</button><button data-t="2">2</button><button data-t="3">3</button><button data-t="×" class="gris" title="Quantité × article">×</button>
    <button data-t="0" class="large">0</button><button data-t="-">-</button><button data-t="OK" class="ok-touche">OK</button>
   </div>
   <div class="pave-droite">
    <div class="fav-titre">⭐ Favoris <span>les plus vendus · un toucher = ajouté au ticket</span></div>
    <div id="fav-rapides" class="fav-rapides"></div>
    <div class="pave-aide">Pavé : tapez le <b>n° d'article</b> puis <b>OK</b> · plusieurs pièces : <b>3 × n°</b> puis OK.</div>
   </div>
  </div>
  <div id="message" class="pos-message"></div>
  <div class="pos-cats" id="cats"></div>
  <div class="pos-grille" id="grille"></div>
 </section>
 <aside class="pos-ticket">
  <div class="pos-ticket-titre"><h3>🧾 Ticket en cours</h3><a class="lien" href="/caisse/ventes">Ventes du jour</a></div>
  {% if emplacement %}<div class="nom">📍 Stock déduit de : <b>{{ emplacement }}</b></div>
  {% else %}<div class="pos-message mauvais" style="font-size:13px">⚠ Emplacement de la caisse non défini :
   les ventes ne sont rattachées à aucun emplacement. <a href="/maintenance">Le définir</a></div>{% endif %}
  <div id="lignes" class="pos-lignes"></div>
  <div class="pos-total"><span>Total</span><b id="total">0,00 €</b></div>
  <div class="pos-actions">
   <button class="petit rouge" id="vider">✕ Annuler le ticket</button>
   <button class="gros" id="encaisser">💶 Encaisser</button>
  </div>
 </aside>
</div>
<div class="voile" id="voile-transfert">
 <div class="fenetre">
  <h3>🔁 Transfert vers le magasin</h3>
  <label class="lib-champ">Article</label>
  <div class="pos-haut"><input id="tr-ref" class="recherche" placeholder="N° d'article ou code-barres" autocomplete="off">
   <button class="petit" id="tr-chercher">Chercher</button></div>
  <div id="tr-article" class="tr-article"></div>
  <div id="tr-zone" style="display:none">
   <label class="lib-champ">Depuis</label>
   <div class="modes" id="tr-sources"></div>
   <label class="lib-champ">Nombre de pièces</label>
   <div class="tr-qte"><button id="tr-moins">−</button><input id="tr-q" type="number" min="1" value="1" inputmode="numeric"><button id="tr-plus">+</button></div>
   <div class="nom">Vers : <b>{{ emplacement or "(magasin non défini)" }}</b></div>
  </div>
  <div id="tr-message" class="pos-message"></div>
  <div class="pos-actions"><button class="petit" id="tr-fermer">‹ Fermer</button><button class="gros" id="tr-valider" disabled>✔ Transférer</button></div>
 </div>
</div>
<div class="voile" id="voile">
 <div class="fenetre">
  <div id="etape-paiement">
   <h3>Encaisser <span id="a-payer"></span></h3>
   <div class="modes">
    <button data-mode="especes" class="mode actif">💶 Espèces</button>
    <button data-mode="carte" class="mode">💳 Carte</button>
    <button data-mode="virement" class="mode">🏦 Virement</button>
   </div>
   <div id="zone-especes">
    <label class="lib-champ">Montant reçu</label>
    <input id="recu" inputmode="decimal" class="recherche" style="font-size:24px;width:100%">
    <div class="billets" id="billets"></div>
    <div class="rendu">À rendre : <b id="rendu">—</b></div>
   </div>
   <div class="pos-actions"><button class="petit" id="retour">‹ Retour</button><button class="gros" id="valider">✔ Valider la vente</button></div>
  </div>
  <div id="etape-fin" style="display:none;text-align:center">
   <div style="font-size:52px">✅</div><h3 id="fin-titre"></h3><p id="fin-rendu" style="font-size:20px"></p>
   <div id="fin-alertes" class="fin-alertes"></div>
   <div class="pos-actions" style="justify-content:center">
    <a class="petit" id="imprimer" target="_blank" style="text-decoration:none">🖨 Imprimer le ticket</a>
    <button class="gros" id="nouvelle">＋ Nouvelle vente</button></div>
  </div>
 </div>
</div>
<script>
const ARTICLES = {{ articles|tojson }};
const CATEGORIES = {{ categories|tojson }};   // aussi celles qui n'ont pas encore d'article
let FAVORIS = {{ favoris|tojson }};             // épinglés puis les plus vendus
let gererFavoris = false;                       // mode « ★ Gérer les favoris » : étoile sur chaque tuile
const estEpingle = ref => FAVORIS.some(f => f.reference === ref && f.epingle);
const euro = new Intl.NumberFormat('fr-BE', {style: 'currency', currency: 'EUR'});
const norm = s => (s || '').toString().toLowerCase().normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').replace(/[^a-z0-9]/g, '');
let panier = [], categorie = null, mode = 'especes';
const $ = id => document.getElementById(id);

function icone(a) {
  const c = norm(a.categorie + ' ' + a.nom);
  if (/bougie|neuvaine|veilleuse|stundenbrenner/.test(c)) return '🕯️';
  if (/statue|vierge|ange|buste/.test(c)) return '⛪';
  if (/croix|cadre|calice|boule|objet/.test(c)) return '✝️';
  if (/medaille|chapelet|bijou/.test(c)) return '🏅';
  return '📦';
}

function lirePrix(t) { const v = parseFloat((t || '').replace(',', '.').replace(/[^0-9.]/g, '')); return isNaN(v) || v < 0 ? null : v; }

function ajouter(a) {
  let prix = a.prix_vente;
  if (!prix) {
    const t = prompt('Prix de vente de ' + a.reference + ' (' + a.nom + ') ?', '');
    prix = lirePrix(t); if (prix === null) return;
  }
  const l = panier.find(x => x.reference === a.reference && x.prix === prix);
  if (l) l.quantite++; else panier.push({reference: a.reference, nom: a.nom, prix: prix, quantite: 1});
  dessinerTicket();
}

const MAGASIN = {{ emplacement|tojson }};
const stockBas = a => a.stock_min > 0 && (a.stock || 0) <= a.stock_min;
const enAlerte = a => a.recompter || stockBas(a);

// categorie : null = écran des catégories, '*' = tous les articles, '⚠' = alertes, '' = sans catégorie
const codeCat = c => encodeURIComponent(JSON.stringify(c));
function dessinerAccueilCats() {
  const groupes = new Map();
  CATEGORIES.forEach(c => groupes.set(c, []));
  ARTICLES.forEach(a => { const c = a.categorie || ''; if (!groupes.has(c)) groupes.set(c, []); groupes.get(c).push(a); });
  const cats = [...groupes.keys()].sort((x, y) => (x === '') - (y === '') || x.localeCompare(y, 'fr'));
  const alertes = ARTICLES.filter(enAlerte).length;
  const fav = favEnHaut() ? [] : listeFavoris();
  $('grille').innerHTML = (fav.length ? `<div class="pos-titre">⭐ Favoris — les plus vendus</div>`
      + fav.map(([a, f]) => tuileArticle(a, f)).join('') + `<div class="pos-titre">🗂️ Catégories</div>` : '')
    + cats.map(c => {
      const l = groupes.get(c), photo = l.find(a => a.photo), nbA = l.filter(enAlerte).length;
      return `<button class="tuile-cat ${l.length ? '' : 'vide'}" data-cat="${codeCat(c)}">
        ${nbA ? `<span class="t-alerte">⚠ ${nbA}</span>` : ''}
        ${photo ? `<img src="${photo.photo}" loading="lazy">` : `<span class="sans-photo">${icone(l[0] || {categorie: c, nom: ''})}</span>`}
        <b>${c || 'Sans catégorie'}</b><span class="t-nom">${l.length ? l.length + ' article' + (l.length > 1 ? 's' : '') : 'aucun article pour l’instant'}</span></button>`;
    }).join('')
    + `<button class="tuile-cat autre" data-cat="${codeCat('*')}"><span class="sans-photo">🗂️</span><b>Tous les articles</b>
       <span class="t-nom">${ARTICLES.length} articles</span></button>`
    + (alertes ? `<button class="tuile-cat alerte" data-cat="${codeCat('⚠')}"><span class="sans-photo">⚠️</span><b>Alertes stock</b>
       <span class="t-nom">${alertes} article${alertes > 1 ? 's' : ''}</span></button>` : '');
}

function dessinerGrille() {
  const q = norm($('scan').value);
  if (categorie === null && !q) { dessinerAccueilCats(); return; }   // premier écran : les catégories
  const vide = '<p class="rien">Aucun article' + (categorie && categorie !== '*' && categorie !== '⚠' ? ' dans « ' + categorie
    + ' » : choisissez cette catégorie sur la fiche des articles (page Articles).' : '') + '</p>';
  const liste = ARTICLES.filter(a => (categorie === null || categorie === '*' || (categorie === '⚠' ? enAlerte(a) : (a.categorie || '') === categorie)) &&
     (!q || norm(a.reference).includes(q) || norm(a.nom).includes(q) || norm(a.code_barre).includes(q)));
  $('grille').innerHTML = (categorie === '⚠' && ARTICLES.some(stockBas) ? '<div class="pos-titre aide">📉 Articles sous leur stock minimum au magasin '
      + '<button type="button" class="petit" onclick="reapproImprimer(this)" style="margin-left:10px">🖨 Imprimer le ticket des manquants</button></div>' : '')
    + (gererFavoris ? '<div class="pos-titre aide">★ Touchez l’étoile d’un article pour l’épingler en favori (ou le retirer). Les autres favoris sont les plus vendus.</div>' : '')
    + (liste.slice(0, 240).map(a => tuileArticle(a)).join('') || vide);
}

function tuileArticle(a, fav) {
  const ep = estEpingle(a.reference);
  return `<button class="tuile ${a.recompter ? 'recompter' : stockBas(a) ? 'bas' : ''} ${fav ? 'favori' : ''}" data-ref="${encodeURIComponent(a.reference)}">
       ${a.recompter ? '<span class="t-alerte rouge">⚠ à recompter</span>' : stockBas(a) ? '<span class="t-alerte">stock bas</span>' : ''}
       ${gererFavoris ? `<span class="t-etoile ${ep ? 'oui' : ''}" data-etoile="${encodeURIComponent(a.reference)}" title="Épingler en favori">${ep ? '★' : '☆'}</span>`
         : fav ? `<span class="t-fav">${fav.epingle ? '★' : '🔥 ' + fav.vendus}</span>` : ''}
       ${a.photo ? `<img src="${a.photo}" loading="lazy">` : `<span class="sans-photo">${icone(a)}</span>`}
       <b>${a.reference}</b><span class="t-nom">${a.nom || ''}</span>
       <span class="t-prix ${a.prix_vente ? '' : 'inconnu'}">${a.prix_vente ? euro.format(a.prix_vente) : 'prix ?'}</span>
       ${a.stock === null || a.stock === undefined ? '' : `<span class="t-stock ${a.stock <= 0 ? 'vide' : ''}">stock : ${a.stock}${a.stock_min ? ' / min ' + a.stock_min : ''}</span>`}
     </button>`;
}

const listeFavoris = () => FAVORIS.map(f => [ARTICLES.find(a => a.reference === f.reference), f]).filter(x => x[0]);
const favEnHaut = () => !$('pave').classList.contains('cache');

// zone à droite du pavé numérique : les favoris en petites tuiles, toujours visibles
function dessinerFavRapides() {
  const fav = listeFavoris();
  $('fav-rapides').innerHTML = fav.map(([a, f]) =>
    `<button class="fav-rapide ${stockBas(a) ? 'bas' : ''}" data-ref="${encodeURIComponent(a.reference)}" title="${(a.nom || '').replace(/"/g, '&quot;')}">
       ${a.photo ? `<img src="${a.photo}" loading="lazy">` : `<span class="fr-ic">${icone(a)}</span>`}
       <span class="fr-txt"><b>${a.reference}</b><small>${a.nom || ''}</small>
         <em class="${a.prix_vente ? '' : 'inconnu'}">${a.prix_vente ? euro.format(a.prix_vente) : 'prix ?'}</em></span>
       <span class="fr-badge">${f.epingle ? '★' : '🔥' + f.vendus}</span>
     </button>`).join('')
    || '<p class="fav-vide">Les articles les plus vendus apparaîtront ici après les premières ventes.<br>Vous pouvez aussi en épingler : bouton « ★ Gérer les favoris » sous le pavé.</p>';
}

async function basculerFavori(ref) {
  const ep = !estEpingle(ref);
  try {
    const r = await fetch('/caisse/favori', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                             body: JSON.stringify({reference: ref, epingle: ep})});
    if (!r.ok) throw new Error();
    const f = FAVORIS.find(x => x.reference === ref);
    if (ep) { if (f) f.epingle = true; else FAVORIS.unshift({reference: ref, vendus: 0, epingle: true}); }
    else if (f) { if (f.vendus) f.epingle = false; else FAVORIS = FAVORIS.filter(x => x.reference !== ref); }
    FAVORIS.sort((x, y) => (y.epingle - x.epingle) || (y.vendus - x.vendus));
    dessinerGrille(); dessinerFavRapides();
  } catch (e) { alert('Favori non enregistré (serveur injoignable ?)'); }
}

function dessinerCats() {
  const cats = [...new Set([...CATEGORIES, ...ARTICLES.map(a => a.categorie).filter(Boolean)])].sort((x, y) => x.localeCompare(y, 'fr'));
  const nb = ARTICLES.filter(enAlerte).length;
  if (categorie === '⚠' && !nb) categorie = null;
  if (ARTICLES.some(a => !a.categorie)) cats.push('');
  $('cats').innerHTML = `<button class="${categorie === null ? 'actif' : ''}" data-cat="${codeCat(null)}">🗂️ Catégories</button>`
    + [...cats, '*'].map(c =>
    `<button class="${c === categorie ? 'actif' : ''}" data-cat="${codeCat(c)}">${c === '*' ? 'Tous' : c || 'Sans catégorie'}</button>`).join('')
    + (nb ? `<button class="alerte ${categorie === '⚠' ? 'actif' : ''}" data-cat="${codeCat('⚠')}">⚠ Alertes stock (${nb})</button>` : '')
    + `<button class="gerer-fav ${gererFavoris ? 'actif' : ''}" data-gerer="1">★ ${gererFavoris ? 'Terminer les favoris' : 'Gérer les favoris'}</button>`;
}

function total() { return panier.reduce((s, l) => s + l.prix * l.quantite, 0); }

function dessinerTicket() {
  $('lignes').innerHTML = panier.length ? panier.map((l, i) =>
    `<div class="ligne-ticket">
       <div class="lt-nom"><b>${l.reference}</b><span>${l.nom || ''}</span>
         <a href="#" data-prix="${i}" class="lt-pu">${euro.format(l.prix)} / pc ✎</a></div>
       <div class="lt-qte"><button data-moins="${i}">−</button><span>${l.quantite}</span><button data-plus="${i}">+</button></div>
       <div class="lt-total">${euro.format(l.prix * l.quantite)}</div>
     </div>`).join('') : '<p class="rien">Touchez un article ou scannez un code-barres</p>';
  $('total').textContent = euro.format(total());
  $('encaisser').disabled = !panier.length;
}

$('grille').addEventListener('click', e => {
  const et = e.target.closest('[data-etoile]');
  if (et) { e.stopPropagation(); basculerFavori(decodeURIComponent(et.dataset.etoile)); return; }
  const tc = e.target.closest('.tuile-cat');
  if (tc) { categorie = JSON.parse(decodeURIComponent(tc.dataset.cat)); dessinerCats(); dessinerGrille(); $('grille').scrollTop = 0; return; }
  const t = e.target.closest('.tuile'); if (!t) return;
  ajouter(ARTICLES.find(a => a.reference === decodeURIComponent(t.dataset.ref)));
  $('scan').focus();
});
$('cats').addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  if (b.dataset.gerer) { gererFavoris = !gererFavoris; if (gererFavoris && categorie === null) categorie = '*'; dessinerCats(); dessinerGrille(); return; }
  categorie = JSON.parse(decodeURIComponent(b.dataset.cat));
  dessinerCats(); dessinerGrille();
});
$('lignes').addEventListener('click', e => {
  const d = e.target.dataset;
  if (d.plus !== undefined) panier[d.plus].quantite++;
  else if (d.moins !== undefined) { if (--panier[d.moins].quantite <= 0) panier.splice(d.moins, 1); }
  else if (d.prix !== undefined) {
    e.preventDefault();
    const v = lirePrix(prompt('Nouveau prix unitaire pour ' + panier[d.prix].reference, panier[d.prix].prix.toFixed(2).replace('.', ',')));
    if (v !== null) panier[d.prix].prix = v;
  } else return;
  dessinerTicket();
});
$('scan').addEventListener('input', dessinerGrille);

// ---- saisie du n° d'article (clavier, lecteur de codes-barres ou pavé numérique)
const sansZeros = s => norm(s).replace(/^0+(?=.)/, '');
function message(texte, ok) {
  $('message').textContent = texte; $('message').className = 'pos-message ' + (ok ? 'bon' : 'mauvais');
  clearTimeout(message.t); message.t = setTimeout(() => { $('message').textContent = ''; }, 4000);
}
function trouver(v) {
  return ARTICLES.find(x => x.code_barre && x.code_barre === v)                 // code-barres exact
    || ARTICLES.find(x => norm(x.reference) === norm(v))                          // n° d'article exact
    || ARTICLES.find(x => sansZeros(x.reference) === sansZeros(v))                // 6885 = 06885
    || (l => l.length === 1 ? l[0] : null)(ARTICLES.filter(x =>                   // un seul résultat
         norm(x.reference).includes(norm(v)) || norm(x.nom).includes(norm(v))));
}
function valider_saisie() {
  let v = $('scan').value.trim(); if (!v) return;
  let q = 1;
  const m = v.match(/^(\\d+)\\s*[x×*]\\s*(.+)$/i);                                    // 3*06885, 3 x 06885
  if (m) { q = parseInt(m[1], 10); v = m[2].trim(); }
  const a = trouver(v);
  if (!a) { message('✖ Article « ' + v + ' » introuvable', false); return; }
  const avant = panier.length;
  for (let i = 0; i < q; i++) { ajouter(a); if (i === 0 && panier.length === avant && !panier.some(l => l.reference === a.reference)) return; }
  message('✔ ' + q + ' × ' + a.reference + (a.nom ? ' — ' + a.nom : ''), true);
  $('scan').value = ''; dessinerGrille();
}
$('scan').addEventListener('keydown', e => { if (e.key === 'Enter') valider_saisie(); });
$('pave').addEventListener('click', e => {
  const f = e.target.closest('.fav-rapide');
  if (f) { ajouter(ARTICLES.find(a => a.reference === decodeURIComponent(f.dataset.ref))); $('scan').focus(); return; }
  const t = e.target.closest('.pave-touches button'); if (!t) return;
  const c = t.dataset.t, champ = $('scan');
  if (c === 'OK') valider_saisie();
  else if (c === 'C') champ.value = '';
  else if (c === '⌫') champ.value = champ.value.slice(0, -1);
  else if (c === '×') { if (/^\\d+$/.test(champ.value)) champ.value += '×'; }
  else champ.value += c;
  dessinerGrille();
});
try { if (localStorage.getItem('pave') === 'cache') $('pave').classList.add('cache'); } catch (e) {}

// ---- plein écran : la caisse occupe tout l'écran (menu du site masqué) ; Échap ou le bouton pour revenir
const enPleinEcran = () => !!(document.fullscreenElement || document.webkitFullscreenElement);
$('plein-ecran').addEventListener('click', async () => {
  const d = document.documentElement;
  try {
    if (enPleinEcran()) await (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    else await (d.requestFullscreen || d.webkitRequestFullscreen).call(d);
  } catch (e) { message('Plein écran refusé par le navigateur (touche F11 sur un PC).', false); }
  $('scan').focus();
});
function majPleinEcran() {
  const plein = enPleinEcran();
  document.body.classList.toggle('pos-plein', plein);
  $('plein-ecran').textContent = plein ? '✕ Quitter le plein écran' : '⛶ Plein écran';
}
document.addEventListener('fullscreenchange', majPleinEcran);

// la grille d'articles prend la hauteur restante de l'écran : c'est elle qui défile (grand ascenseur), pas la page
function ajusterHauteur() {
  const g = $('grille');
  if (window.innerWidth <= 900) { g.style.maxHeight = ''; return; }
  const h = window.innerHeight - g.getBoundingClientRect().top - window.scrollY - 30;
  g.style.maxHeight = Math.max(260, h) + 'px';
}
window.addEventListener('resize', ajusterHauteur);
document.addEventListener('fullscreenchange', () => setTimeout(ajusterHauteur, 50));
document.addEventListener('webkitfullscreenchange', () => setTimeout(ajusterHauteur, 50));
$('bascule-pave').addEventListener('click', ajusterHauteur);
setTimeout(ajusterHauteur, 0);
document.addEventListener('webkitfullscreenchange', majPleinEcran);
if (!(document.documentElement.requestFullscreen || document.documentElement.webkitRequestFullscreen)) $('plein-ecran').hidden = true;
$('bascule-pave').addEventListener('click', () => {
  $('pave').classList.toggle('cache');
  try { localStorage.setItem('pave', $('pave').classList.contains('cache') ? 'cache' : 'visible'); } catch (e) {}
  dessinerGrille();   // pavé caché : les favoris reviennent dans la grille
});
function viderRecherche() {
  $('scan').value = ''; $('message').textContent = ''; dessinerGrille();
}
$('vider').addEventListener('click', () => {
  if (panier.length && confirm('Annuler le ticket en cours ?')) { panier = []; dessinerTicket(); viderRecherche(); }
});

function majRendu() {
  const r = lirePrix($('recu').value);
  $('rendu').textContent = r === null ? '—' : (r < total() - 0.001 ? 'montant insuffisant' : euro.format(r - total()));
}
$('encaisser').addEventListener('click', () => {
  $('a-payer').textContent = euro.format(total());
  $('recu').value = '';
  const t = total();
  const billets = [t, Math.ceil(t / 5) * 5, Math.ceil(t / 10) * 10, Math.ceil(t / 20) * 20, Math.ceil(t / 50) * 50, 100]
    .filter((v, i, a) => v >= t && a.indexOf(v) === i).slice(0, 5);
  $('billets').innerHTML = billets.map((v, i) => `<button data-v="${v}">${i === 0 ? 'Compte juste' : euro.format(v)}</button>`).join('');
  majRendu();
  $('etape-paiement').style.display = ''; $('etape-fin').style.display = 'none';
  $('voile').classList.add('ouvert');
});
$('billets').addEventListener('click', e => { const v = e.target.dataset.v; if (v) { $('recu').value = (+v).toFixed(2).replace('.', ','); majRendu(); } });
$('recu').addEventListener('input', majRendu);
document.querySelectorAll('.mode').forEach(b => b.addEventListener('click', () => {
  mode = b.dataset.mode;
  document.querySelectorAll('.mode').forEach(x => x.classList.toggle('actif', x === b));
  $('zone-especes').style.display = mode === 'especes' ? '' : 'none';
}));
$('retour').addEventListener('click', () => $('voile').classList.remove('ouvert'));
$('valider').addEventListener('click', async () => {
  const recu = mode === 'especes' ? lirePrix($('recu').value) : null;
  if (mode === 'especes' && recu !== null && recu < total() - 0.001) { alert('Montant reçu insuffisant'); return; }
  $('valider').disabled = true;
  try {
    const r = await fetch('/caisse/vente', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({lignes: panier, paiement: mode, recu: recu})});
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.erreur || 'erreur');
    $('fin-titre').textContent = 'Vente n° ' + d.id + ' enregistrée — ' + euro.format(d.total);
    $('fin-rendu').textContent = d.rendu ? 'À rendre : ' + euro.format(d.rendu) : '';
    $('imprimer').href = '/caisse/ticket/' + d.id + '?imprimer=1';
    $('etape-paiement').style.display = 'none'; $('etape-fin').style.display = '';
    panier.forEach(l => { const a = ARTICLES.find(x => x.reference === l.reference);   // stock affiché sur les tuiles
      if (a) a.stock = (a.stock === null || a.stock === undefined ? 0 : a.stock) - l.quantite; });
    (d.alertes || []).forEach(al => { const a = ARTICLES.find(x => x.reference === al.reference);
      if (a) { a.stock = al.stock; if (al.genre === 'negatif') a.recompter = true; } });
    $('fin-alertes').innerHTML = (d.alertes || []).map(al => al.genre === 'negatif'
      ? `<div class="al rouge">⚠ <b>${al.reference}</b> ${al.nom || ''} : stock négatif (${al.stock}) au magasin.
         <br>Un nouveau comptage est demandé (il apparaît sur le téléphone).</div>`
      : `<div class="al">📉 <b>${al.reference}</b> ${al.nom || ''} : plus que ${al.stock} pièce(s) au magasin (minimum ${al.stock_min}).</div>`).join('')
      + ((d.alertes || []).some(al => al.genre !== 'negatif')
         ? '<button type="button" class="petit" onclick="reapproImprimer(this)" style="margin-top:6px">🖨 Imprimer le ticket des manquants</button>' : '');
    $('imprimer').textContent = IMPR.mode !== 'navigateur' && IMPR.auto ? '🖨 Réimprimer le ticket' : '🖨 Imprimer le ticket';
    apresVente(d.id, mode);                             // ticket et tiroir (imprimante tickets / tiroir-caisse)
    panier = []; dessinerTicket(); dessinerCats();
    viderRecherche();                                   // vente faite : zone de recherche remise à blanc
  } catch (err) { alert('Vente non enregistrée : ' + err.message); }
  $('valider').disabled = false;
});
$('nouvelle').addEventListener('click', () => {           // client suivant : retour à l'écran des catégories
  $('voile').classList.remove('ouvert'); categorie = null; dessinerCats(); viderRecherche(); $('scan').focus(); });


// ---- imprimante tickets et tiroir-caisse (réglages : Maintenance → Imprimante tickets et tiroir-caisse)
const IMPR = {{ impression|tojson }};
let derniereVente = null;
async function versPont(chemin, cible, data, vitesse) {
  let r;
  try {
    r = await fetch(IMPR.pont + chemin, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                         body: JSON.stringify({cible: cible, data: data, vitesse: vitesse || 9600})});
  } catch (e) { throw new Error('pont d’impression injoignable sur ce PC (installé et démarré ?)'); }
  const d = await r.json(); if (!d.ok) throw new Error(d.erreur || 'erreur');
}
async function imprimerTicket(id, avecTiroir) {
  const tiroirImpr = avecTiroir && IMPR.tiroir_mode === 'imprimante';
  if (IMPR.mode === 'pont') {
    const d = await (await fetch('/caisse/ticket/' + id + '/escpos?tiroir=' + (tiroirImpr ? 1 : 0))).json();
    if (!d.ok) throw new Error(d.erreur);
    await versPont('/imprimer', IMPR.cible, d.data);
  } else if (IMPR.mode === 'reseau') {
    const d = await (await fetch('/caisse/ticket/' + id + '/imprimer', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                                      body: JSON.stringify({tiroir: tiroirImpr})})).json();
    if (!d.ok) throw new Error(d.erreur);
  } else window.open('/caisse/ticket/' + id + '?imprimer=1', '_blank');
  return tiroirImpr;   // le tiroir s'est ouvert avec le ticket
}
async function ouvrirTiroir() {
  if (IMPR.tiroir_mode === 'module') return versPont('/tiroir', IMPR.tiroir_cible, IMPR.tiroir_b64, IMPR.tiroir_vitesse);
  if (IMPR.tiroir_mode !== 'imprimante') return;
  if (IMPR.mode === 'reseau') {
    const d = await (await fetch('/caisse/tiroir', {method: 'POST'})).json(); if (!d.ok) throw new Error(d.erreur);
  } else return versPont('/tiroir', IMPR.cible, IMPR.tiroir_b64);
}
async function apresVente(id, paiement) {
  derniereVente = id;
  const tiroir = IMPR.tiroir_mode !== 'aucun' && (IMPR.tiroir_quand === 'toujours' || (IMPR.tiroir_quand === 'especes' && paiement === 'especes'));
  let ouvert = false;
  try { if (IMPR.mode !== 'navigateur' && IMPR.auto) ouvert = await imprimerTicket(id, tiroir); }
  catch (e) { $('fin-alertes').insertAdjacentHTML('afterbegin', '<div class="al rouge">🖨 Ticket non imprimé : ' + e.message + '</div>'); }
  try { if (tiroir && !ouvert) await ouvrirTiroir(); }
  catch (e) { $('fin-alertes').insertAdjacentHTML('afterbegin', '<div class="al rouge">💰 Tiroir non ouvert : ' + e.message + '</div>'); }
}
if (IMPR.tiroir_mode !== 'aucun') $('ouvrir-tiroir').hidden = false;
$('ouvrir-tiroir').addEventListener('click', async () => {
  try { await ouvrirTiroir(); message('💰 Tiroir ouvert', true); } catch (e) { message('✖ Tiroir : ' + e.message, false); }
  $('scan').focus();
});
$('imprimer').addEventListener('click', async e => {
  if (IMPR.mode === 'navigateur' || !derniereVente) return;    // fenêtre d'impression du navigateur (lien normal)
  e.preventDefault();
  try { await imprimerTicket(derniereVente, false); $('imprimer').textContent = '✔ Ticket imprimé — réimprimer'; }
  catch (err) { alert('Ticket non imprimé : ' + err.message); }
});

// ---- transfert d'un emplacement vers le magasin
let trArticle = null, trSource = null;
function trMessage(t, ok) { $('tr-message').textContent = t; $('tr-message').className = 'pos-message ' + (ok ? 'bon' : 'mauvais'); }
function ouvrirTransfert(ref) {
  $('tr-ref').value = ref || ''; $('tr-article').innerHTML = ''; $('tr-zone').style.display = 'none';
  $('tr-valider').disabled = true; trMessage('', true); trArticle = null;
  $('voile-transfert').classList.add('ouvert');
  if (ref) chercherTransfert(); else $('tr-ref').focus();
}
async function chercherTransfert() {
  const v = $('tr-ref').value.trim(); if (!v) return;
  const a = trouver(v);
  if (!a) { trMessage('✖ Article « ' + v + ' » introuvable', false); return; }
  trMessage('', true);
  try {
    const d = await (await fetch('/api/stock/' + encodeURIComponent(a.reference))).json();
    if (!d.ok) throw new Error(d.erreur);
    trArticle = a;
    const ici = (d.stocks.find(s => s.emplacement === MAGASIN) || {stock: 0}).stock;
    $('tr-article').innerHTML = `<b>${a.reference}</b> ${a.nom || ''}<br><span class="nom">Au magasin : ${ici} pièce(s)${a.stock_min ? ' — minimum ' + a.stock_min : ''}</span>`;
    const autres = d.emplacements.filter(e => e !== MAGASIN).map(e => ({emplacement: e,
      stock: (d.stocks.find(s => s.emplacement === e) || {stock: 0}).stock}));
    d.stocks.forEach(s => { if (s.emplacement !== MAGASIN && !autres.some(x => x.emplacement === s.emplacement)) autres.push(s); });
    autres.sort((x, y) => y.stock - x.stock);
    if (!autres.length) { trMessage('Aucun autre emplacement défini.', false); return; }
    $('tr-sources').innerHTML = autres.map(s => `<button class="mode" data-e="${encodeURIComponent(s.emplacement)}">📍 ${s.emplacement || '—'}<br><small>${s.stock} pc</small></button>`).join('');
    choisirSource(autres[0].emplacement);
    const manque = a.stock_min ? Math.max(1, a.stock_min - ici + 1) : 1;
    $('tr-q').value = Math.min(manque, Math.max(1, autres[0].stock));
    $('tr-zone').style.display = ''; $('tr-valider').disabled = !MAGASIN;
    if (!MAGASIN) trMessage('Emplacement du magasin non défini (Maintenance).', false);
  } catch (err) { trMessage('✖ ' + err.message, false); }
}
function choisirSource(e) {
  trSource = e;
  document.querySelectorAll('#tr-sources .mode').forEach(b => b.classList.toggle('actif', decodeURIComponent(b.dataset.e) === e));
}
$('ouvrir-transfert').addEventListener('click', () => ouvrirTransfert($('scan').value.trim()));
$('tr-chercher').addEventListener('click', chercherTransfert);
$('tr-ref').addEventListener('keydown', e => { if (e.key === 'Enter') chercherTransfert(); });
$('tr-sources').addEventListener('click', e => { const b = e.target.closest('.mode'); if (b) choisirSource(decodeURIComponent(b.dataset.e)); });
$('tr-moins').addEventListener('click', () => { $('tr-q').value = Math.max(1, (+$('tr-q').value || 1) - 1); });
$('tr-plus').addEventListener('click', () => { $('tr-q').value = (+$('tr-q').value || 0) + 1; });
$('tr-fermer').addEventListener('click', () => { $('voile-transfert').classList.remove('ouvert'); $('scan').focus(); });
$('tr-valider').addEventListener('click', async () => {
  const q = parseInt($('tr-q').value, 10);
  if (!trArticle || !(q > 0)) { trMessage('Quantité invalide', false); return; }
  $('tr-valider').disabled = true;
  try {
    const r = await fetch('/stock/transfert', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({reference: trArticle.reference, source: trSource, destination: MAGASIN, quantite: q})});
    const d = await r.json();
    if (!d.ok) throw new Error(d.message);
    trArticle.stock = d.stock_destination; trArticle.recompter = d.recompter;
    dessinerCats(); dessinerGrille();
    await chercherTransfert();                          // stocks à jour dans la fenêtre
    trMessage('✔ ' + d.message, true);
    setTimeout(() => { $('voile-transfert').classList.remove('ouvert'); $('scan').focus(); }, 2500);
  } catch (err) { trMessage('✖ ' + err.message, false); $('tr-valider').disabled = false; }
});
dessinerCats(); dessinerGrille(); dessinerTicket(); dessinerFavRapides();
</script>
</main></body></html>"""

STYLE_CAISSE = """<style>
 main{max-width:none;padding:14px 18px}
 .pos{display:grid;grid-template-columns:minmax(0,1fr) 400px;gap:16px;align-items:start}
 @media(max-width:900px){.pos{grid-template-columns:1fr}}
 .pos-articles{background:#fff;border-radius:14px;box-shadow:var(--ombre);padding:14px}
 .pos-haut{display:flex;gap:8px}
 /* écran tactile : ascenseurs larges, faciles à attraper au doigt */
 @supports not selector(::-webkit-scrollbar){.pos-grille,.pos-lignes,.fav-rapides,html{scrollbar-width:auto;scrollbar-color:#8aa3c4 #e8eef6}}
 .pos-grille::-webkit-scrollbar,.pos-lignes::-webkit-scrollbar,.fav-rapides::-webkit-scrollbar,html::-webkit-scrollbar{width:28px;height:28px}
 .pos-grille::-webkit-scrollbar-track,.pos-lignes::-webkit-scrollbar-track,.fav-rapides::-webkit-scrollbar-track,html::-webkit-scrollbar-track{background:#e8eef6;border-radius:14px}
 .pos-grille::-webkit-scrollbar-thumb,.pos-lignes::-webkit-scrollbar-thumb,.fav-rapides::-webkit-scrollbar-thumb,html::-webkit-scrollbar-thumb{background:#8aa3c4;border-radius:14px;border:4px solid #e8eef6;min-height:70px}
 .pos-grille::-webkit-scrollbar-thumb:active,.pos-lignes::-webkit-scrollbar-thumb:active,.fav-rapides::-webkit-scrollbar-thumb:active{background:var(--bleu)}
 .pos-grille::-webkit-scrollbar-button,.pos-lignes::-webkit-scrollbar-button,.fav-rapides::-webkit-scrollbar-button{display:none}
 body.pos-plein header{display:none}
 body.pos-plein main{padding-top:10px;padding-bottom:10px;max-width:none}
 body.pos-plein .pos-ticket{max-height:calc(100vh - 24px)}
 .pos-haut input{flex:1;font-size:18px;padding:12px 14px;min-width:0}
 .pos-haut .petit{font-size:22px;padding:4px 14px}
 .pave{display:flex;gap:16px;align-items:center;margin-top:10px;flex-wrap:wrap}
 .pave.cache{display:none}
 .pave-touches{display:grid;grid-template-columns:repeat(4,64px);gap:7px}
 .pave-touches button{height:56px;border-radius:11px;border:1px solid #c9d6e8;background:#fff;font-size:22px;font-weight:700;
   cursor:pointer;font-family:inherit;color:var(--texte)}
 .pave-touches button:active{transform:scale(.95);background:var(--bleu-c)}
 .pave-touches .gris{background:#f1f4f8;color:var(--gris)}
 .pave-touches .large{grid-column:span 2}
 .pave-touches .ok-touche{background:var(--vert);color:#fff;border-color:var(--vert)}
 .pave-aide{color:var(--gris);font-size:12.5px;line-height:1.5}
 .pave{align-items:stretch}
 .pave-droite{flex:1;min-width:280px;display:flex;flex-direction:column;gap:6px}
 .fav-titre{font-weight:800;color:var(--bleu);font-size:15px} .fav-titre span{font-weight:500;color:var(--gris);font-size:12.5px;margin-left:6px}
 .fav-rapides{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:6px;align-content:start;
   max-height:206px;overflow-y:auto;padding:1px}
 .fav-rapide{position:relative;display:flex;align-items:center;gap:8px;text-align:left;padding:5px 8px 5px 5px;border-radius:10px;
   border:1px solid var(--bord);border-left:4px solid #f5b400;background:#fffdf5;cursor:pointer;min-height:56px;font:inherit;color:inherit}
 .fav-rapide:hover{background:#fff;box-shadow:0 3px 10px #0f172a1f} .fav-rapide:active{transform:scale(.97)}
 .fav-rapide.bas{border-left-color:var(--orange)}
 .fav-rapide img,.fr-ic{width:44px;height:44px;flex:none;object-fit:cover;border-radius:8px;background:#eef3fb;display:flex;
   align-items:center;justify-content:center;font-size:24px}
 .fr-txt{display:flex;flex-direction:column;min-width:0;line-height:1.2}
 .fr-txt b{font-size:14px} .fr-txt small{font-size:11.5px;color:var(--gris);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 .fr-txt em{font-style:normal;font-weight:700;color:var(--vert);font-size:13px} .fr-txt em.inconnu{color:var(--orange)}
 .fr-badge{position:absolute;top:3px;right:5px;font-size:10.5px;font-weight:800;color:#7a5200}
 .fav-vide{color:var(--gris);font-size:13.5px;margin:6px 0}
 .pos-message{min-height:22px;margin-top:8px;font-weight:600;font-size:15px}
 .pos-message.bon{color:var(--vert)} .pos-message.mauvais{color:var(--rouge)}
 .pos-cats{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
 .pos-cats button{padding:9px 16px;border-radius:999px;border:1px solid #c9d6e8;background:#fff;color:var(--bleu);
   font-weight:600;font-size:15px;cursor:pointer;font-family:inherit}
 .pos-cats button.actif{background:var(--bleu);color:#fff;border-color:var(--bleu)}
 .pos-grille{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:10px;max-height:calc(100vh - 330px);
   overflow:auto;padding:2px}
 .tuile{display:flex;flex-direction:column;align-items:center;gap:3px;background:#f8fafc;border:1px solid var(--bord);
   border-radius:12px;padding:10px 8px;cursor:pointer;font-family:inherit;text-align:center;min-height:170px;
   transition:transform .08s,box-shadow .15s}
 .tuile:hover{box-shadow:0 3px 10px #0f172a1f;background:#fff}
 .tuile:active{transform:scale(.97)}
 .tuile img,.sans-photo{width:76px;height:76px;object-fit:cover;border-radius:10px}
 .sans-photo{display:flex;align-items:center;justify-content:center;background:var(--bleu-c);font-size:38px}
 .tuile b{font-size:14px} .t-nom{font-size:12.5px;color:var(--gris);line-height:1.25;max-height:2.5em;overflow:hidden}
 .t-prix{margin-top:auto;font-weight:700;color:var(--vert);font-size:15px} .t-prix.inconnu{color:var(--orange)}
 .t-stock{font-size:12px;color:var(--gris);background:#eef2f7;border-radius:999px;padding:1px 8px}
 .t-stock.vide{color:#fff;background:var(--rouge)}
 .tuile{position:relative}
 .tuile-cat{position:relative;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px;
   background:#fff;border:1px solid var(--bord);border-top:5px solid var(--bleu);border-radius:14px;padding:16px 10px;
   cursor:pointer;font-family:inherit;min-height:190px;transition:transform .08s,box-shadow .15s}
 .tuile-cat:hover{box-shadow:0 4px 14px #0f172a24} .tuile-cat:active{transform:scale(.97)}
 .tuile-cat img,.tuile-cat .sans-photo{width:96px;height:96px;object-fit:cover;border-radius:12px}
 .tuile-cat .sans-photo{font-size:48px}
 .tuile-cat b{font-size:17px;line-height:1.2;text-align:center}
 .tuile-cat.vide{opacity:.6;border-top-color:#c0c8d2}
 .tuile-cat.autre{border-top-color:var(--gris)} .tuile-cat.alerte{border-top-color:var(--rouge)}
 .tuile.bas{border:2px solid var(--orange);background:#fff8ee}
 .tuile.recompter{border:2px solid var(--rouge);background:#fff3f3}
 .pos-titre{grid-column:1/-1;font-size:17px;font-weight:800;color:var(--bleu);margin:4px 2px -2px}
 .pos-titre.aide{font-size:14px;font-weight:600;color:#7a5200;background:#fff8e6;border:1px solid #f0d48a;border-radius:10px;padding:8px 12px;margin:0}
 .tuile.favori{border-top:4px solid #f5b400}
 .t-fav{position:absolute;top:6px;left:6px;font-size:11.5px;font-weight:800;color:#7a5200;background:#ffe9a8;border-radius:999px;padding:2px 7px}
 .t-etoile{position:absolute;top:2px;left:4px;font-size:30px;line-height:1;color:#b8c2cf;padding:2px 6px;cursor:pointer}
 .t-etoile.oui{color:#f5b400}
 .pos-cats button.gerer-fav{border-color:#f0d48a;color:#7a5200;margin-left:auto}
 .pos-cats button.gerer-fav.actif{background:#f5b400;border-color:#f5b400;color:#fff}
 .t-alerte{position:absolute;top:6px;right:6px;font-size:11px;font-weight:700;color:#fff;background:var(--orange);
   border-radius:999px;padding:2px 7px} .t-alerte.rouge{background:var(--rouge)}
 .pos-cats button.alerte{border-color:var(--rouge);color:var(--rouge)}
 .pos-cats button.alerte.actif{background:var(--rouge);color:#fff}
 .fin-alertes .al{text-align:left;background:#fff8ee;border-left:5px solid var(--orange);border-radius:8px;padding:9px 12px;margin:8px 0;font-size:15px}
 .fin-alertes .al.rouge{background:#fff3f3;border-color:var(--rouge)}
 .tr-article{margin:10px 0;font-size:17px;min-height:24px}
 .tr-qte{display:flex;gap:8px;align-items:center;margin:6px 0 12px}
 .tr-qte input{width:110px;font-size:24px;text-align:center;padding:8px}
 .tr-qte button{width:52px;height:52px;border-radius:10px;border:1px solid #c9d6e8;background:#fff;font-size:26px;cursor:pointer;color:var(--bleu)}
 #tr-sources{grid-template-columns:repeat(auto-fill,minmax(130px,1fr))}
 .pos-ticket{background:#fff;border-radius:14px;box-shadow:var(--ombre);padding:14px;position:sticky;top:14px;
   display:flex;flex-direction:column;max-height:calc(100vh - 170px)}
 .pos-ticket-titre{display:flex;justify-content:space-between;align-items:center}
 .pos-ticket-titre h3{margin:4px 0 8px}
 .pos-lignes{flex:1;overflow:auto;min-height:180px;border-top:1px solid var(--bord);border-bottom:1px solid var(--bord)}
 .ligne-ticket{display:grid;grid-template-columns:1fr auto auto;gap:8px;align-items:center;padding:10px 2px;border-bottom:1px solid #f0f3f7}
 .lt-nom span{display:block;font-size:12.5px;color:var(--gris)} .lt-pu{font-size:12.5px;text-decoration:none}
 .lt-qte{display:flex;align-items:center;gap:6px} .lt-qte span{min-width:24px;text-align:center;font-weight:700;font-size:16px}
 .lt-qte button{width:36px;height:36px;border-radius:9px;border:1px solid #c9d6e8;background:#fff;font-size:20px;cursor:pointer;color:var(--bleu)}
 .lt-total{font-weight:700;min-width:80px;text-align:right}
 .pos-total{display:flex;justify-content:space-between;align-items:baseline;padding:14px 2px;font-size:20px}
 .pos-total b{font-size:32px;color:var(--bleu)}
 .pos-actions{display:flex;gap:10px;justify-content:space-between;align-items:center;margin-top:6px}
 .pos-actions .gros{margin:0;padding:15px 26px;font-size:20px}
 .pos-actions .gros:disabled{opacity:.45;cursor:default}
 .voile{display:none;position:fixed;inset:0;background:#0f172a8c;z-index:10;align-items:center;justify-content:center;padding:16px}
 .voile.ouvert{display:flex}
 .fenetre{background:#fff;border-radius:16px;padding:22px;width:min(520px,100%);box-shadow:0 10px 40px #0005}
 .fenetre h3{margin-top:0;font-size:22px}
 .modes{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:14px}
 .mode,.billets button{padding:14px 8px;border-radius:10px;border:1px solid #c9d6e8;background:#fff;font-size:16px;font-weight:600;
   cursor:pointer;font-family:inherit;color:var(--texte)}
 .mode.actif{background:var(--bleu);color:#fff;border-color:var(--bleu)}
 .billets{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}
 .billets button{padding:10px 14px}
 .rendu{font-size:20px;margin:8px 0 14px} .rendu b{color:var(--vert);font-size:26px}
 .lib-champ{font-weight:700;font-size:13px;color:var(--gris);text-transform:uppercase}
</style>"""


@app.get("/caisse")
def caisse():
    emplacement = reglage("emplacement_caisse")
    stock = {ref: v["stock"] for (ref, empl), v in stock_actuel(inventaire_actif()["id"]).items() if empl == emplacement}
    a_recompter = {r["reference"] for r in recomptages_ouverts() if r["emplacement"] == emplacement}
    articles = []
    for a in db().execute("SELECT * FROM articles ORDER BY categorie = '', categorie, reference"):
        articles.append({"reference": a["reference"], "nom": a["nom"], "categorie": a["categorie"],
                         "prix_vente": a["prix_vente"] or 0, "code_barre": a["code_barre"],
                         "photo": url_photo_article(a["photo"]) if a["photo"] else None,
                         "stock": stock.get(a["reference"]), "stock_min": a["stock_min"] or 0,
                         "recompter": a["reference"] in a_recompter})
    html = entete("Point de vente", "caisse").replace("</head>", STYLE_CAISSE + "</head>", 1) + PAGE_CAISSE
    i = html.rfind("</body>")
    html = html[:i] + SCRIPT_REAPPRO + html[i:]
    return render_template_string(html, articles=articles, emplacement=emplacement, categories=liste_categories(),
                                  favoris=favoris_caisse({a["reference"] for a in articles}),
                                  impression=config_impression_caisse())


NB_FAVORIS = 12      # tuiles « les plus vendus » sur le premier écran de la caisse
JOURS_FAVORIS = 90   # période prise en compte pour les plus vendus


def favoris_epingles():
    try:
        l = json.loads(reglage("caisse_favoris") or "[]")
        return [str(x) for x in l] if isinstance(l, list) else []
    except ValueError:
        return []


def favoris_caisse(refs_connues):
    """Articles en favoris : ceux épinglés à la main, puis les plus vendus des 90 derniers jours
    (toute la période s'il y a encore peu de ventes). [{reference, vendus, epingle}]"""
    def plus_vendus(depuis):
        return db().execute(
            "SELECT l.reference, SUM(l.quantite) q FROM ventes_lignes l JOIN ventes v ON v.id = l.vente "
            "WHERE v.statut != 'annulee' AND v.date >= ? GROUP BY l.reference ORDER BY q DESC LIMIT 60",
            (depuis,)).fetchall()
    debut = (datetime.now() - timedelta(days=JOURS_FAVORIS)).strftime("%Y-%m-%d")
    top = [r for r in plus_vendus(debut) if r[0] in refs_connues]
    if len(top) < NB_FAVORIS:   # pas encore assez de ventes récentes : on complète avec tout l'historique
        deja = {r[0] for r in top}
        top += [r for r in plus_vendus("0000") if r[0] in refs_connues and r[0] not in deja]
    vendus = {r[0]: r[1] for r in top}
    epingles = [r for r in favoris_epingles() if r in refs_connues]
    res = [{"reference": r, "vendus": vendus.get(r, 0), "epingle": True} for r in epingles]
    for r, q in top:
        if len(res) >= max(NB_FAVORIS, len(epingles)):
            break
        if r not in epingles:
            res.append({"reference": r, "vendus": q, "epingle": False})
    return res


@app.post("/caisse/favori")
def caisse_favori():
    """Épingle (ou retire) un article des favoris de la caisse."""
    d = request.get_json(force=True, silent=True) or {}
    ref = str(d.get("reference") or "").strip()
    if not ref:
        return jsonify(ok=False), 400
    l = [r for r in favoris_epingles() if r != ref]
    if d.get("epingle"):
        l.append(ref)
    ecrire_reglage("caisse_favoris", json.dumps(l[:60]))
    return jsonify(ok=True, epingles=l)


@app.post("/caisse/vente")
def caisse_vente():
    d = request.get_json(force=True, silent=True) or {}
    lignes = []
    try:
        for l in d.get("lignes", []):
            q, pu = int(l["quantite"]), round(float(l["prix"]), 2)
            ref = str(l["reference"]).strip()[:60]
            if q <= 0 or pu < 0 or not ref:
                raise ValueError
            lignes.append((ref, str(l.get("nom") or "")[:120], q, pu, round(q * pu, 2)))
    except (KeyError, ValueError, TypeError):
        return jsonify(ok=False, erreur="ligne de ticket invalide"), 400
    if not lignes:
        return jsonify(ok=False, erreur="ticket vide"), 400
    paiement = d.get("paiement") if d.get("paiement") in ("especes", "carte", "virement") else "especes"
    total = round(sum(l[4] for l in lignes), 2)
    recu = d.get("recu")
    recu = round(float(recu), 2) if paiement == "especes" and recu not in (None, "") else None
    if recu is not None and recu < total:
        return jsonify(ok=False, erreur="montant reçu insuffisant"), 400
    rendu = round(recu - total, 2) if recu is not None else None
    cur = db().execute("INSERT INTO ventes (date, total, paiement, recu, rendu) VALUES (?, ?, ?, ?, ?)",
                       (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), total, paiement, recu, rendu))
    vid = cur.lastrowid
    defaut = tva_defaut()
    taux = {a["reference"]: taux_de(a, defaut) for a in db().execute(
        f"SELECT reference, taux_tva FROM articles WHERE reference IN ({','.join('?' * len(lignes))})", [l[0] for l in lignes])}
    db().executemany("INSERT INTO ventes_lignes (vente, reference, nom, quantite, prix_unitaire, total, taux_tva) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", [(vid,) + l + (taux.get(l[0], defaut),) for l in lignes])
    # Stock : les pièces vendues sortent de l'emplacement de la caisse
    inv, empl, maintenant = inventaire_actif()["id"], reglage("emplacement_caisse"), datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db().executemany("INSERT INTO mouvements (date, inventaire, reference, emplacement, quantite, type, vente) "
                     "VALUES (?, ?, ?, ?, ?, 'vente', ?)", [(maintenant, inv, l[0], empl, -l[2], vid) for l in lignes])
    alertes = alertes_stock(inv, empl, {l[0] for l in lignes}, f"vente n° {vid}")
    db().commit()
    return jsonify(ok=True, id=vid, total=total, rendu=rendu, alertes=alertes)


def alertes_stock(inv, empl, refs, origine):
    """Après une vente : stock négatif -> recomptage demandé ; stock <= minimum -> alerte."""
    stocks = stock_actuel(inv)
    alertes = []
    for ref in sorted(refs, key=cle_naturelle):
        s = stocks.get((ref, empl), {}).get("stock", 0)
        a = db().execute("SELECT nom, stock_min FROM articles WHERE reference = ?", (ref,)).fetchone()
        mini = (a["stock_min"] or 0) if a else 0
        if s < 0:
            demander_recomptage(ref, empl, f"Stock négatif ({s}) après la {origine}")
            alertes.append({"reference": ref, "nom": a["nom"] if a else "", "stock": s, "stock_min": mini,
                            "genre": "negatif"})
        elif mini and s <= mini:
            alertes.append({"reference": ref, "nom": a["nom"] if a else "", "stock": s, "stock_min": mini,
                            "genre": "bas"})
    return alertes


@app.post("/stock/transfert")
def stock_transfert():
    """Transfert d'un emplacement vers un autre (par défaut : le magasin). JSON (caisse) ou formulaire (page Stock)."""
    d = request.get_json(silent=True) if request.is_json else request.form
    d = d or {}
    ref = str(d.get("reference") or "").strip()
    a = db().execute("SELECT reference FROM articles WHERE reference = ?", (ref,)).fetchone()
    source = str(d.get("source") or "").strip()
    destination = str(d.get("destination") if d.get("destination") is not None else reglage("emplacement_caisse")).strip()
    try:
        q = int(d.get("quantite") or 0)
    except (TypeError, ValueError):
        q = 0
    if a is None:
        ok, message = False, f"Article « {ref} » introuvable."
    else:
        ok, message = transferer(ref, source, destination, q)
    if request.is_json:
        inv = inventaire_actif()["id"]
        return jsonify(ok=ok, message=message, stock_destination=stock_a(inv, ref, destination) if ok else None,
                       recompter=bool(db().execute("SELECT 1 FROM recomptages WHERE reference = ? AND emplacement = ? "
                                                   "AND statut = 'ouvert'", (ref, destination)).fetchone())), \
            (200 if ok else 400)
    sens = {"sens": "depuis"} if d.get("sens") == "depuis" else {}
    return redirect(url_for("page_transfert", **({"ok": message} if ok else {"err": message, "ref": ref}), **sens))


@app.get("/api/stock/<path:ref>")
def api_stock_article(ref):
    """Stock d'un article par emplacement (fenêtre de transfert de la caisse)."""
    a = db().execute("SELECT reference, nom FROM articles WHERE reference = ?", (ref,)).fetchone()
    if a is None:
        return jsonify(ok=False, erreur="article introuvable"), 404
    stocks = [{"emplacement": e, "stock": v["stock"]} for (r, e), v in stock_actuel(inventaire_actif()["id"]).items()
              if r == ref]
    stocks.sort(key=lambda x: cle_naturelle(x["emplacement"]))
    habituel = db().execute("SELECT emplacement FROM articles WHERE reference = ?", (ref,)).fetchone()[0]
    return jsonify(ok=True, reference=a["reference"], nom=a["nom"], stocks=stocks, emplacement_habituel=habituel,
                   emplacements=liste_emplacements(), magasin=reglage("emplacement_caisse"))


@app.post("/recomptage")
def recomptage_demander():
    ref = (request.form.get("reference") or "").strip()
    empl = (request.form.get("emplacement") or "").strip()
    retour = request.form.get("retour") or url_for("stock")
    if not retour.startswith("/"):
        retour = url_for("stock")
    if ref:
        _, nouveau = demander_recomptage(ref, empl, "Demandé depuis le serveur")
        db().commit()
    sep = "&" if "?" in retour else "?"
    return redirect(retour + sep + "ok=" + quote(f"Recomptage de {ref} à « {empl or '—'} » demandé : "
                                                 "il apparaît sur les téléphones ✓"))


@app.post("/recomptage/<int:rid>/annuler")
def recomptage_annuler(rid):
    db().execute("UPDATE recomptages SET statut = 'annule', fait = ? WHERE id = ? AND statut = 'ouvert'",
                 (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), rid))
    db().commit()
    return redirect(url_for("stock", ok="Demande de recomptage retirée."))


MODES = {"especes": "Espèces", "carte": "Carte", "virement": "Virement"}

PAGE_TICKET = """<!doctype html><html lang="fr"><head><meta charset="utf-8"><title>Ticket {{ v.id }}</title>
<style>
 body{font-family:"Segoe UI",Roboto,system-ui,sans-serif;margin:0;background:#eee}
 .ticket{width:76mm;margin:14px auto;background:#fff;padding:5mm 4mm;font-size:10.5pt;color:#000}
 .centre{text-align:center} img{max-width:46mm;max-height:22mm}
 table{width:100%;border-collapse:collapse;margin:3mm 0} td{padding:1mm 0;vertical-align:top}
 td.n{text-align:right;white-space:nowrap} .sep{border-top:1px dashed #000;margin:2mm 0}
 .total{font-size:14pt;font-weight:700} .petit{font-size:8.5pt;color:#333}
 .annule{color:#c00;font-weight:700;font-size:13pt;border:2px solid #c00;padding:2mm;margin:2mm 0}
 .outils{text-align:center;margin:10px} .outils button{padding:9px 16px;font-size:15px;border-radius:8px;border:0;background:#1F5FAD;color:#fff;cursor:pointer}
 @media print{body{background:#fff} .ticket{margin:0;width:auto} .outils{display:none}}
</style></head><body>
<div class="outils"><button onclick="window.print()">🖨 Imprimer</button></div>
<div class="ticket">
 {% set nom = mag.nom or soc.nom %}{% set adr = mag.adresse or soc.adresse %}{% set tel = mag.telephone or soc.telephone %}
 <div class="centre">{% if logo %}<img src="{{ logo }}"><br>{% endif %}{% if nom %}<b>{{ nom }}</b><br>{% endif %}
  {% if adr %}{% for l in adr.splitlines() %}{{ l }}<br>{% endfor %}{% endif %}{% if tel %}☎ {{ tel }}<br>{% endif %}
  {% if mag.email %}{{ mag.email }}<br>{% endif %}
  {% if soc.nom and soc.nom != nom %}<span class="petit">{{ soc.nom }}</span><br>{% endif %}
  {% if soc.tva %}TVA {{ soc.tva }}<br>{% endif %}<br><b>Ticket n° {{ v.id }}</b><br>
  <span class="petit">{{ v.date[8:10] }}/{{ v.date[5:7] }}/{{ v.date[:4] }} {{ v.date[11:16] }}</span></div>
 {% if v.statut == 'annulee' %}<div class="annule centre">VENTE ANNULÉE</div>{% endif %}
 <div class="sep"></div>
 <table>{% for l in lignes %}<tr><td colspan="2"><b>{{ l.nom or l.reference }}</b><br><span class="petit">{{ l.reference }}</span></td></tr>
  <tr><td class="petit">{{ l.quantite }} × {{ euros(l.prix_unitaire) }}</td><td class="n">{{ euros(l.total) }}</td></tr>{% endfor %}</table>
 <div class="sep"></div>
 <table><tr class="total"><td>TOTAL</td><td class="n">{{ euros(v.total) }}</td></tr>
  <tr><td>{{ modes[v.paiement] }}</td><td class="n">{{ euros(v.recu if v.recu is not none else v.total) }}</td></tr>
  {% if v.rendu %}<tr><td>Rendu</td><td class="n">{{ euros(v.rendu) }}</td></tr>{% endif %}</table>
 {% if recap_tva %}<div class="sep"></div>
 <table class="petit"><tr><td>Taux TVA</td><td class="n">HTVA</td><td class="n">TVA</td></tr>
  {% for r in recap_tva %}<tr><td>{{ r.taux }}</td><td class="n">{{ euros(r.htva) }}</td><td class="n">{{ euros(r.tva) }}</td></tr>{% endfor %}</table>{% endif %}
 <div class="sep"></div>
 <p class="centre">{{ mag.message or 'Merci de votre visite !' }}</p>
 {% if mag.horaires %}<p class="centre petit">Heures d'ouverture :<br>{% for l in mag.horaires.splitlines() %}{{ l }}<br>{% endfor %}</p>{% endif %}
 <p class="centre petit">Ce ticket n'est pas une facture.</p>
</div>
{% if imprimer %}<script>window.onload = function () { window.print(); };</script>{% endif %}
</body></html>"""


# ---------------------------------------------------------------- imprimante tickets (ESC/POS) et tiroir-caisse
# Le PC de caisse est au magasin, le serveur au dépôt : l'imprimante branchée sur le PC de caisse est pilotée par
# le « pont d'impression » (serveur/pont-caisse/pont_caisse.py) qui tourne sur ce PC. La page de caisse demande le
# ticket mis en forme au serveur puis le passe au pont. Une imprimante réseau peut aussi être pilotée par le serveur.
IMPR_DEFAUTS = {"mode": "navigateur", "pont": "http://127.0.0.1:8765", "cible": "/dev/usb/lp0", "reseau": "",
                "largeur": "48", "codes": "cp858", "logo": "1", "auto": "1", "couper": "1",
                "tiroir_mode": "aucun", "tiroir_cible": "/dev/ttyUSB0", "tiroir_octets": "1B 70 00 19 FA",
                "tiroir_quand": "especes", "tiroir_vitesse": "9600"}
PAGES_CODES = {"cp858": (19, "cp858", "PC858 (€, accents) — la plupart des imprimantes"),
               "cp850": (2, "cp850", "PC850 (accents, sans €)"),
               "cp1252": (16, "cp1252", "Windows-1252"),
               "ascii": (None, "ascii", "sans accents (imprimante basique)")}


def reglages_impression():
    return {k: reglage("impr_" + k, v) for k, v in IMPR_DEFAUTS.items()}


def octets_hex(txt):
    """« 1B 70 00 19 FA » -> bytes (tiroir-caisse)."""
    try:
        return bytes.fromhex(re.sub(r"[^0-9A-Fa-f]", "", txt or "")) or b"\x1bp\x00\x19\xfa"
    except ValueError:
        return b"\x1bp\x00\x19\xfa"


class TicketEscpos:
    """Petit générateur de ticket ESC/POS (imprimantes 80 ou 58 mm compatibles Epson)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.l = int(cfg.get("largeur") or 48)
        self.cp, self.codec, _ = PAGES_CODES.get(cfg.get("codes"), PAGES_CODES["cp858"])
        self.b = bytearray(b"\x1b@")                      # initialisation
        if self.cp is not None:
            self.b += b"\x1bt" + bytes([self.cp])          # page de codes

    def txt(self, t):
        t = str(t)
        if self.codec == "ascii":
            t = unicodedata.normalize("NFKD", t.replace("€", "EUR")).encode("ascii", "ignore").decode()
        elif self.codec == "cp850":
            t = t.replace("€", "EUR")
        return t.replace("’", "'").replace("—", "-").replace("–", "-").encode(self.codec, "replace")

    def ligne(self, t=""):
        self.b += self.txt(t) + b"\n"

    def centre(self, on=True):
        self.b += b"\x1ba" + (b"\x01" if on else b"\x00")

    def gras(self, on=True):
        self.b += b"\x1bE" + (b"\x01" if on else b"\x00")

    def grand(self, on=True):
        self.b += b"\x1d!" + (b"\x11" if on else b"\x00")

    def deux(self, gauche, droite, largeur=None):
        n = largeur or self.l
        gauche = str(gauche)[:max(1, n - len(str(droite)) - 1)]
        self.ligne(gauche + " " * max(1, n - len(gauche) - len(str(droite))) + str(droite))

    def sep(self):
        self.ligne("-" * self.l)

    def logo(self, chemin):
        """Logo en image noir et blanc (GS v 0). Nécessite Pillow ; sinon on passe."""
        try:
            from PIL import Image
            im = Image.open(chemin)
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                fond = Image.new("RGBA", im.size, (255, 255, 255, 255))
                fond.alpha_composite(im)
                im = fond
            im = im.convert("L")
            maxi = int({48: 576, 42: 512, 32: 384}.get(self.l, 384) * 0.6)
            if im.width > maxi:
                im = im.resize((maxi, max(1, int(im.height * maxi / im.width))))
            if im.height > 240:
                im = im.resize((max(1, int(im.width * 240 / im.height)), 240))
            im = im.convert("1")
            w8 = (im.width + 7) // 8
            px = im.load()
            data = bytearray()
            for y in range(im.height):
                for xb in range(w8):
                    octet = 0
                    for bit in range(8):
                        x = xb * 8 + bit
                        if x < im.width and px[x, y] == 0:
                            octet |= 0x80 >> bit
                    data.append(octet)
            self.centre()
            self.b += b"\x1dv0\x00" + bytes([w8 & 255, w8 >> 8, im.height & 255, im.height >> 8]) + data + b"\n"
        except Exception:
            pass

    def fin(self, tiroir=b""):
        self.b += b"\n" * 4
        if self.cfg.get("couper") == "1":
            self.b += b"\x1dV\x42\x00"                    # coupe (partielle, après avance)
        return bytes(tiroir) + bytes(self.b)             # le tiroir s'ouvre pendant l'impression


def euros_ticket(v):
    return f"{v:,.2f}".replace(",", " ").replace(".", ",") + " €"


def entete_ticket(t, cfg):
    soc, mag = societe(), magasin_infos()
    nom, adr, tel = mag["nom"] or soc["nom"], mag["adresse"] or soc["adresse"], mag["telephone"] or soc["telephone"]
    if cfg.get("logo") == "1":
        f = chemin_logo("logo_magasin") or chemin_logo()
        if f and not f.lower().endswith(".svg"):
            t.logo(f)
    t.centre()
    if nom:
        t.gras(); t.grand(); t.ligne(nom); t.grand(False); t.gras(False)
    for l in (adr or "").splitlines():
        t.ligne(l)
    if tel:
        t.ligne("Tel. " + tel)
    if mag["email"]:
        t.ligne(mag["email"])
    if soc["nom"] and soc["nom"] != nom:
        t.ligne(soc["nom"])
    if soc["tva"]:
        t.ligne("TVA " + soc["tva"])
    return mag


def escpos_ticket(vid, tiroir=False):
    cfg = reglages_impression()
    v = db().execute("SELECT * FROM ventes WHERE id = ?", (vid,)).fetchone()
    if v is None:
        return None
    lignes = db().execute("SELECT * FROM ventes_lignes WHERE vente = ? ORDER BY id", (vid,)).fetchall()
    fiches = {a["reference"]: a for a in db().execute("SELECT reference, taux_tva FROM articles")}
    t = TicketEscpos(cfg)
    mag = entete_ticket(t, cfg)
    t.ligne()
    t.gras(); t.ligne(f"Ticket n° {v['id']}"); t.gras(False)
    t.ligne(f"{v['date'][8:10]}/{v['date'][5:7]}/{v['date'][:4]} {v['date'][11:16]}")
    if v["statut"] == "annulee":
        t.gras(); t.ligne("*** VENTE ANNULEE ***"); t.gras(False)
    t.centre(False)
    t.sep()
    recap = {}
    for l in lignes:
        t.gras(); t.ligne((l["nom"] or l["reference"])[:t.l]); t.gras(False)
        t.deux(f"  {l['reference']}  {l['quantite']} x {euros_ticket(l['prix_unitaire'])}", euros_ticket(l["total"]))
        taux = l["taux_tva"] if l["taux_tva"] is not None else taux_de(fiches.get(l["reference"]))
        recap[taux] = recap.get(taux, 0) + l["total"]
    t.sep()
    t.gras(); t.grand()
    t.deux("TOTAL", euros_ticket(v["total"]), t.l // 2)
    t.grand(False); t.gras(False)
    t.deux(MODES.get(v["paiement"], v["paiement"]), euros_ticket(v["recu"] if v["recu"] is not None else v["total"]))
    if v["rendu"]:
        t.deux("Rendu", euros_ticket(v["rendu"]))
    if recap:
        t.sep()
        t.deux(f"{'Taux TVA':<9} {'HTVA':>11}", "TVA")
        for taux, ttc in sorted(recap.items(), reverse=True):
            h = ttc / (1 + taux / 100)
            t.deux(f"{fmt_taux(taux):<9} {euros_ticket(h):>11}", euros_ticket(ttc - h))
    t.sep()
    t.centre()
    t.ligne(mag["message"] or "Merci de votre visite !")
    if mag["horaires"]:
        t.ligne()
        t.ligne("Heures d'ouverture :")
        for l in mag["horaires"].splitlines():
            t.ligne(l)
    t.ligne()
    t.ligne("Ce ticket n'est pas une facture.")
    return t.fin(octets_hex(cfg["tiroir_octets"]) if tiroir else b"")


def escpos_test(cfg=None):
    cfg = cfg or reglages_impression()
    t = TicketEscpos(cfg)
    entete_ticket(t, cfg)
    t.ligne()
    t.gras(); t.ligne("TICKET DE TEST"); t.gras(False)
    t.ligne(datetime.now().strftime("%d/%m/%Y %H:%M"))
    t.centre(False)
    t.sep()
    t.deux("Accents : éèêàçù ÉÈÀ", "12,50 €")
    t.deux("1234567890" * 2, "OK")
    t.sep()
    t.centre()
    t.ligne(f"Largeur : {t.l} caractères")
    t.ligne("La ligne ci-dessous doit tenir")
    t.ligne("sur une seule ligne :")
    t.centre(False)
    t.ligne("<" + "=" * (t.l - 2) + ">")
    return t.fin()


def envoyer_reseau(adresse, donnees):
    """Imprimante réseau ESC/POS (port 9100) pilotée directement par le serveur."""
    hote, _, port = (adresse or "").strip().partition(":")
    if not hote:
        raise ValueError("adresse de l'imprimante réseau non réglée (Maintenance)")
    with socket.create_connection((hote, int(port or 9100)), timeout=6) as c:
        c.sendall(donnees)


def config_impression_caisse():
    """Ce dont la page de caisse a besoin (sans rien de sensible)."""
    cfg = reglages_impression()
    return {"mode": cfg["mode"], "pont": cfg["pont"].rstrip("/"), "cible": cfg["cible"], "auto": cfg["auto"] == "1",
            "tiroir_mode": cfg["tiroir_mode"], "tiroir_cible": cfg["tiroir_cible"], "tiroir_quand": cfg["tiroir_quand"],
            "tiroir_vitesse": int(cfg["tiroir_vitesse"] or 9600),
            "tiroir_b64": base64.b64encode(octets_hex(cfg["tiroir_octets"])).decode()}


@app.get("/caisse/ticket/<int:vid>/escpos")
def caisse_ticket_escpos(vid):
    d = escpos_ticket(vid, tiroir=request.args.get("tiroir") == "1")
    if d is None:
        return jsonify(ok=False, erreur="ticket introuvable"), 404
    return jsonify(ok=True, data=base64.b64encode(d).decode())


@app.post("/caisse/ticket/<int:vid>/imprimer")
def caisse_ticket_imprimer(vid):
    """Imprimante réseau : le serveur envoie lui-même le ticket."""
    d = escpos_ticket(vid, tiroir=bool((request.get_json(silent=True) or {}).get("tiroir")))
    if d is None:
        return jsonify(ok=False, erreur="ticket introuvable"), 404
    try:
        envoyer_reseau(reglage("impr_reseau"), d)
    except Exception as e:
        return jsonify(ok=False, erreur=f"imprimante réseau injoignable ({e})")
    return jsonify(ok=True)


@app.post("/caisse/tiroir")
def caisse_tiroir():
    """Imprimante réseau avec tiroir branché dessus : impulsion d'ouverture envoyée par le serveur."""
    try:
        envoyer_reseau(reglage("impr_reseau"), octets_hex(reglage("impr_tiroir_octets", IMPR_DEFAUTS["tiroir_octets"])))
    except Exception as e:
        return jsonify(ok=False, erreur=f"imprimante réseau injoignable ({e})")
    return jsonify(ok=True)


@app.post("/caisse/escpos/test")
def caisse_escpos_test():
    """Ticket de test avec les réglages du formulaire (pas encore enregistrés) ; imprimé par le serveur si demandé."""
    d = request.get_json(silent=True) or {}
    cfg = dict(reglages_impression(), **{k: str(v) for k, v in d.items() if k in IMPR_DEFAUTS})
    donnees = escpos_test(cfg)
    if d.get("envoyer") == "reseau":
        try:
            envoyer_reseau(cfg["reseau"], octets_hex(cfg["tiroir_octets"]) if d.get("tiroir") else donnees)
        except Exception as e:
            return jsonify(ok=False, erreur=f"imprimante réseau injoignable ({e})")
        return jsonify(ok=True)
    return jsonify(ok=True, data=base64.b64encode(donnees).decode())


@app.post("/maintenance/impression")
def maintenance_impression():
    f = request.form
    choix = {"mode": ("navigateur", "pont", "reseau"), "tiroir_mode": ("aucun", "imprimante", "module"),
             "tiroir_quand": ("especes", "toujours", "jamais"), "largeur": ("48", "42", "32"), "codes": tuple(PAGES_CODES)}
    for k in IMPR_DEFAUTS:
        v = (f.get(k) or "").strip()[:200]
        if k in ("logo", "auto", "couper"):
            v = "1" if f.get(k) else "0"
        elif k in choix and v not in choix[k]:
            v = IMPR_DEFAUTS[k]
        elif k == "tiroir_vitesse" and not v.isdigit():
            v = "9600"
        ecrire_reglage("impr_" + k, v)
    return redirect(url_for("maintenance", ok="Réglages de l'imprimante et du tiroir enregistrés ✓") + "#caisse")


@app.get("/pont-caisse/<nom>")
def pont_caisse_fichier(nom):
    """Fichiers du pont d'impression, à télécharger depuis le PC de caisse."""
    dossier = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pont-caisse")
    if nom not in ("pont_caisse.py", "installer-linux.sh", "demarrer-pont.bat"):
        return "Introuvable", 404
    with open(os.path.join(dossier, nom), "rb") as fh:
        contenu = fh.read()
    if nom == "installer-linux.sh":
        contenu = contenu.replace(b"__SERVEUR__", request.host_url.rstrip("/").encode())
    return Response(contenu, mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={nom}"})


# ---- liste des manquants (ticket de réapprovisionnement du magasin)
SCRIPT_REAPPRO = """<script>
const IMPR_REAPPRO = {{ impression|tojson }};
async function reapproImprimer(bouton) {
  const c = IMPR_REAPPRO, avant = bouton ? bouton.textContent : '';
  try {
    if (c.mode === 'pont') {
      const d = await (await fetch('/caisse/reappro/escpos')).json(); if (!d.ok) throw new Error(d.erreur);
      let r;
      try { r = await fetch(c.pont + '/imprimer', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                 body: JSON.stringify({cible: c.cible, data: d.data})}); }
      catch (e) { throw new Error('pont d’impression injoignable sur ce PC'); }
      const x = await r.json(); if (!x.ok) throw new Error(x.erreur);
    } else if (c.mode === 'reseau') {
      const x = await (await fetch('/caisse/reappro/imprimer', {method: 'POST'})).json(); if (!x.ok) throw new Error(x.erreur);
    } else { window.open('/caisse/reappro?imprimer=1', '_blank'); return; }
    if (bouton) { bouton.textContent = '✔ Liste imprimée'; setTimeout(() => { bouton.textContent = avant; }, 2500); }
  } catch (e) { alert('Liste non imprimée : ' + e.message); }
}
</script>"""


def liste_reappro():
    """Articles du magasin au minimum ou en dessous, avec la quantité à apporter et où la prendre."""
    magasin = reglage("emplacement_caisse")
    stocks = stock_actuel(inventaire_actif()["id"])
    fiches = {a["reference"]: a for a in db().execute("SELECT reference, nom, stock_min FROM articles")}
    bas = articles_stock_bas(stocks, magasin, fiches)
    for b in bas:
        b["apporter"] = max(1, b["stock_min"] - b["stock"] + 1)
        # d'abord les emplacements du dépôt, les plus garnis en premier
        b["ailleurs"].sort(key=lambda x: (site_de(x[0], magasin) == "magasin", -x[1]))
        b["dispo"] = sum(q for _, q in b["ailleurs"])
    return magasin, bas


def escpos_reappro():
    cfg = reglages_impression()
    magasin, bas = liste_reappro()
    t = TicketEscpos(cfg)
    t.centre()
    soc, mag = societe(), magasin_infos()
    if mag["nom"] or soc["nom"]:
        t.ligne(mag["nom"] or soc["nom"])
    t.gras(); t.grand(); t.ligne("A REAPPROVISIONNER"); t.grand(False); t.gras(False)
    t.ligne(datetime.now().strftime("%d/%m/%Y %H:%M") + (f" - magasin {magasin}" if magasin else ""))
    t.centre(False)
    t.sep()
    if not bas:
        t.ligne("Aucun article sous son stock minimum.")
    for b in bas:
        t.gras(); t.ligne(f"[ ] {b['reference']}  {b['nom'] or ''}"[:t.l]); t.gras(False)
        t.deux(f"    Magasin : {b['stock']} / min {b['stock_min']}", f"APPORTER {b['apporter']}")
        if b["ailleurs"]:
            ou = ", ".join(f"{e or '-'} ({q})" for e, q in b["ailleurs"][:4])
            t.ligne(("    Prendre : " + ou)[:t.l * 2])
            if b["dispo"] < b["apporter"]:
                t.ligne(f"    ! seulement {b['dispo']} en reserve")
        else:
            t.ligne("    ! rien en reserve - a commander")
        t.ligne()
    t.sep()
    t.ligne(f"{len(bas)} article(s)")
    return t.fin()


PAGE_REAPPRO = """<!doctype html><html lang="fr"><head><meta charset="utf-8"><title>À réapprovisionner</title>
<style>
 body{font-family:"Segoe UI",Roboto,system-ui,sans-serif;margin:0;background:#eee}
 .ticket{width:76mm;margin:14px auto;background:#fff;padding:5mm 4mm;font-size:10.5pt;color:#000}
 .centre{text-align:center} h2{font-size:14pt;margin:2mm 0} .sep{border-top:1px dashed #000;margin:2mm 0}
 .art{margin:2.5mm 0} .art b{font-size:11pt} .petit{font-size:9pt} .rouge{font-weight:700}
 .outils{text-align:center;margin:10px} .outils button{padding:9px 16px;font-size:15px;border-radius:8px;border:0;background:#1F5FAD;color:#fff;cursor:pointer}
 @media print{body{background:#fff} .ticket{margin:0;width:auto} .outils{display:none}}
</style></head><body>
<div class="outils"><button onclick="window.print()">🖨 Imprimer</button></div>
<div class="ticket">
 <div class="centre">{% if nom %}{{ nom }}<br>{% endif %}<h2>À RÉAPPROVISIONNER</h2>
  <span class="petit">{{ maintenant }}{% if magasin %} — magasin « {{ magasin }} »{% endif %}</span></div>
 <div class="sep"></div>
 {% for b in bas %}<div class="art">☐ <b>{{ b.reference }}</b> {{ b.nom or '' }}<br>
  <span class="petit">Magasin : {{ b.stock }} / min {{ b.stock_min }} — <b>apporter {{ b.apporter }}</b></span><br>
  <span class="petit">{% if b.ailleurs %}Prendre : {% for e, q in b.ailleurs[:4] %}{{ e or '—' }} ({{ q }}){{ ', ' if not loop.last }}{% endfor %}
   {% if b.dispo < b.apporter %}<br><span class="rouge">⚠ seulement {{ b.dispo }} en réserve</span>{% endif %}
  {% else %}<span class="rouge">⚠ rien en réserve — à commander</span>{% endif %}</span></div>
 {% else %}<p>Aucun article sous son stock minimum.</p>{% endfor %}
 <div class="sep"></div>
 <div class="petit">{{ bas|length }} article(s)</div>
</div>
{% if imprimer %}<script>window.onload = function () { window.print(); };</script>{% endif %}
</body></html>"""


@app.get("/caisse/reappro")
def caisse_reappro():
    magasin, bas = liste_reappro()
    soc, mag = societe(), magasin_infos()
    return render_template_string(PAGE_REAPPRO, bas=bas, magasin=magasin, nom=mag["nom"] or soc["nom"],
                                  maintenant=datetime.now().strftime("%d/%m/%Y %H:%M"), imprimer=request.args.get("imprimer"))


@app.get("/caisse/reappro/escpos")
def caisse_reappro_escpos():
    return jsonify(ok=True, data=base64.b64encode(escpos_reappro()).decode())


@app.post("/caisse/reappro/imprimer")
def caisse_reappro_imprimer():
    try:
        envoyer_reseau(reglage("impr_reseau"), escpos_reappro())
    except Exception as e:
        return jsonify(ok=False, erreur=f"imprimante réseau injoignable ({e})")
    return jsonify(ok=True)


@app.get("/caisse/ticket/<int:vid>")
def caisse_ticket(vid):
    v = db().execute("SELECT * FROM ventes WHERE id = ?", (vid,)).fetchone()
    if v is None:
        return "Ticket introuvable", 404
    lignes = db().execute("SELECT * FROM ventes_lignes WHERE vente = ? ORDER BY id", (vid,)).fetchall()
    fiches = {a["reference"]: a for a in db().execute("SELECT reference, taux_tva FROM articles")}
    recap = {}
    for l in lignes:
        t = l["taux_tva"] if l["taux_tva"] is not None else taux_de(fiches.get(l["reference"]))
        r = recap.setdefault(t, {"ttc": 0})
        r["ttc"] += l["total"]
    recap_tva = [{"taux": fmt_taux(t), "htva": r["ttc"] / (1 + t / 100), "tva": r["ttc"] - r["ttc"] / (1 + t / 100)}
                 for t, r in sorted(recap.items(), reverse=True)]
    return render_template_string(PAGE_TICKET, v=v, lignes=lignes, euros=euros, modes=MODES, soc=societe(), recap_tva=recap_tva,
                                  mag=magasin_infos(), logo=url_logo("logo_magasin") or url_logo(),
                                  imprimer=request.args.get("imprimer"))


PAGE_VENTES = """
 {% if message %}<div class="ok">{{ message }}</div>{% endif %}
 <div class="outils">
  <form class="filtre" method="get">Journée <input type="date" name="jour" value="{{ jour }}" class="recherche" style="min-width:0"
    onchange="this.form.submit()"></form>
  <span class="espace"></span>
  <div class="boutons"><a href="/caisse">🛒 Retour à la caisse</a>
   <a class="secondaire" href="/caisse/ventes.csv?jour={{ jour }}">⬇ Export CSV</a></div>
 </div>
 <div class="chiffres">
  <div class="carte valeur"><span class="ic">💶</span><b>{{ euros(t.total) }}</b><span class="lib">total encaissé</span></div>
  <div class="carte"><span class="ic">🧾</span><b>{{ t.nb }}</b><span class="lib">vente(s)</span></div>
  {% for m, lib in modes.items() %}<div class="carte {{ 'pieces' if m == 'especes' else 'app' if m == 'carte' else '' }}">
   <b>{{ euros(par_mode.get(m, 0)) }}</b><span class="lib">{{ lib }}</span></div>{% endfor %}
 </div>
 <section class="bloc"><div class="bloc-titre"><h3>Ventes</h3><span class="compte">{{ ventes|length }}</span></div>
  <div class="defile"><table>
  <tr><th>N°</th><th>Heure</th><th>Articles</th><th class="n">Total</th><th>Paiement</th><th>Statut</th><th></th></tr>
  {% for v in ventes %}<tr>
   <td><b>{{ v.id }}</b></td><td class="nom">{{ v.date[11:16] }}</td><td class="nom">{{ v.detail }}</td>
   <td class="n"><b>{{ euros(v.total) }}</b></td><td><span class="puce">{{ modes[v.paiement] }}</span></td>
   <td>{% if v.statut == 'annulee' %}<span class="puce" style="color:var(--rouge)">annulée</span>{% else %}<span class="puce" style="color:var(--vert)">ok</span>{% endif %}</td>
   <td style="white-space:nowrap"><a class="petit" style="text-decoration:none" target="_blank" href="/caisse/ticket/{{ v.id }}">🧾 Ticket</a>
    {% if v.statut != 'annulee' %}<form method="post" action="/caisse/vente/{{ v.id }}/annuler" style="display:inline"
      onsubmit="return confirm('Annuler la vente n° {{ v.id }} ?');"><button class="petit rouge">Annuler</button></form>{% endif %}</td>
  </tr>{% else %}<tr><td colspan="7" class="rien">Aucune vente ce jour-là</td></tr>{% endfor %}
  </table></div></section>
 <p class="nom">Ébauche de caisse : pas de TVA détaillée pour l'instant.</p>
</main></body></html>"""


def jour_demande():
    j = request.args.get("jour") or datetime.now().strftime("%Y-%m-%d")
    return j if re.fullmatch(r"\d{4}-\d{2}-\d{2}", j) else datetime.now().strftime("%Y-%m-%d")


@app.get("/caisse/ventes")
def caisse_ventes():
    jour = jour_demande()
    ventes = []
    for v in db().execute("SELECT * FROM ventes WHERE date LIKE ? ORDER BY id DESC", (jour + "%",)).fetchall():
        lignes = db().execute("SELECT reference, quantite FROM ventes_lignes WHERE vente = ?", (v["id"],)).fetchall()
        d = dict(v)
        d["detail"] = ", ".join(f"{l['quantite']}× {l['reference']}" for l in lignes[:4]) + (" …" if len(lignes) > 4 else "")
        ventes.append(d)
    ok = [v for v in ventes if v["statut"] != "annulee"]
    par_mode = {}
    for v in ok:
        par_mode[v["paiement"]] = par_mode.get(v["paiement"], 0) + v["total"]
    return render_template_string(
        entete("Ventes", "caisse") + PAGE_VENTES, ventes=ventes, jour=jour, euros=euros, modes=MODES,
        t={"total": sum(v["total"] for v in ok), "nb": len(ok)}, par_mode=par_mode, message=request.args.get("ok"),
    )


@app.post("/caisse/vente/<int:vid>/annuler")
def caisse_annuler(vid):
    v = db().execute("SELECT date, statut FROM ventes WHERE id = ?", (vid,)).fetchone()
    if v and v["statut"] != "annulee":
        db().execute("UPDATE ventes SET statut = 'annulee' WHERE id = ?", (vid,))
        # Stock : on remet les pièces là où la vente les avait retirées
        maintenant = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for m in db().execute("SELECT inventaire, reference, emplacement, quantite FROM mouvements "
                              "WHERE vente = ? AND type = 'vente'", (vid,)).fetchall():
            db().execute("INSERT INTO mouvements (date, inventaire, reference, emplacement, quantite, type, vente) "
                         "VALUES (?, ?, ?, ?, ?, 'annulation', ?)", (maintenant, m[0], m[1], m[2], -m[3], vid))
    db().commit()
    return redirect(url_for("caisse_ventes", jour=v["date"][:10] if v else None, ok=f"Vente n° {vid} annulée"))


@app.get("/caisse/ventes.csv")
def caisse_ventes_csv():
    jour = jour_demande()
    sortie = io.StringIO()
    w = csv.writer(sortie, delimiter=";", lineterminator="\r\n")
    w.writerow(["vente", "date", "statut", "paiement", "reference", "nom", "quantite", "prix_unitaire", "total_ligne"])
    for r in db().execute(
        "SELECT v.id, v.date, v.statut, v.paiement, l.reference, l.nom, l.quantite, l.prix_unitaire, l.total "
        "FROM ventes v JOIN ventes_lignes l ON l.vente = v.id WHERE v.date LIKE ? ORDER BY v.id, l.id", (jour + "%",)
    ):
        w.writerow([r[0], r[1], r[2], MODES.get(r[3], r[3]), r[4], r[5], r[6], nombre_csv(r[7]), nombre_csv(r[8])])
    return Response("﻿" + sortie.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="ventes_{jour}.csv"'})


# ---------------------------------------------------------------- stock actuel

PAGE_STOCK = """
 {% if message %}<div class="{{ 'erreur' if echec else 'ok' }}">{{ message }}</div>{% endif %}
 <div class="sites-stock">
  {% for cle, lib in [('', '📦 Tout'), ('magasin', '🏪 Magasin'), ('depot', '🏭 Dépôt')] %}
  <a href="?site={{ cle }}{{ '&categorie=' ~ (cat|urlencode) if cat is not none else '' }}{{ '&q=' ~ (q|urlencode) if q else '' }}"
     class="{{ 'actif' if (site or '') == cle else '' }}">{{ lib }}</a>{% endfor %}
 </div>
 {% if recomptages %}<section class="bloc alerte-rouge"><div class="bloc-titre"><h3>⚠ À recompter</h3>
  <span class="compte">{{ recomptages|length }}</span>
  <span class="nom" style="margin-left:auto">Visible sur les téléphones (écran d'accueil). Le nouveau comptage remplace l'ancien.</span></div>
  <table><tr><th>Article</th><th>Emplacement</th><th>Pourquoi</th><th>Demandé le</th><th class="n">Stock calculé</th><th></th></tr>
  {% for r in recomptages %}<tr><td class="ref"><a class="lien ref-code" href="/article/{{ r.reference }}">{{ r.reference }}</a>
    {% if r.nom %}<div class="nom">{{ r.nom }}</div>{% endif %}</td>
   <td>📍 {{ r.emplacement or "—" }}</td><td class="nom">{{ r.motif }}</td>
   <td class="nom">{{ r.demande[8:10] }}/{{ r.demande[5:7] }} {{ r.demande[11:16] }}</td>
   <td class="n"><b style="color:{{ 'var(--rouge)' if r.stock < 0 else 'inherit' }}">{{ r.stock }}</b></td>
   <td style="white-space:nowrap">{% if r.emplacement == magasin %}<a class="petit" style="text-decoration:none"
      href="/transfert?ref={{ r.reference|urlencode }}">🔁 Transférer</a>{% endif %}
    <form method="post" action="/recomptage/{{ r.id }}/annuler" style="display:inline"
      onsubmit="return confirm('Retirer cette demande de recomptage ?');"><button class="petit rouge">Retirer</button></form></td></tr>{% endfor %}
  </table></section>{% endif %}
 {% if bas %}<section class="bloc alerte-orange"><div class="bloc-titre"><h3>📉 Stock bas au magasin</h3>
  <span class="compte">{{ bas|length }}</span><button type="button" class="petit" onclick="reapproImprimer(this)" style="margin-left:10px">🖨 Ticket des manquants</button>
  <span class="nom" style="margin-left:auto">Stock du magasin (« {{ magasin }} ») au minimum ou en dessous</span></div>
  <table><tr><th>Article</th><th class="n">Magasin</th><th class="n">Minimum</th><th>Ailleurs</th><th></th></tr>
  {% for b in bas %}<tr><td class="ref"><a class="lien ref-code" href="/article/{{ b.reference }}">{{ b.reference }}</a>
    {% if b.nom %}<div class="nom">{{ b.nom }}</div>{% endif %}</td>
   <td class="n"><b style="color:var(--{{ 'rouge' if b.stock <= 0 else 'orange' }})">{{ b.stock }}</b></td><td class="n">{{ b.stock_min }}</td>
   <td>{% for e, q in b.ailleurs %}<span class="puce" style="margin:2px">📍 {{ e or "—" }} : {{ q }}</span>{% else %}<span class="nom">nulle part</span>{% endfor %}</td>
   <td>{% if b.ailleurs %}<a class="petit" style="text-decoration:none" href="/transfert?ref={{ b.reference|urlencode }}">🔁 Transférer</a>{% endif %}</td></tr>{% endfor %}
  </table></section>{% endif %}
 <div class="outils">
  <form class="filtre" method="get">
   {% if site %}<input type="hidden" name="site" value="{{ site }}">{% endif %}
   <input class="recherche" name="q" value="{{ q }}" placeholder="🔍 Article (référence, nom)">
   Emplacement <select name="emplacement" onchange="this.form.submit()">
    <option value="*" {% if empl is none %}selected{% endif %}>Tous</option>
    {% for cle, lib, liste in groupes_empl %}{% if liste %}<optgroup label="{{ '🏪' if cle == 'magasin' else '🏭' }} {{ lib }}">
     {% for e in liste %}<option value="{{ e }}" {% if empl == e %}selected{% endif %}>{{ e or "(sans emplacement)" }}</option>{% endfor %}
    </optgroup>{% endif %}{% endfor %}
   </select>
   Catégorie <select name="categorie" onchange="this.form.submit()">
    <option value="*" {% if cat is none %}selected{% endif %}>Toutes</option>
    {% for c in categories %}<option value="{{ c }}" {% if cat == c %}selected{% endif %}>{{ c }}</option>{% endfor %}
   </select> <button class="petit">Filtrer</button></form>
  <span class="espace"></span>
  <div class="boutons"><a class="secondaire" href="/stock.csv?{{ request.query_string.decode() }}">⬇ Export CSV</a></div>
 </div>
 <div class="chiffres">
  <div class="carte"><span class="ic">🏷️</span><b>{{ lignes|length }}</b><span class="lib">articles</span></div>
  {% if not site %}
  <div class="carte pieces"><span class="ic">🏪</span><b>{{ t.magasin }}</b><span class="lib">pcs au magasin</span><span class="lib" style="display:block;font-weight:800;color:#334155;margin-top:2px">{{ euros(t.valeur_magasin) }}</span></div>
  <div class="carte pieces"><span class="ic">🏭</span><b>{{ t.depot }}</b><span class="lib">pcs au dépôt</span><span class="lib" style="display:block;font-weight:800;color:#334155;margin-top:2px">{{ euros(t.valeur_depot) }}</span></div>
  {% endif %}
  <div class="carte pieces"><span class="ic">📦</span><b>{{ t.stock }}</b><span class="lib">pièces en stock{{ ' au magasin' if site == 'magasin' else ' au dépôt' if site == 'depot' else ' (total)' }}</span></div>
  <div class="carte valeur"><span class="ic">💶</span><b>{{ euros(t.valeur) }}</b><span class="lib">valeur (prix d'achat)</span></div>
  <div class="carte app"><span class="ic">🛒</span><b>{{ -t.vendu }}</b><span class="lib">pièces vendues</span></div>
  {% if recomptages or bas %}<div class="carte" style="border-left:5px solid var(--rouge)"><span class="ic">⚠</span>
   <b>{{ recomptages|length }} / {{ bas|length }}</b><span class="lib">à recompter / stock bas</span></div>{% endif %}
 </div>
 <section class="bloc"><div class="bloc-titre"><h3>Stock actuel{{ ' — magasin' if site == 'magasin' else ' — dépôt' if site == 'depot' else '' }}</h3><span class="compte">{{ lignes|length }}</span>
  <span class="nom" style="margin-left:auto">Stock = total des emplacements. Sous chaque emplacement : son calcul
   (comptage, ventes, pièces reçues ou envoyées ; un nouveau comptage remplace ce qui précède à cet endroit).</span></div>
  <div class="defile"><table>
  <tr><th>Article</th><th>Catégorie</th><th>{{ 'Emplacement' if empl is not none else 'Détail par emplacement' }}</th>
   <th class="n">Vendu</th>{% if not site %}<th class="n">🏪 Magasin</th><th class="n">🏭 Dépôt</th>{% endif %}<th class="n">{{ 'Total' if not site else 'Stock' }}</th><th class="n">Valeur</th></tr>
  {% for l in lignes %}<tr>
   <td class="ref"><a class="lien ref-code" href="/article/{{ l.reference }}">{{ l.reference }}</a>{% if l.nom %}<div class="nom">{{ l.nom }}</div>{% endif %}</td>
   <td>{% if l.categorie %}<span class="puce">{{ l.categorie }}</span>{% endif %}</td>
   <td>{% for e, q, v in l.detail %}<div class="empl-ligne"><span class="puce" style="{{ 'color:var(--rouge)' if q <= 0 else '' }}">{{ '🏪' if v.site == 'magasin' else '🏭' }} {{ e or "—" }} : <b>{{ q }}</b></span>
     {% if v.vendu or v.recu or v.envoye or v.depuis %}<span class="calcul">{% if v.depuis %}↻ recompté le {{ v.depuis[8:10] }}/{{ v.depuis[5:7] }} {{ v.depuis[11:16] }} : {% endif %}compté {{ v.compte }}{% if v.vendu %} − vendu {{ -v.vendu }}{% endif %}{% if v.recu %} + reçu {{ v.recu }}{% endif %}{% if v.envoye %} − envoyé {{ v.envoye }}{% endif %}</span>{% endif %}</div>{% endfor %}</td>
   <td class="n {{ '' if l.vendu else 'vide' }}">{{ -l.vendu if l.vendu else "—" }}</td>
   {% if not site %}<td class="n" style="{{ 'color:var(--rouge)' if l.magasin < 0 else '' }}">{{ l.magasin }}</td>
   <td class="n" style="{{ 'color:var(--rouge)' if l.depot < 0 else '' }}">{{ l.depot }}</td>{% endif %}
   <td class="n"><b style="color:{{ 'var(--rouge)' if l.stock <= 0 else 'inherit' }}">{{ l.stock }}</b></td>
   <td class="n">{{ euros(l.valeur) if l.prix else "—" }}</td></tr>
  {% else %}<tr><td colspan="8" class="rien">Rien en stock pour ce filtre (aucun comptage ni vente).</td></tr>{% endfor %}
  </table></div></section>
 <section class="bloc"><div class="bloc-titre"><h3>Derniers mouvements</h3><span class="compte">{{ mouvements|length }}</span></div>
  <div class="defile"><table>
  <tr><th>Date</th><th>Article</th><th>Emplacement</th><th class="n">Quantité</th><th>Type</th></tr>
  {% for m in mouvements %}<tr><td class="nom">{{ m.date[8:10] }}/{{ m.date[5:7] }} {{ m.date[11:16] }}</td><td class="code">{{ m.reference }}</td>
   <td>{{ m.emplacement or "—" }}</td><td class="n"><b>{{ '%+d'|format(m.quantite) }}</b></td>
   <td>{% if m.type == 'vente' and not m.vente %}vente (ventes remises à zéro)
    {% elif m.type == 'vente' %}<a class="lien" href="/caisse/ticket/{{ m.vente }}" target="_blank">vente n° {{ m.vente }}</a>
    {% elif m.type == 'transfert' %}🔁 transfert {{ 'vers' if m.quantite < 0 else 'depuis' }} « {{ m.autre or '—' }} »
     <form method="post" action="/transfert/{{ m.id }}/annuler" style="display:inline"
       onsubmit="return confirm('Annuler ce transfert ? Il sera effacé comme s’il n’avait jamais eu lieu.');">
       <button class="petit rouge" style="padding:2px 8px;font-size:12px">Annuler</button></form>
    {% else %}annulation vente{{ ' n° ' ~ m.vente if m.vente else ' (ventes remises à zéro)' }}{% endif %}</td></tr>
  {% else %}<tr><td colspan="5" class="rien">Aucun mouvement depuis le début de l'inventaire</td></tr>{% endfor %}
  </table></div></section>
""" + SCRIPT_REAPPRO + """
</main></body></html>"""


def lignes_stock():
    inv = inventaire_actif()
    empl = request.args.get("emplacement")
    empl = None if empl is None or empl == "*" else empl
    site, magasin = site_demande(), reglage("emplacement_caisse") or ""
    cat = filtre_categorie()
    q = (request.args.get("q") or "").strip().lower()
    fiches = {a["reference"]: a for a in db().execute("SELECT reference, nom, categorie, prix FROM articles")}
    groupes = {}
    stocks = stock_actuel(inv["id"])
    ailleurs = {}  # article -> a-t-il du stock (≠ 0) quelque part ?
    for (ref, e), v in stocks.items():
        ailleurs[ref] = ailleurs.get(ref, False) or v["stock"] != 0
    for (ref, e), v in stocks.items():
        # emplacement vidé : masqué si l'article est ailleurs (déplacé) ; affiché à 0 s'il n'y en a plus nulle part
        vide_masque = v["stock"] == 0 and ailleurs[ref]
        if empl is not None and (e != empl or vide_masque):
            continue
        site_e = site_de(e, magasin)
        if site and site_e != site:
            continue
        f = fiches.get(ref)
        nom, categorie, prix = (f["nom"], f["categorie"], f["prix"]) if f else ("", "", 0)
        if cat is not None and categorie != cat:
            continue
        if q and q not in ref.lower() and q not in (nom or "").lower():
            continue
        g = groupes.setdefault(ref, {"reference": ref, "nom": nom, "categorie": categorie, "prix": prix or 0,
                                     "compte": 0, "mouv": 0, "vendu": 0, "transf": 0, "stock": 0, "detail": [],
                                     "magasin": 0, "depot": 0})
        for k in ("compte", "mouv", "vendu", "transf", "stock"):
            g[k] += v[k]
        g[site_e] += v["stock"]
        if not vide_masque:
            g["detail"].append((e, v["stock"], dict(v, site=site_e)))
    lignes = sorted(groupes.values(), key=lambda g: cle_naturelle(g["reference"]))
    for g in lignes:
        g["valeur"] = g["stock"] * g["prix"] if g["stock"] > 0 else 0
        g["valeur_magasin"] = g["magasin"] * g["prix"] if g["magasin"] > 0 else 0
        g["valeur_depot"] = g["depot"] * g["prix"] if g["depot"] > 0 else 0
        g["detail"].sort(key=lambda x: (x[2]["site"] != "magasin", cle_naturelle(x[0])))
    return inv, empl, cat, q, lignes


def articles_stock_bas(stocks, magasin, fiches):
    """Articles dont le stock au magasin est au minimum ou en dessous, avec le stock disponible ailleurs."""
    bas = []
    if magasin:
        for ref, f in fiches.items():
            s = stocks.get((ref, magasin), {}).get("stock", 0)
            if f["stock_min"] and s <= f["stock_min"]:
                ailleurs = sorted(((e, v["stock"]) for (r, e), v in stocks.items()
                                   if r == ref and e != magasin and v["stock"] > 0), key=lambda x: cle_naturelle(x[0]))
                bas.append({"reference": ref, "nom": f["nom"], "stock": s, "stock_min": f["stock_min"],
                            "ailleurs": ailleurs})
        bas.sort(key=lambda b: cle_naturelle(b["reference"]))
    return bas


PAGE_TRANSFERT = """
 {% if message %}<div class="{{ 'erreur' if echec else 'ok' }}">{{ message }}</div>{% endif %}
 {% if not magasin %}<div class="erreur">⚠ L'emplacement du magasin (caisse) n'est pas défini :
  <a class="lien" href="/maintenance">le définir dans Maintenance</a>.</div>{% endif %}
 <section class="bloc" id="transfert"><div class="bloc-titre"><h3>🔁 Transférer des pièces</h3>
  <span class="nom" style="margin-left:auto">Magasin : « {{ magasin or '—' }} »</span></div>
  <div class="sens">
   <button type="button" data-sens="vers" class="{{ '' if sens == 'depuis' else 'actif' }}">➡ Réserve → magasin</button>
   <button type="button" data-sens="depuis" class="{{ 'actif' if sens == 'depuis' else '' }}">⬅ Magasin → réserve</button>
  </div>
  <form method="post" action="/stock/transfert" class="form-transfert grand">
   <input type="hidden" name="sens" id="tr-sens" value="{{ sens }}">
   <label>Article<br><input class="recherche" name="reference" id="tr-ref" list="tr-articles" required value="{{ ref }}"
     placeholder="Référence" style="min-width:200px" autocomplete="off" {% if not ref %}autofocus{% endif %}></label>
   <datalist id="tr-articles">{% for r, n in refs %}<option value="{{ r }}">{{ n }}</option>{% endfor %}</datalist>
   <label>Depuis<br><select name="source" id="tr-source" required>
    {% for e in emplacements %}<option value="{{ e }}">{{ e or "(sans emplacement)" }}{{ " (magasin)" if e == magasin and magasin else "" }}</option>{% endfor %}</select></label>
   <label>Vers<br><select name="destination" id="tr-dest">
    {% for e in emplacements %}<option value="{{ e }}">{{ e or "(sans emplacement)" }}{{ " (magasin)" if e == magasin and magasin else "" }}</option>{% endfor %}</select></label>
   <label>Pièces<br><input name="quantite" id="tr-q" type="number" min="1" value="1" required style="width:100px" class="recherche"></label>
   <button class="gros" style="margin:0">✔ Transférer</button>
  </form>
  <div class="tr-dispo" id="tr-info"></div>
 </section>
 {% if bas %}<section class="bloc alerte-orange"><div class="bloc-titre"><h3>📉 À réapprovisionner au magasin</h3>
  <span class="compte">{{ bas|length }}</span><button type="button" class="petit" onclick="reapproImprimer(this)" style="margin-left:10px">🖨 Ticket des manquants</button>
  <span class="nom" style="margin-left:auto">Stock du magasin au minimum ou en dessous</span></div>
  <table><tr><th>Article</th><th class="n">Magasin</th><th class="n">Minimum</th><th>Disponible ailleurs</th><th></th></tr>
  {% for b in bas %}<tr><td class="ref"><a class="lien ref-code" href="/article/{{ b.reference }}">{{ b.reference }}</a>
    {% if b.nom %}<div class="nom">{{ b.nom }}</div>{% endif %}</td>
   <td class="n"><b style="color:var(--{{ 'rouge' if b.stock <= 0 else 'orange' }})">{{ b.stock }}</b></td><td class="n">{{ b.stock_min }}</td>
   <td>{% for e, q in b.ailleurs %}<span class="puce" style="margin:2px">📍 {{ e or "—" }} : {{ q }}</span>{% else %}<span class="nom">nulle part</span>{% endfor %}</td>
   <td>{% if b.ailleurs %}<button class="petit" type="button" onclick="choisir('{{ b.reference|e }}', {{ [b.stock_min - b.stock + 1, 1]|max }})">🔁 Préparer</button>{% endif %}</td></tr>{% endfor %}
  </table></section>{% endif %}
 <section class="bloc"><div class="bloc-titre"><h3>Derniers transferts</h3><span class="compte">{{ transferts|length }}</span></div>
  <div class="defile"><table>
  <tr><th>Date</th><th>Article</th><th>Depuis</th><th>Vers</th><th class="n">Pièces</th><th></th></tr>
  {% for t in transferts %}<tr><td class="nom">{{ t.date[8:10] }}/{{ t.date[5:7] }} {{ t.date[11:16] }}</td>
   <td><a class="lien ref-code" href="/article/{{ t.reference }}">{{ t.reference }}</a></td>
   <td>📍 {{ t.emplacement or "—" }}</td><td>📍 {{ t.autre or "—" }}</td><td class="n"><b>{{ -t.quantite }}</b></td>
   <td><form method="post" action="/transfert/{{ t.id }}/annuler" style="display:inline"
     onsubmit="return confirm('Annuler ce transfert ({{ -t.quantite }} pcs de {{ t.reference|e }}) ? Il sera effacé comme s’il n’avait jamais eu lieu.');">
     <button class="petit rouge">Annuler</button></form></td></tr>
  {% else %}<tr><td colspan="6" class="rien">Aucun transfert depuis le début de l'inventaire</td></tr>{% endfor %}
  </table></div></section>
 <script>
 const MAGASIN = {{ magasin|tojson }};
 function choisir(ref, q) {
   document.getElementById('tr-ref').value = ref;
   if (MAGASIN && sens() !== 'vers') appliquerSens('vers'); else infoTransfert();
   if (q) document.getElementById('tr-q').value = q;
   window.scrollTo({top: 0, behavior: 'smooth'});
 }
 async function infoTransfert() {
   const ref = document.getElementById('tr-ref').value.trim(), info = document.getElementById('tr-info');
   info.textContent = '';
   if (!ref) return;
   try {
     const d = await (await fetch('/api/stock/' + encodeURIComponent(ref))).json();
     if (!d.ok) { info.textContent = '✖ Article inconnu'; return; }
     const ici = (d.stocks.find(s => s.emplacement === MAGASIN) || {stock: 0}).stock;
     const dispo = d.stocks.filter(s => s.emplacement !== MAGASIN && s.stock > 0).sort((a, b) => b.stock - a.stock);
     info.innerHTML = '<b>' + d.reference + '</b> ' + (d.nom || '') + ' — au magasin : <b>' + ici + '</b> · ' +
       (dispo.length ? 'en réserve : ' + dispo.map(s => '📍 ' + (s.emplacement || '—') + ' <b>' + s.stock + '</b>').join(' · ')
                     : 'rien en réserve');
     if (sens() === 'vers' && dispo.length) document.getElementById('tr-source').value = dispo[0].emplacement;
     if (sens() === 'depuis') {                // retour en réserve : proposer l'emplacement habituel / déjà utilisé
       const cible = d.emplacement_habituel && d.emplacement_habituel !== MAGASIN ? d.emplacement_habituel
                   : (dispo[0] || {}).emplacement;
       if (cible !== undefined) document.getElementById('tr-dest').value = cible;
       if (ici > 0) document.getElementById('tr-q').max = ici;
     }
   } catch (e) {}
 }
 const sens = () => document.getElementById('tr-sens').value === 'depuis' ? 'depuis' : 'vers';
 function appliquerSens(s) {
   document.getElementById('tr-sens').value = s;
   document.querySelectorAll('.sens button').forEach(b => b.classList.toggle('actif', b.dataset.sens === s));
   const src = document.getElementById('tr-source'), dst = document.getElementById('tr-dest');
   // le magasin est d'un côté, les emplacements de réserve de l'autre
   [...src.options].forEach(o => o.hidden = s === 'vers' ? o.value === MAGASIN : o.value !== MAGASIN);
   [...dst.options].forEach(o => o.hidden = s === 'vers' ? o.value !== MAGASIN : o.value === MAGASIN);
   const premier = sel => [...sel.options].find(o => !o.hidden);
   if (s === 'vers') { dst.value = MAGASIN; if (src.value === MAGASIN || src.selectedOptions[0]?.hidden) src.value = premier(src)?.value ?? ''; }
   else { src.value = MAGASIN; if (dst.value === MAGASIN || dst.selectedOptions[0]?.hidden) dst.value = premier(dst)?.value ?? ''; }
   document.getElementById('tr-q').removeAttribute('max');
   infoTransfert();
 }
 document.querySelectorAll('.sens button').forEach(b => b.addEventListener('click', () => appliquerSens(b.dataset.sens)));
 document.getElementById('tr-ref').addEventListener('change', infoTransfert);
 if (MAGASIN) appliquerSens(sens()); else if (document.getElementById('tr-ref').value) infoTransfert();
 </script>
""" + SCRIPT_REAPPRO + """
</main></body></html>"""


@app.post("/transfert/<int:mid>/annuler")
def transfert_annuler(mid):
    """Efface un transfert (les deux mouvements : sortie et entrée), comme s'il n'avait pas eu lieu."""
    m = db().execute("SELECT * FROM mouvements WHERE id = ? AND type = 'transfert'", (mid,)).fetchone()
    if m is None:
        return redirect(url_for("page_transfert", err="Transfert introuvable (déjà annulé ?)."))
    # l'autre moitié a été enregistrée juste avant ou juste après, en sens inverse
    autre = db().execute(
        "SELECT id FROM mouvements WHERE id IN (?, ?) AND type = 'transfert' AND reference = ? AND quantite = ? "
        "AND emplacement = ? AND autre = ? AND date = ?",
        (mid - 1, mid + 1, m["reference"], -m["quantite"], m["autre"], m["emplacement"], m["date"])).fetchone()
    ids = [mid] + ([autre[0]] if autre else [])
    db().execute(f"DELETE FROM mouvements WHERE id IN ({','.join('?' * len(ids))})", ids)
    db().commit()
    source, dest = (m["emplacement"], m["autre"]) if m["quantite"] < 0 else (m["autre"], m["emplacement"])
    retour = request.referrer if request.referrer and "/stock" in request.referrer else url_for("page_transfert")
    retour = retour.split("?")[0]
    return redirect(retour + "?ok=" + quote(f"Transfert annulé : {abs(m['quantite'])} pcs de {m['reference']} "
                                           f"(« {source or '—'} » → « {dest or '—'} ») ✓"))


@app.get("/transfert")
def page_transfert():
    inv = inventaire_actif()
    magasin = reglage("emplacement_caisse")
    stocks = stock_actuel(inv["id"])
    fiches = {a["reference"]: a for a in db().execute("SELECT reference, nom, stock_min FROM articles")}
    emplacements = sorted({e for (_, e) in stocks} | set(liste_emplacements()), key=cle_naturelle)
    transferts = db().execute("SELECT * FROM mouvements WHERE inventaire = ? AND type = 'transfert' AND quantite < 0 "
                              "ORDER BY id DESC LIMIT 50", (inv["id"],)).fetchall()
    return render_template_string(
        entete("Transferts magasin ⇄ réserve", "transfert") + PAGE_TRANSFERT, magasin=magasin, emplacements=emplacements,
        refs=[(r, f["nom"]) for r, f in sorted(fiches.items(), key=lambda x: cle_naturelle(x[0]))],
        bas=articles_stock_bas(stocks, magasin, fiches), transferts=transferts, ref=request.args.get("ref", ""),
        impression=config_impression_caisse(),
        sens="depuis" if request.args.get("sens") == "depuis" else "vers",
        message=request.args.get("ok") or request.args.get("err"), echec=bool(request.args.get("err")),
    )


@app.get("/stock")
def stock():
    inv, empl, cat, q, lignes = lignes_stock()
    site = site_demande()
    magasin = reglage("emplacement_caisse")
    tous = sorted({e for (_, e) in stock_actuel(inv["id"])} | set(liste_emplacements()), key=cle_naturelle)
    groupes_empl = [(cle, SITES[cle], [e for e in tous if site_de(e, magasin) == cle])
                    for cle in ("magasin", "depot") if not site or site == cle]
    emplacements = [e for _, _, liste in groupes_empl for e in liste]
    mouvements = [m for m in db().execute("SELECT * FROM mouvements WHERE inventaire = ? ORDER BY id DESC LIMIT 200",
                                          (inv["id"],)) if not site or site_de(m["emplacement"], magasin) == site][:40]
    t = {"stock": sum(l["stock"] for l in lignes), "valeur": sum(l["valeur"] for l in lignes),
         "vendu": sum(l["vendu"] for l in lignes)}
    for k in ("magasin", "depot"):
        t[k] = sum(l[k] for l in lignes)
        t["valeur_" + k] = sum(l["valeur_" + k] for l in lignes)
    stocks = stock_actuel(inv["id"])
    fiches = {a["reference"]: a for a in db().execute("SELECT reference, nom, stock_min FROM articles")}
    recomptages = []
    for r in recomptages_ouverts():
        if site and site_de(r["emplacement"], magasin) != site:
            continue
        d = dict(r)
        d["nom"] = fiches[r["reference"]]["nom"] if r["reference"] in fiches else ""
        d["stock"] = stocks.get((r["reference"], r["emplacement"]), {}).get("stock", 0)
        recomptages.append(d)
    bas = articles_stock_bas(stocks, magasin, fiches) if site != "depot" else []
    return render_template_string(
        entete("Stock", "stock") + PAGE_STOCK, lignes=lignes, empl=empl, cat=cat, q=q, inv=inv, t=t,
        emplacements=emplacements, groupes_empl=groupes_empl, site=site,
        categories=liste_categories(), mouvements=mouvements, euros=euros,
        recomptages=recomptages, bas=bas, magasin=magasin, impression=config_impression_caisse(),
        refs=[(r, f["nom"]) for r, f in sorted(fiches.items(), key=lambda x: cle_naturelle(x[0]))],
        message=request.args.get("ok") or request.args.get("err"), echec=bool(request.args.get("err")),
    )


@app.get("/stock.csv")
def stock_csv():
    inv, empl, cat, q, lignes = lignes_stock()
    sortie = io.StringIO()
    w = csv.writer(sortie, delimiter=";", lineterminator="\r\n")
    w.writerow(["reference", "nom", "categorie", "site", "emplacement", "compte", "vendu", "stock", "prix_achat", "valeur"])
    for l in lignes:
        for e, s, v in l["detail"]:
            w.writerow([l["reference"], l["nom"], l["categorie"], SITES[v["site"]], e, "", "", s,
                        nombre_csv(l["prix"]) if l["prix"] else "", nombre_csv(s * l["prix"]) if l["prix"] and s > 0 else ""])
        w.writerow([l["reference"], l["nom"], l["categorie"], "", "TOTAL", l["compte"], -l["vendu"], l["stock"],
                    nombre_csv(l["prix"]) if l["prix"] else "", nombre_csv(l["valeur"])])
    return Response("\ufeff" + sortie.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="stock_{datetime.now():%Y%m%d}.csv"'})


# ---------------------------------------------------------------- maintenance

PAGE_MAINTENANCE = """
 {% if message %}<div class="{{ 'erreur' if echec else 'ok' }}">{{ message }}</div>{% endif %}
 <div class="cartes tuiles">
  <div class="carte-maint" id="serveur" data-resume="{{ infos.temp ~ ' °C · ' if infos.temp is not none else '' }}RAM {{ infos.ram_pct }} % · disque {{ infos.disque_pct }} %{{ ' · ⚠ alimentation' if infos.bride else '' }}">
   <h3>🖥️ Serveur</h3>
   {% set o = infos.octets %}
   <table class="infos-serveur">
    <tr><th>Machine</th><td>{{ infos.modele }}</td></tr>
    <tr><th>Système</th><td>{{ infos.systeme }}</td></tr>
    <tr><th>Nom / adresses</th><td><b>{{ infos.nom }}</b>.local · {{ infos.adresses|join(' · ') }}</td></tr>
    <tr><th>Allumé depuis</th><td>{{ infos.allume }}</td></tr>
    {% if infos.temp is not none %}<tr><th>Température</th><td><b style="color:var(--{{ 'rouge' if infos.temp >= 75 else 'orange' if infos.temp >= 65 else 'vert' }})">{{ infos.temp }} °C</b>
     <span class="nom">(ralentit à partir de 80 °C)</span></td></tr>{% endif %}
    {% if infos.bride is not none %}<tr><th>Alimentation</th><td>{% if infos.bride %}<b style="color:var(--rouge)">⚠ {{ infos.bride|join(', ') }}</b>
     <div class="nom">Alimentation trop faible ou mauvais câble : utilisez une alimentation officielle 5 V / 3 A.</div>
     {% else %}<b style="color:var(--vert)">✔ correcte</b> <span class="nom">(ni sous-tension ni surchauffe depuis le démarrage)</span>{% endif %}</td></tr>{% endif %}
    {% if infos.charge %}<tr><th>Charge du processeur</th><td>{{ '%.2f'|format(infos.charge[0]) }} <span class="nom">sur {{ infos.coeurs }} cœurs (moyenne 1 min)</span></td></tr>{% endif %}
    {% if infos.ram_total %}<tr><th>Mémoire (RAM)</th><td><div class="jauge"><span style="width:{{ infos.ram_pct }}%"></span></div>
     {{ o(infos.ram_util) }} utilisés sur {{ o(infos.ram_total) }} ({{ infos.ram_pct }} %)</td></tr>{% endif %}
    <tr><th>Disque</th><td><div class="jauge"><span style="width:{{ infos.disque_pct }}%;{{ 'background:var(--rouge)' if infos.disque_pct > 90 else '' }}"></span></div>
     {{ o(infos.disque_util) }} utilisés sur {{ o(infos.disque_total) }} ({{ infos.disque_pct }} %){% if infos.disque_nom %} <span class="nom">· {{ infos.disque_nom }}{{ ' (SSD/USB)' if infos.disque_nom.startswith('/dev/sd') else ' (carte SD)' if 'mmcblk' in infos.disque_nom else '' }}</span>{% endif %}</td></tr>
    <tr><th>Données de l'appli</th><td>base {{ o(infos.base) }} · photos et logo {{ o(infos.photos) }} · sauvegardes {{ o(infos.sauvegardes) }}</td></tr>
    <tr><th>Logiciel</th><td>version {{ infos.version or '?' }} <span class="nom">· Python {{ infos.python }} · Flask {{ infos.flask }}</span></td></tr>
   </table>
   <p><a class="petit" style="text-decoration:none" href="/maintenance#serveur">↻ Actualiser</a></p>
  </div>
  <div class="carte-maint" id="societe" data-resume="{{ soc.nom or 'Coordonnées à compléter' }} · {{ 'logo ✓' if logo else 'pas de logo' }}{{ ' · magasin : ' ~ mag.nom if mag.nom else '' }}">
   <h3>🏢 Société, magasin et logos</h3>
   <h4 class="soc-sous">🏢 Société</h4>
   <div class="soc-grille">
   <div>
   <p class="lib" style="margin:0 0 6px">Logo</p>
   <p class="nom">Affiché en haut à droite de toutes les pages, sur les rapports et les tickets. PNG, JPG, GIF, WebP ou SVG, 2 Mo maximum.</p>
   <div class="apercu">{% if logo %}<img src="{{ logo }}" alt="Logo actuel">{% else %}Aucun logo{% endif %}</div>
   <form method="post" action="/maintenance/logo" enctype="multipart/form-data" class="ligne-cat">
    <input type="file" name="logo" accept=".png,.jpg,.jpeg,.gif,.webp,.svg,image/*" required>
    <button class="petit plein">{{ 'Remplacer' if logo else 'Envoyer' }}</button>
   </form>
   {% if logo %}<form method="post" action="/maintenance/logo/supprimer" style="margin-top:8px"
         onsubmit="return confirm('Retirer le logo ?');"><button class="petit rouge">Retirer le logo</button></form>{% endif %}
   </div>
   <div>
   <p class="lib" style="margin:0 0 6px">Coordonnées</p>
   <p class="nom">Reprises en en-tête des rapports (gestion, inventaire) et sur les tickets de caisse.</p>
   <form method="post" action="/maintenance/societe" class="pile" style="max-width:520px">
    {% for cle, libelle, exemple in champs_societe %}<label class="lib">{{ libelle }}</label>
    {% if cle == 'adresse' %}<textarea name="{{ cle }}" rows="2" placeholder="{{ exemple }}" style="font:inherit;padding:9px 12px;border:1px solid #c9d6e8;border-radius:8px">{{ soc[cle] }}</textarea>
    {% else %}<input name="{{ cle }}" value="{{ soc[cle] }}" placeholder="{{ exemple }}" style="padding:9px 12px">{% endif %}{% endfor %}
    <button class="petit plein">💾 Enregistrer</button>
   </form>
   </div>
   </div>
   <h4 class="soc-sous">🏪 Magasin</h4>
   <div class="soc-grille">
   <div>
   <p class="lib" style="margin:0 0 6px">Logo du magasin</p>
   <p class="nom">Imprimé sur les tickets de caisse à la place du logo de la société (facultatif).</p>
   <div class="apercu">{% if logo_mag %}<img src="{{ logo_mag }}" alt="Logo du magasin">{% else %}Aucun : le logo de la société est utilisé{% endif %}</div>
   <form method="post" action="/maintenance/logo" enctype="multipart/form-data" class="ligne-cat">
    <input type="hidden" name="quel" value="logo_magasin">
    <input type="file" name="logo" accept=".png,.jpg,.jpeg,.gif,.webp,.svg,image/*" required>
    <button class="petit plein">{{ 'Remplacer' if logo_mag else 'Envoyer' }}</button>
   </form>
   {% if logo_mag %}<form method="post" action="/maintenance/logo/supprimer" style="margin-top:8px"
         onsubmit="return confirm('Retirer le logo du magasin ?');"><input type="hidden" name="quel" value="logo_magasin">
         <button class="petit rouge">Retirer le logo du magasin</button></form>{% endif %}
   </div>
   <div>
   <p class="lib" style="margin:0 0 6px">Informations du magasin</p>
   <p class="nom">Sur les tickets de caisse (en-tête, heures d'ouverture, message) et sur le rapport de gestion du magasin.
    Une case vide reprend l'information de la société.</p>
   <form method="post" action="/maintenance/magasin" class="pile" style="max-width:520px">
    {% for cle, libelle, exemple in champs_magasin %}<label class="lib">{{ libelle }}</label>
    {% if cle in ('adresse', 'horaires') %}<textarea name="{{ cle }}" rows="2" placeholder="{{ exemple }}" style="font:inherit;padding:9px 12px;border:1px solid #c9d6e8;border-radius:8px">{{ mag[cle] }}</textarea>
    {% else %}<input name="{{ cle }}" value="{{ mag[cle] }}" placeholder="{{ exemple }}" style="padding:9px 12px">{% endif %}{% endfor %}
    <button class="petit plein">💾 Enregistrer</button>
   </form>
   </div>
   </div>
  </div>
  <div class="carte-maint" id="articles-csv" data-resume="{{ nb_articles }} article(s) · fichier CSV / Excel">
   <h3>📋 Articles : importer / exporter</h3>
   <p class="nom">Fichier CSV (Excel : « CSV séparateur point-virgule »). Colonnes reconnues :
    <b>reference</b> (obligatoire), nom, categorie, prix (achat), prix_vente, par_carton, cartons_par_gros,
    emplacement, code_barre, stock_min, par_palette, taux_tva (21, 12, 6, 0 ; vide = taux par défaut).
    Une case vide ne modifie pas la fiche existante.</p>
   <form method="post" action="/maintenance/import" enctype="multipart/form-data" class="ligne-cat">
    <input type="file" name="fichier" accept=".csv,.txt,text/csv" required>
    <button class="petit plein">Importer</button>
   </form>
   <p style="margin-top:12px"><a class="petit" style="text-decoration:none;display:inline-block"
      href="/maintenance/articles.csv">⬇ Exporter tous les articles ({{ nb_articles }})</a></p>
   <p class="nom">Astuce : exportez, complétez les prix dans Excel, puis réimportez le fichier.</p>
  </div>
  <div class="carte-maint" id="emplacements" data-resume="{{ nb_emplacements }} emplacement(s)">
   <h3>📍 Emplacements</h3>
   <p class="nom">Liste des emplacements (rayons, étagères…) proposés sur les téléphones à l'étape ① de l'inventaire.</p>
   <div class="apercu" style="height:auto;padding:14px;font-size:15px;color:#1d2733">
    {{ nb_emplacements }} emplacement(s) défini(s)</div>
   <a class="gros" style="display:inline-block;text-decoration:none;margin-top:4px" href="/emplacements">⚙ Configurer les emplacements</a>
  </div>
  <div class="carte-maint" id="caisse" data-resume="Magasin : {{ empl_caisse or 'non défini' }} · TVA par défaut {{ fmt_taux(tva_defaut) }} · {{ {'navigateur': 'Impression par le navigateur', 'pont': 'Imprimante tickets du poste de caisse', 'reseau': 'Imprimante réseau'}[impr.mode] }} · tiroir : {{ {'aucun': 'aucun', 'imprimante': 'sur l’imprimante', 'module': 'module USB'}[impr.tiroir_mode] }}">
   <h3>🛒 Caisse, imprimante et tiroir</h3>
   <p class="nom">Emplacement où se trouve la caisse : chaque vente retire les pièces vendues du stock de cet
    emplacement (et une vente annulée les remet).</p>
   <form method="post" action="/maintenance/caisse" class="ligne-cat" style="margin-top:10px">
    <select name="emplacement" style="min-width:220px">
     <option value="" {% if not empl_caisse %}selected{% endif %}>(non défini)</option>
     {% for e in emplacements %}<option value="{{ e }}" {% if e == empl_caisse %}selected{% endif %}>{{ e }}</option>{% endfor %}
     {% if empl_caisse and empl_caisse not in emplacements %}<option value="{{ empl_caisse }}" selected>{{ empl_caisse }}</option>{% endif %}
    </select>
    <button class="petit plein">Enregistrer</button>
   </form>
   <p class="nom" style="margin-top:16px">Taux de TVA par défaut : utilisé pour les articles sans taux propre
    (le taux se règle par article dans <a class="lien" href="/articles">Articles</a>).</p>
   <form method="post" action="/maintenance/tva" class="ligne-cat">
    <select name="tva">{% for t in taux_belges %}<option value="{{ t|int }}" {% if tva_defaut == t %}selected{% endif %}>{{ t|int }} %</option>{% endfor %}</select>
    <button class="petit plein">Enregistrer</button>
   </form>
   {% if not emplacements %}<p class="nom">Créez d'abord les emplacements (<a class="lien" href="/emplacements">Emplacements</a>).</p>{% endif %}
   <div id="impression">
   <h4 class="soc-sous">🖨️ Imprimante tickets et tiroir-caisse</h4>
   <form method="post" action="/maintenance/impression" class="pile" id="form-impr" style="max-width:none">
    <div class="soc-grille">
    <div>
     <h4 class="soc-sous" style="margin-top:0">🧾 Imprimante</h4>
     <label class="lib">Comment imprimer les tickets</label>
     <select name="mode" id="impr-mode">
      <option value="navigateur" {{ 'selected' if impr.mode == 'navigateur' }}>Fenêtre d’impression du navigateur (comme avant)</option>
      <option value="pont" {{ 'selected' if impr.mode == 'pont' }}>Imprimante tickets branchée sur le PC de caisse (pont d’impression)</option>
      <option value="reseau" {{ 'selected' if impr.mode == 'reseau' }}>Imprimante tickets réseau (Ethernet / Wi-Fi), pilotée par le serveur</option>
     </select>
     <div class="si-pont">
      <label class="lib">Imprimante sur le PC de caisse</label>
      <input name="cible" id="impr-cible" value="{{ impr.cible }}" list="liste-periph" placeholder="/dev/usb/lp0, COM3, win:Nom de l’imprimante, tcp:192.168.1.50:9100">
      <label class="lib">Adresse du pont d’impression (sur le PC de caisse)</label>
      <input name="pont" id="impr-pont" value="{{ impr.pont }}">
     </div>
     <div class="si-reseau">
      <label class="lib">Adresse de l’imprimante réseau</label>
      <input name="reseau" id="impr-reseau" value="{{ impr.reseau }}" placeholder="192.168.1.50:9100">
      <p class="nom">Le Raspberry doit pouvoir joindre cette adresse (même réseau, ou via le tunnel).</p>
     </div>
     <div class="si-escpos">
      <label class="lib">Largeur du papier</label>
      <select name="largeur">
       <option value="48" {{ 'selected' if impr.largeur == '48' }}>80 mm (48 caractères)</option>
       <option value="42" {{ 'selected' if impr.largeur == '42' }}>80 mm, police large (42 caractères)</option>
       <option value="32" {{ 'selected' if impr.largeur == '32' }}>58 mm (32 caractères)</option>
      </select>
      <label class="lib">Accents et symbole €</label>
      <select name="codes">{% for k, (n, c, lib) in pages_codes.items() %}<option value="{{ k }}" {{ 'selected' if impr.codes == k }}>{{ lib }}</option>{% endfor %}</select>
      <label class="coche"><input type="checkbox" name="logo" {{ 'checked' if impr.logo == '1' }}> Imprimer le logo (magasin, sinon société)</label>
      <label class="coche"><input type="checkbox" name="couper" {{ 'checked' if impr.couper == '1' }}> Couper le papier après le ticket</label>
      <label class="coche"><input type="checkbox" name="auto" {{ 'checked' if impr.auto == '1' }}> Imprimer le ticket automatiquement à chaque vente</label>
     </div>
    </div>
    <div>
     <h4 class="soc-sous" style="margin-top:0">💰 Tiroir-caisse</h4>
     <label class="lib">Branchement du tiroir</label>
     <select name="tiroir_mode" id="tiroir-mode">
      <option value="aucun" {{ 'selected' if impr.tiroir_mode == 'aucun' }}>Pas de tiroir piloté</option>
      <option value="imprimante" {{ 'selected' if impr.tiroir_mode == 'imprimante' }}>Branché sur l’imprimante tickets (prise RJ11/RJ12)</option>
      <option value="module" {{ 'selected' if impr.tiroir_mode == 'module' }}>Module USB de tiroir-caisse sur le PC de caisse (pont d’impression)</option>
     </select>
     <div class="si-module">
      <label class="lib">Port du module USB</label>
      <input name="tiroir_cible" id="tiroir-cible" value="{{ impr.tiroir_cible }}" list="liste-periph" placeholder="/dev/ttyUSB0 ou COM4">
      <label class="lib">Vitesse du port (bauds)</label>
      <input name="tiroir_vitesse" value="{{ impr.tiroir_vitesse }}" inputmode="numeric">
     </div>
     <div class="si-tiroir">
      <label class="lib">Ouvrir le tiroir</label>
      <select name="tiroir_quand">
       <option value="especes" {{ 'selected' if impr.tiroir_quand == 'especes' }}>À chaque vente payée en espèces</option>
       <option value="toujours" {{ 'selected' if impr.tiroir_quand == 'toujours' }}>À chaque vente (tous paiements)</option>
       <option value="jamais" {{ 'selected' if impr.tiroir_quand == 'jamais' }}>Seulement avec le bouton « 💰 Tiroir » de la caisse</option>
      </select>
      <label class="lib">Commande d’ouverture (hexadécimal)</label>
      <input name="tiroir_octets" value="{{ impr.tiroir_octets }}" placeholder="1B 70 00 19 FA">
      <p class="nom">« 1B 70 00 19 FA » convient à la plupart des imprimantes et des modules USB.
       Si le tiroir est branché sur la 2e prise de l’imprimante : « 1B 70 01 19 FA ».</p>
     </div>
    </div>
    </div>
    <datalist id="liste-periph"></datalist>
    <div class="ligne-cat" style="margin-top:6px">
     <button class="petit plein">💾 Enregistrer</button>
     <button type="button" class="petit si-pont-ou-module" id="impr-detecter">🔎 Détecter les périphériques de ce PC</button>
     <button type="button" class="petit si-escpos" id="impr-test">🧾 Imprimer un ticket de test</button>
     <button type="button" class="petit si-tiroir" id="tiroir-test">💰 Ouvrir le tiroir</button>
    </div>
    <div id="impr-etat" class="nom" style="margin-top:6px"></div>
   </form>
   <details class="si-pont-ou-module" style="margin-top:12px"><summary class="lien">Installer le pont d’impression sur le PC de caisse</summary>
    <p class="nom">Le pont est un petit programme qui tourne sur le PC de caisse (celui où sont branchés l’imprimante
     et le tiroir). Il n’écoute que sur ce PC (127.0.0.1) : rien n’est ouvert sur le réseau. Les tests ci-dessus
     doivent être faits <b>depuis le navigateur du PC de caisse</b>.</p>
    <p class="lib">PC de caisse sous Linux (Ubuntu…) — ouvrir un terminal et coller :</p>
    <pre class="cmd" id="cmd-pont">curl -fsSL {{ request.host_url }}pont-caisse/installer-linux.sh | bash</pre>
    <p class="lib">PC de caisse sous Windows</p>
    <p class="nom">1. Installer Python (python.org, cocher « Add to PATH »). 2. Télécharger
     <a class="lien" href="/pont-caisse/pont_caisse.py">pont_caisse.py</a> et
     <a class="lien" href="/pont-caisse/demarrer-pont.bat">demarrer-pont.bat</a> dans un même dossier (par ex. C:\\PontCaisse).
     3. Pour une imprimante installée dans Windows : <code>pip install pywin32</code>, puis destination « win:Nom de l’imprimante ».
     4. Double-cliquer demarrer-pont.bat, et en mettre un raccourci dans le dossier de démarrage (Win+R : <code>shell:startup</code>).</p>
    <p class="nom">Chrome peut demander la première fois l’autorisation d’accéder « aux appareils du réseau local » : répondre Autoriser.</p>
   </details>
   </div>
  </div>
  <div class="carte-maint" id="site-articles" data-resume="Ajouter les articles du catalogue en ligne">
   <h3>🌐 Articles du site cliteur.be</h3>
   <p class="nom">Lit le catalogue en ligne et <b>crée les articles</b> qui manquent : référence, nom, catégorie
    (rubrique du site), pièces par carton et photo. Les fiches existantes ne sont complétées que là où elles sont vides ;
    les prix et le stock ne sont jamais touchés.</p>
   <form method="post" action="/maintenance/articles-site" class="pile" style="max-width:none"
     onsubmit="this.querySelector('button').disabled = true; this.querySelector('button').textContent = '⏳ Lecture du site… (jusqu’à une minute)';">
    <input name="site" value="https://www.cliteur.be/" style="padding:9px 12px">
    <label class="coche"><input type="checkbox" name="photos" checked> Récupérer aussi les photos</label>
    <label class="coche"><input type="checkbox" name="ecraser"> Remplacer le nom / la catégorie des fiches existantes par ceux du site</label>
    <button class="petit plein">🌐 Ajouter les articles du site</button>
   </form>
  </div>
  <div class="carte-maint" id="site-photos" data-resume="Photos des articles depuis le site">
   <h3>🌐 Photos du site cliteur.be</h3>
   <p class="nom">Va lire le catalogue en ligne et met sur chaque article la photo du site qui porte la même référence
    (Réf. NV1 → article NV1). Les descriptions ne sont pas modifiées.</p>
   <form method="post" action="/maintenance/photos-site" class="pile" style="max-width:none"
     onsubmit="this.querySelector('button').disabled = true; this.querySelector('button').textContent = '⏳ Récupération en cours… (jusqu’à une minute)';">
    <input name="site" value="https://www.cliteur.be/" style="padding:9px 12px">
    <label class="coche"><input type="checkbox" name="remplacer"> Remplacer aussi les photos déjà présentes</label>
    <button class="petit plein">🌐 Récupérer les photos</button>
   </form>
  </div>
  <div class="carte-maint" id="sauvegardes" data-resume="{{ ('Dernière : ' ~ sauvegardes[0].date) if sauvegardes else 'Aucune sauvegarde' }}{{ ' · clé USB ✓' if cle.branchee else '' }}">
   <h3>💾 Sauvegardes</h3>
   <p class="nom">Une sauvegarde contient <b>tout</b> : articles, stock, inventaires, ventes, réglages, photos et logo.
    Une sauvegarde automatique est faite <b>chaque jour</b> (les {{ 14 }} dernières sont gardées sur le Raspberry).
    Téléchargez-en une de temps en temps sur un PC : si la carte SD du Raspberry lâche, c'est elle qui sauve tout.</p>
   <form method="post" action="/maintenance/sauvegarde">
    <button class="petit plein">💾 Faire une sauvegarde maintenant et la télécharger</button></form>
   {% if sauvegardes %}<div class="liste-sauv">
    {% for s in sauvegardes[:8] %}<div><a class="lien" href="/maintenance/sauvegarde/{{ s.nom }}">⬇ {{ s.date }}</a>
     <span class="nom">{{ {'auto': 'automatique', 'manuelle': 'manuelle', 'avant-restauration': 'avant restauration', 'avant-raz-ventes': 'avant remise à zéro des ventes'}.get(s.genre, s.genre) }} · {{ s.taille }}</span></div>{% endfor %}
    {% if sauvegardes|length > 8 %}<div class="nom">… et {{ sauvegardes|length - 8 }} plus ancienne(s)</div>{% endif %}
   </div>{% else %}<p class="nom">Aucune sauvegarde pour l'instant (la première automatique sera faite dans la demi-heure).</p>{% endif %}
   <div class="bloc-cle">
    <b>🔌 Clé USB</b>
    {% if cle.branchee %}<span class="pastille ok">● branchée</span>
     <div class="nom">{{ cle.libre }} libres sur {{ cle.total }} · {{ cle.nb }} sauvegarde(s) dessus{% if cle.derniere %}, la dernière du {{ cle.derniere }}{% endif %}.
      Chaque nouvelle sauvegarde y est copiée automatiquement (les {{ 60 }} plus récentes sont gardées).</div>
     <form method="post" action="/maintenance/sauvegarde-cle" style="margin-top:6px"><button class="petit">⬇ Copier la dernière sauvegarde sur la clé maintenant</button></form>
    {% elif cle.prepare %}<span class="pastille arret">● aucune clé</span>
     <div class="nom">Branchez une clé USB nommée <b>SAUVEGARDE</b> (FAT32 ou exFAT) : elle sera reconnue toute seule.</div>
    {% else %}<span class="pastille arret">● non configurée</span>
     <div class="nom">Pour copier aussi les sauvegardes sur une clé USB branchée au Raspberry : nommez la clé <b>SAUVEGARDE</b>
      (sous Windows : clic droit > Renommer), puis lancez une seule fois en SSH :</div>
     <pre class="code">sudo bash ~/inventaire/serveur/cle-usb.sh</pre>{% endif %}
    {% if cle.erreur %}<div class="nom" style="color:var(--rouge)">Dernière copie ratée : {{ cle.erreur }}</div>{% endif %}
   </div>
   <details style="margin-top:12px"><summary class="nom" style="cursor:pointer">♻ Restaurer une sauvegarde…</summary>
    <form method="post" action="/maintenance/restaurer" enctype="multipart/form-data" class="pile" style="margin-top:8px;max-width:none"
      onsubmit="return confirm('Remplacer TOUTES les données actuelles par celles de la sauvegarde ?\\nL’état actuel sera d’abord sauvegardé.');">
     {% if sauvegardes %}<label class="lib">Une sauvegarde du Raspberry…</label>
     <select name="existante"><option value="">— ou envoyer un fichier ci-dessous —</option>
      {% for s in sauvegardes %}<option value="{{ s.nom }}">{{ s.date }} ({{ s.genre }}, {{ s.taille }})</option>{% endfor %}</select>{% endif %}
     <label class="lib">… ou un fichier .zip téléchargé auparavant</label>
     <input type="file" name="fichier" accept=".zip">
     {% if mdp_defini %}<input type="password" name="mdp" placeholder="Mot de passe (celui de la remise à zéro)" required>{% endif %}
     <label class="coche"><input type="checkbox" name="confirme" required> Je veux remplacer les données actuelles</label>
     <button class="petit rouge plein-rouge">♻ Restaurer</button>
    </form></details>
  </div>
  <div class="carte-maint" id="tunnel" data-resume="{% if not tunnel.acces %}À activer{% elif tunnel.actif and tunnel.recent %}● Connecté{% elif tunnel.actif %}● En attente du VPS{% elif tunnel.configure %}Désactivé{% else %}Pas configuré{% endif %}">
   <h3>🔐 Tunnel vers le magasin (WireGuard)</h3>
   {% if not tunnel.acces %}
   <p class="nom">Pour que cette page puisse configurer le tunnel, lancez <b>une seule fois</b> en SSH sur le Raspberry :</p>
   <pre class="code">sudo bash ~/inventaire/serveur/tunnel/raspberry.sh installer-acces</pre>
   <p class="nom">puis rechargez cette page.</p>
   {% else %}
   <p class="nom">Le Raspberry appelle le VPS (aucun port à ouvrir sur la box). Dans le tunnel, ce serveur est
    <b>10.66.0.2</b> : au magasin, ouvrez <b>http://10.66.0.2:5000</b>.</p>
   <p>{% if tunnel.actif and tunnel.recent %}<span class="pastille ok">● Connecté</span> dernier échange {{ tunnel.contact }}
    {% elif tunnel.actif %}<span class="pastille attente">● En attente du VPS</span>{% if tunnel.contact %} dernier échange {{ tunnel.contact }}{% endif %}
    {% elif tunnel.configure %}<span class="pastille arret">● Désactivé</span>
    {% else %}<span class="pastille arret">● Pas encore configuré</span>{% endif %}</p>
   <form method="post" action="/maintenance/tunnel" class="pile" style="max-width:none">
    <label class="lib">Adresse publique du VPS (IP ou nom de domaine)</label>
    <input name="vps" value="{{ vps }}" placeholder="ex. 51.68.12.34 ou www.cliteur.be" required style="padding:9px 12px">
    <label class="lib">Clé publique du VPS (affichée par « sudo bash vps.sh »)</label>
    <input name="cle" value="{{ cle_vps }}" placeholder="44 caractères finissant par =" required style="padding:9px 12px;font-family:monospace">
    <button class="petit plein" name="action" value="configurer">💾 Enregistrer et activer le tunnel</button>
   </form>
   {% if tunnel.cle %}
   <p class="nom" style="margin-top:14px">Clé publique de ce Raspberry — sur le VPS, lancez une fois :</p>
   <pre class="code" id="cmd-vps">sudo bash vps.sh ajouter raspberry {{ tunnel.cle }} 10.66.0.2</pre>
   <button class="petit" type="button" onclick="const r = document.createRange(); r.selectNodeContents(document.getElementById('cmd-vps'));
     const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r);
     try { document.execCommand('copy'); this.textContent = '✔ Copié'; } catch (e) { this.textContent = 'Sélectionné : Ctrl+C'; }">📋 Copier la commande</button>
   {% endif %}
   {% if tunnel.configure %}
   <form method="post" action="/maintenance/tunnel" style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
    <button class="petit" name="action" value="tester">📡 Tester le tunnel</button>
    {% if tunnel.actif %}<button class="petit rouge" name="action" value="desactiver"
      onclick="return confirm('Désactiver le tunnel ? Le magasin ne pourra plus joindre le serveur.')">Désactiver</button>{% endif %}
   </form>{% endif %}
   {% endif %}
  </div>
  <div class="carte-maint zone-danger" id="remise-zero" data-resume="Stock · ventes du magasin — protégé par mot de passe">
   <h3>🧹 Remise à zéro (stock, ventes)</h3>
   {% if not mdp_defini %}
   <p class="nom">Protégé par un mot de passe. Choisissez-le d'abord (4 caractères minimum) : il sera demandé à chaque remise à zéro.</p>
   <form method="post" action="/maintenance/mot-de-passe" class="pile">
    <input type="password" name="nouveau" placeholder="Nouveau mot de passe" required minlength="4" autocomplete="new-password">
    <input type="password" name="confirmation" placeholder="Confirmer le mot de passe" required autocomplete="new-password">
    <button class="petit plein">Définir le mot de passe</button>
   </form>
   {% else %}
   <p class="nom">Tout le stock repart de <b>0</b> partout : comptages, ventes et transferts ne comptent plus, les demandes de
    recomptage sont retirées. Les articles, prix, emplacements et l'historique des ventes sont gardés.
    Une copie du stock actuel est enregistrée avant (dossier <i>donnees/archives</i>).</p>
   <form method="post" action="/maintenance/stock-zero" class="pile"
     onsubmit="return confirm('Remettre TOUT le stock à zéro ?\\nCette opération ne peut pas être annulée.');">
    <input type="password" name="mdp" placeholder="Mot de passe" required autocomplete="current-password">
    <label class="coche"><input type="checkbox" name="confirme" required> Je veux remettre tout le stock à zéro</label>
    <button class="petit rouge plein-rouge">🧹 Remettre le stock à zéro</button>
   </form>
   <h4 class="soc-sous">🧾 Ventes du magasin</h4>
   <p class="nom">Efface <b>toutes les ventes de la caisse</b> ({{ nb_ventes }} ticket(s){% if premiere_vente %}, depuis le {{ premiere_vente }}{% endif %}) :
    journal des ventes, chiffres des rapports de gestion, ventes du jour, favoris « les plus vendus ».
    Avant, une <b>sauvegarde complète</b> est faite et le journal des ventes est copié en CSV (dossier <i>donnees/archives</i>).
    Par défaut le stock ne bouge pas (les pièces vendues restent sorties du stock).</p>
   <form method="post" action="/maintenance/ventes-zero" class="pile" style="max-width:520px"
     onsubmit="return confirm('Effacer TOUTES les ventes du magasin ?\nUne sauvegarde est faite avant, mais les ventes disparaîtront des rapports.');">
    <input type="password" name="mdp" placeholder="Mot de passe" required autocomplete="current-password">
    <label class="coche"><input type="checkbox" name="stock"> Remettre aussi en stock les pièces vendues (comme si les ventes n'avaient pas eu lieu)</label>
    <label class="coche"><input type="checkbox" name="numeros"> Recommencer la numérotation des tickets à 1</label>
    <label class="coche"><input type="checkbox" name="confirme" required> Je veux effacer toutes les ventes du magasin</label>
    <button class="petit rouge plein-rouge">🧾 Remettre les ventes à zéro</button>
   </form>
   <details style="margin-top:12px"><summary class="nom" style="cursor:pointer">Changer le mot de passe</summary>
    <form method="post" action="/maintenance/mot-de-passe" class="pile" style="margin-top:8px">
     <input type="password" name="ancien" placeholder="Mot de passe actuel" required autocomplete="current-password">
     <input type="password" name="nouveau" placeholder="Nouveau mot de passe" required minlength="4" autocomplete="new-password">
     <input type="password" name="confirmation" placeholder="Confirmer" required autocomplete="new-password">
     <button class="petit">Changer</button>
    </form></details>
   {% endif %}
  </div>
 </div>
 <script>
 // ---- imprimante tickets / tiroir : champs selon les choix, tests depuis ce PC
 (function () {
  const f = document.getElementById('form-impr'); if (!f) return;
  const $i = id => document.getElementById(id), etat = $i('impr-etat');
  function montrer() {
   const m = $i('impr-mode').value, t = $i('tiroir-mode').value;
   const vis = {'si-pont': m === 'pont', 'si-reseau': m === 'reseau', 'si-escpos': m !== 'navigateur',
                'si-module': t === 'module', 'si-tiroir': t !== 'aucun', 'si-pont-ou-module': m === 'pont' || t === 'module'};
   document.querySelectorAll('#impression [class*="si-"]').forEach(el => {
    const c = [...el.classList].find(x => x.startsWith('si-')); el.style.display = vis[c] ? '' : 'none'; });
  }
  f.addEventListener('change', montrer); montrer();
  const dire = (t, ok) => { etat.innerHTML = t; etat.style.color = ok ? 'var(--vert)' : 'var(--rouge)'; };
  const valeurs = () => Object.fromEntries([...new FormData(f)].map(([k, v]) => [k, v]).concat(
    ['logo', 'couper', 'auto'].map(k => [k, f.elements[k].checked ? '1' : '0'])));
  async function pont(chemin, corps) {
   const url = $i('impr-pont').value.replace(/[/]+$/, '') + chemin;
   const r = await fetch(url, corps ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(corps)} : {});
   const d = await r.json(); if (!d.ok) throw new Error(d.erreur || 'erreur'); return d;
  }
  const horsPont = 'Pont d’impression injoignable depuis ce PC : faites le test sur le PC de caisse, après avoir installé le pont (voir plus bas).';
  $i('impr-detecter').onclick = async () => {
   try {
    const d = await pont('/peripheriques');
    $i('liste-periph').innerHTML = d.peripheriques.map(p => `<option value="${p.cible}">${p.type}</option>`).join('');
    dire(d.peripheriques.length ? '✔ Trouvé sur ce PC : ' + d.peripheriques.map(p => `<b>${p.cible}</b> (${p.type})`).join(' · ')
         + '<br>Choisissez-les dans les cases « Imprimante » / « Port du module » (liste proposée).' : 'Pont joignable, mais aucun périphérique trouvé (branché et allumé ?).', true);
   } catch (e) { dire(e instanceof TypeError ? horsPont : '✖ ' + e.message, false); }
  };
  $i('impr-test').onclick = async () => {
   const v = valeurs();
   try {
    if (v.mode === 'reseau') {
     const d = await (await fetch('/caisse/escpos/test', {method: 'POST', headers: {'Content-Type': 'application/json'},
       body: JSON.stringify(Object.assign(v, {envoyer: 'reseau'}))})).json();
     if (!d.ok) throw new Error(d.erreur);
    } else {
     const d = await (await fetch('/caisse/escpos/test', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(v)})).json();
     await pont('/imprimer', {cible: v.cible, data: d.data});
    }
    dire('✔ Ticket de test envoyé. S’il ne sort rien : vérifiez la destination ; accents faux : changez « Accents et symbole € ».', true);
   } catch (e) { dire(e instanceof TypeError ? horsPont : '✖ ' + e.message, false); }
  };
  $i('tiroir-test').onclick = async () => {
   const v = valeurs();
   try {
    const hex = (v.tiroir_octets || '1B 70 00 19 FA').replace(/[^0-9a-fA-F]/g, '');
    const b64 = btoa(String.fromCharCode(...(hex.match(/../g) || []).map(h => parseInt(h, 16))));
    if (v.tiroir_mode === 'module') await pont('/tiroir', {cible: v.tiroir_cible, data: b64, vitesse: v.tiroir_vitesse});
    else if (v.mode === 'reseau') {
     const d = await (await fetch('/caisse/escpos/test', {method: 'POST', headers: {'Content-Type': 'application/json'},
       body: JSON.stringify(Object.assign(v, {envoyer: 'reseau', tiroir: 1}))})).json();
     if (!d.ok) throw new Error(d.erreur);
    } else await pont('/tiroir', {cible: v.cible, data: b64});
    dire('✔ Commande d’ouverture envoyée au tiroir.', true);
   } catch (e) { dire(e instanceof TypeError ? horsPont : '✖ ' + e.message, false); }
  };
 })();

 // Tuiles : seul le titre est visible ; un clic déplie la carte (une seule ouverte à la fois)
 (function () {
   const cartes = [...document.querySelectorAll('.cartes > .carte-maint')];
   const memo = { get() { try { return sessionStorage.getItem('maint-ouverte'); } catch (e) { return null; } },
                  set(v) { try { v ? sessionStorage.setItem('maint-ouverte', v) : sessionStorage.removeItem('maint-ouverte'); } catch (e) {} } };
   cartes.forEach(c => {
     const h = c.querySelector('h3'); if (!h) return;
     const corps = document.createElement('div'); corps.className = 'corps-maint';
     while (h.nextSibling) corps.appendChild(h.nextSibling);
     c.appendChild(corps);
     const tete = document.createElement('button'); tete.type = 'button'; tete.className = 'tete-maint';
     tete.innerHTML = '<span class="titre-maint"></span><span class="resume-maint"></span><span class="chevron">›</span>';
     tete.querySelector('.titre-maint').textContent = h.textContent;
     tete.querySelector('.resume-maint').textContent = c.dataset.resume || '';
     h.replaceWith(tete);
     tete.addEventListener('click', () => ouvrir(c.classList.contains('ouverte') ? null : c, true));
   });
   function ouvrir(carte, defiler) {
     cartes.forEach(c => c.classList.toggle('ouverte', c === carte));
     memo.set(carte ? carte.id : null);
     if (carte && defiler) carte.scrollIntoView({behavior: 'smooth', block: 'start'});
   }
   const cible = (location.hash && document.getElementById(location.hash.slice(1))) || document.getElementById(memo.get() || '-');
   if (cible && cartes.includes(cible)) ouvrir(cible, false);
 })();
 </script>
</main></body></html>"""


@app.get("/maintenance")
def maintenance():
    f = chemin_logo()
    return render_template_string(
        entete("Maintenance", "maintenance") + PAGE_MAINTENANCE,
        logo=f"/logo?v={int(os.path.getmtime(f))}" if f else None,
        nb_articles=db().execute("SELECT COUNT(*) FROM articles").fetchone()[0],
        nb_emplacements=db().execute("SELECT COUNT(*) FROM emplacements").fetchone()[0],
        emplacements=liste_emplacements(), empl_caisse=reglage("emplacement_caisse"),
        mdp_defini=bool(reglage("mdp_stock")), tunnel=etat_tunnel(), sauvegardes=liste_sauvegardes(),
        infos=infos_serveur(), cle=etat_cle(), soc=societe(), champs_societe=CHAMPS_SOCIETE,
        mag=magasin_infos(), champs_magasin=CHAMPS_MAGASIN, logo_mag=url_logo("logo_magasin"),
        impr=reglages_impression(), pages_codes=PAGES_CODES,
        nb_ventes=db().execute("SELECT COUNT(*) FROM ventes").fetchone()[0],
        premiere_vente=(lambda d: f"{d[8:10]}/{d[5:7]}/{d[:4]}" if d else "")(db().execute("SELECT MIN(date) FROM ventes").fetchone()[0]),
        fmt_taux=fmt_taux, tva_defaut=tva_defaut(), taux_belges=TAUX_BELGES_FLOAT,
        vps=reglage("tunnel_vps"), cle_vps=reglage("tunnel_cle_vps"),
        message=request.args.get("ok") or request.args.get("err"), echec=bool(request.args.get("err")),
    )


# ---- informations sur la machine (tuile « Serveur » de la page Maintenance)
def _lire(chemin, defaut=""):
    try:
        with open(chemin, encoding="utf-8", errors="replace") as f:
            return f.read().strip().strip("\x00")
    except OSError:
        return defaut


def _taille_dossier(racine):
    total = 0
    for dossier, _, fichiers in os.walk(racine):
        for f in fichiers:
            try:
                total += os.path.getsize(os.path.join(dossier, f))
            except OSError:
                pass
    return total


def _octets(n):
    for unite in ("o", "Ko", "Mo", "Go", "To"):
        if n < 1024 or unite == "To":
            return f"{n:.0f} {unite}" if unite in ("o", "Ko") else f"{n:.1f} {unite}"
        n /= 1024


def infos_serveur():
    i = {}
    i["modele"] = (_lire("/proc/device-tree/model") or
                   " ".join(x for x in (_lire("/sys/devices/virtual/dmi/id/sys_vendor"),
                                        _lire("/sys/devices/virtual/dmi/id/product_version")
                                        or _lire("/sys/devices/virtual/dmi/id/product_name")) if x) or "inconnu")
    systeme = dict(l.split("=", 1) for l in _lire("/etc/os-release").splitlines() if "=" in l)
    i["systeme"] = systeme.get("PRETTY_NAME", "").strip('"') or sys.platform
    i["nom"] = socket.gethostname()
    try:
        i["adresses"] = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=3).stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        i["adresses"] = []
    secondes = int(float((_lire("/proc/uptime") or "0").split()[0]))
    j, h, m = secondes // 86400, secondes % 86400 // 3600, secondes % 3600 // 60
    i["allume"] = (f"{j} j " if j else "") + f"{h} h {m:02d}"
    t = _lire("/sys/class/thermal/thermal_zone0/temp")
    i["temp"] = round(int(t) / 1000, 1) if t.lstrip("-").isdigit() else None
    try:
        i["charge"] = os.getloadavg()
    except OSError:
        i["charge"] = None
    i["coeurs"] = os.cpu_count() or 1
    mem = {}
    for l in _lire("/proc/meminfo").splitlines():
        k, _, v = l.partition(":")
        if v.strip().split()[0:1]:
            mem[k] = int(v.split()[0]) * 1024
    if mem.get("MemTotal"):
        i["ram_total"] = mem["MemTotal"]
        i["ram_util"] = mem["MemTotal"] - mem.get("MemAvailable", mem.get("MemFree", 0))
        i["ram_pct"] = round(100 * i["ram_util"] / i["ram_total"])
    d = shutil.disk_usage(DOSSIER)
    i["disque_total"], i["disque_util"], i["disque_pct"] = d.total, d.used, round(100 * d.used / d.total)
    racine = _lire("/proc/mounts")
    for l in racine.splitlines():
        p = l.split()
        if len(p) > 1 and p[1] == "/":
            i["disque_nom"] = p[0]
    # bridage (Raspberry) : sous-tension / surchauffe
    i["bride"] = None
    try:
        r = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=3)
        if r.returncode == 0 and "=" in r.stdout:
            v = int(r.stdout.strip().split("=")[1], 16)
            alertes = []
            if v & 0x1: alertes.append("sous-tension en ce moment")
            if v & 0x4: alertes.append("bridé en ce moment")
            if v & 0x8: alertes.append("surchauffe en ce moment")
            if v & 0x10000: alertes.append("sous-tension depuis le démarrage")
            if v & 0x40000: alertes.append("bridage depuis le démarrage")
            if v & 0x80000: alertes.append("surchauffe depuis le démarrage")
            i["bride"] = alertes
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    i["python"] = sys.version.split()[0]
    try:
        import importlib.metadata as md
        i["flask"] = md.version("flask")
    except Exception:
        i["flask"] = "?"
    try:
        r = git("log", "-1", "--format=%h · %cd", "--date=format:%d/%m/%Y %H:%M", timeout=5)
        i["version"] = r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        i["version"] = ""
    i["base"] = os.path.getsize(BASE) if os.path.exists(BASE) else 0
    i["photos"] = _taille_dossier(PHOTOS) + _taille_dossier(DONNEES)
    i["sauvegardes"] = _taille_dossier(SAUVEGARDES) if os.path.isdir(SAUVEGARDES) else 0
    i["octets"] = _octets
    return i


# ---- sauvegardes : base de données + photos + logo, en un fichier .zip
SAUVEGARDES = os.environ.get("INVENTAIRE_SAUVEGARDES", os.path.join(DOSSIER, "sauvegardes"))
GARDER_AUTO = 14      # sauvegardes automatiques quotidiennes gardées
GARDER_MANUELLES = 10
_verrou_sauvegarde = threading.Lock()


def creer_sauvegarde(genre="manuelle"):
    """Crée sauvegardes/sauvegarde_<genre>_AAAA-MM-JJ_HHMMSS.zip et renvoie son chemin.
    La base est copiée avec l'outil de sauvegarde de SQLite : copie cohérente même pendant l'utilisation."""
    os.makedirs(SAUVEGARDES, exist_ok=True)
    with _verrou_sauvegarde:
        nom = f"sauvegarde_{genre}_{datetime.now():%Y-%m-%d_%H%M%S}.zip"
        chemin = os.path.join(SAUVEGARDES, nom)
        tmp_db = chemin + ".db"
        src, dst = sqlite3.connect(BASE), sqlite3.connect(tmp_db)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        try:
            with zipfile.ZipFile(chemin + ".part", "w") as z:
                z.write(tmp_db, "inventaire.db", compress_type=zipfile.ZIP_DEFLATED)
                for racine, arc in ((PHOTOS, "photos"), (DONNEES, "donnees")):
                    for dossier, _, fichiers in os.walk(racine):
                        for f in fichiers:
                            complet = os.path.join(dossier, f)
                            dedans = os.path.join(arc, os.path.relpath(complet, racine))
                            deja_compresse = f.lower().rsplit(".", 1)[-1] in ("jpg", "jpeg", "png", "webp", "gif", "zip")
                            z.write(complet, dedans,
                                    compress_type=zipfile.ZIP_STORED if deja_compresse else zipfile.ZIP_DEFLATED)
                z.writestr("LISEZMOI.txt", f"Sauvegarde du serveur d'inventaire du {datetime.now():%d/%m/%Y %H:%M}.\n"
                           "Restauration : page Maintenance > Sauvegardes > Restaurer.\n")
            os.replace(chemin + ".part", chemin)
        finally:
            for f in (tmp_db, chemin + ".part"):
                if os.path.exists(f):
                    os.remove(f)
        # ménage : on garde les plus récentes
        for g_, garder in (("auto", GARDER_AUTO), ("manuelle", GARDER_MANUELLES)):
            anciennes = sorted(f for f in os.listdir(SAUVEGARDES) if f.startswith(f"sauvegarde_{g_}_") and f.endswith(".zip"))
            for f in anciennes[:-garder]:
                os.remove(os.path.join(SAUVEGARDES, f))
    copier_sur_cle(chemin)
    return chemin


# ---- copie des sauvegardes sur une clé USB branchée sur le serveur
CLE_USB = os.environ.get("INVENTAIRE_CLE_USB", "/media/sauvegarde")   # préparée par serveur/cle-usb.sh
GARDER_SUR_CLE = 60
_cle = {"derniere": None, "erreur": None}


def dossier_cle():
    """Dossier de la clé USB si une clé est branchée et accessible en écriture, sinon None.
    Cherche /media/sauvegarde (montage automatique), puis une clé montée ailleurs dans /media."""
    candidats = [CLE_USB]
    try:
        for d in sorted(os.listdir("/media")):
            p = os.path.join("/media", d)
            candidats += [os.path.join(p, x) for x in sorted(os.listdir(p))] if not os.path.ismount(p) else [p]
    except OSError:
        pass
    for c in dict.fromkeys(candidats):
        if c == CLE_USB and not os.path.exists("/dev/disk/by-label/SAUVEGARDE") and not os.path.ismount(c):
            continue               # pas de clé SAUVEGARDE branchée : inutile d'attendre le montage automatique
        try:
            os.listdir(c)          # déclenche le montage automatique
        except OSError:
            continue
        if os.path.ismount(c) and os.access(c, os.W_OK):
            return c
    return None


def copier_sur_cle(chemin):
    """Copie une sauvegarde sur la clé (si elle est là) ; garde les GARDER_SUR_CLE plus récentes."""
    racine = dossier_cle()
    if not racine:
        return False
    try:
        dest = os.path.join(racine, "inventaire-sauvegardes")
        os.makedirs(dest, exist_ok=True)
        cible = os.path.join(dest, os.path.basename(chemin))
        shutil.copyfile(chemin, cible + ".part")
        with open(cible + ".part", "rb+") as f:   # écrit vraiment sur la clé avant de la déclarer bonne
            os.fsync(f.fileno())
        os.replace(cible + ".part", cible)
        fichiers = sorted(f for f in os.listdir(dest) if f.startswith("sauvegarde_") and f.endswith(".zip"))
        for f in fichiers[:-GARDER_SUR_CLE]:
            os.remove(os.path.join(dest, f))
        _cle.update(derniere=datetime.now().strftime("%d/%m/%Y %H:%M"), erreur=None)
        return True
    except OSError as e:
        _cle["erreur"] = str(e)
        return False


def etat_cle():
    racine = dossier_cle()
    if not racine:
        return {"branchee": False, "prepare": "LABEL=SAUVEGARDE" in _lire("/etc/fstab"), "erreur": _cle["erreur"]}
    d = shutil.disk_usage(racine)
    dest = os.path.join(racine, "inventaire-sauvegardes")
    fichiers = sorted(f for f in os.listdir(dest) if f.endswith(".zip")) if os.path.isdir(dest) else []
    derniere = None
    if fichiers:
        m = re.search(r"(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)", fichiers[-1])
        derniere = f"{m.group(3)}/{m.group(2)}/{m.group(1)} {m.group(4)}:{m.group(5)}" if m else fichiers[-1]
    return {"branchee": True, "dossier": racine, "libre": _octets(d.free), "total": _octets(d.total),
            "nb": len(fichiers), "derniere": derniere, "erreur": _cle["erreur"]}


@app.post("/maintenance/sauvegarde-cle")
def maintenance_sauvegarde_cle():
    """Copie la sauvegarde la plus récente sur la clé (ou en crée une si aucune n'existe)."""
    if not dossier_cle():
        return redirect(url_for("maintenance", err="Aucune clé USB détectée sur le serveur.") + "#sauvegardes")
    try:
        existantes = liste_sauvegardes()
        if existantes:
            ok = copier_sur_cle(os.path.join(SAUVEGARDES, existantes[0]["nom"]))
        else:
            creer_sauvegarde("manuelle")
            ok = True
    except Exception as e:
        return redirect(url_for("maintenance", err=f"Copie impossible : {e}") + "#sauvegardes")
    if not ok:
        return redirect(url_for("maintenance", err=f"Copie sur la clé impossible : {_cle['erreur']}") + "#sauvegardes")
    return redirect(url_for("maintenance", ok="Sauvegarde copiée sur la clé USB ✓") + "#sauvegardes")


def liste_sauvegardes():
    if not os.path.isdir(SAUVEGARDES):
        return []
    res = []
    for f in sorted(os.listdir(SAUVEGARDES), reverse=True):
        m = re.fullmatch(r"sauvegarde_([\w-]+?)_(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)\d\d\.zip", f)
        if m:
            taille = os.path.getsize(os.path.join(SAUVEGARDES, f))
            res.append({"nom": f, "genre": m.group(1), "date": f"{m.group(4)}/{m.group(3)}/{m.group(2)} {m.group(5)}:{m.group(6)}",
                        "taille": f"{taille / 1048576:.1f} Mo" if taille > 1048576 else f"{taille // 1024} Ko"})
    return res


def sauvegarde_quotidienne():
    """Tourne en tâche de fond : une sauvegarde automatique par jour (après 2 h du matin)."""
    while True:
        try:
            aujourdhui = datetime.now()
            deja = os.path.isdir(SAUVEGARDES) and any(
                f.startswith(f"sauvegarde_auto_{aujourdhui:%Y-%m-%d}") for f in os.listdir(SAUVEGARDES))
            if not deja and aujourdhui.hour >= 2:
                creer_sauvegarde("auto")
        except Exception as e:  # ne jamais arrêter le serveur pour une sauvegarde ratée
            print("Sauvegarde automatique impossible :", e, file=sys.stderr)
        time.sleep(1800)


@app.post("/maintenance/sauvegarde")
def maintenance_sauvegarde():
    try:
        chemin = creer_sauvegarde("manuelle")
    except Exception as e:
        return redirect(url_for("maintenance", err=f"Sauvegarde impossible : {e}") + "#sauvegardes")
    return send_file(chemin, as_attachment=True, download_name=os.path.basename(chemin))


@app.get("/maintenance/sauvegarde/<nom>")
def maintenance_sauvegarde_telecharger(nom):
    if not re.fullmatch(r"sauvegarde_[\w-]+\.zip", nom):
        return "nom invalide", 400
    return send_from_directory(SAUVEGARDES, nom, as_attachment=True)


@app.post("/maintenance/restaurer")
def maintenance_restaurer():
    """Remplace la base et les fichiers par ceux d'une sauvegarde (une sauvegarde de l'état actuel est faite avant)."""
    f = request.files.get("fichier")
    if reglage("mdp_stock") and not mdp_correct(request.form.get("mdp") or ""):
        return redirect(url_for("maintenance", err="Mot de passe incorrect : rien n'a été restauré.") + "#sauvegardes")
    if not request.form.get("confirme"):
        return redirect(url_for("maintenance", err="Cochez la case de confirmation.") + "#sauvegardes")
    nom_existant = request.form.get("existante") or ""
    os.makedirs(SAUVEGARDES, exist_ok=True)
    if nom_existant:
        if not re.fullmatch(r"sauvegarde_[\w-]+\.zip", nom_existant):
            return redirect(url_for("maintenance", err="Sauvegarde inconnue.") + "#sauvegardes")
        zip_chemin = os.path.join(SAUVEGARDES, nom_existant)
    elif f and f.filename:
        zip_chemin = os.path.join(SAUVEGARDES, "restauration_envoyee.zip")
        f.save(zip_chemin)
    else:
        return redirect(url_for("maintenance", err="Choisissez un fichier de sauvegarde (.zip).") + "#sauvegardes")
    try:
        with zipfile.ZipFile(zip_chemin) as z:
            noms = z.namelist()
            if "inventaire.db" not in noms:
                raise ValueError("ce fichier n'est pas une sauvegarde du serveur d'inventaire")
            for n in noms:  # pas de chemins qui sortent des dossiers prévus
                if n.startswith("/") or ".." in n.split("/") or not (n == "inventaire.db" or n == "LISEZMOI.txt"
                                                                    or n.startswith("photos/") or n.startswith("donnees/")):
                    raise ValueError(f"élément inattendu dans la sauvegarde : {n}")
            tmp_db = BASE + ".restauration"
            with z.open("inventaire.db") as src, open(tmp_db, "wb") as dst:
                shutil.copyfileobj(src, dst)
            c = sqlite3.connect(tmp_db)
            try:
                ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                c.execute("SELECT COUNT(*) FROM articles").fetchone()
            finally:
                c.close()
            if not ok:
                os.remove(tmp_db)
                raise ValueError("la base de données de cette sauvegarde est abîmée")
            avant = creer_sauvegarde("avant-restauration")
            for n in noms:
                if n.startswith("photos/") or n.startswith("donnees/"):
                    racine = PHOTOS if n.startswith("photos/") else DONNEES
                    cible = os.path.join(racine, n.split("/", 1)[1])
                    if n.endswith("/"):
                        continue
                    os.makedirs(os.path.dirname(cible), exist_ok=True)
                    with z.open(n) as src, open(cible, "wb") as dst:
                        shutil.copyfileobj(src, dst)
            os.replace(tmp_db, BASE)
    except (zipfile.BadZipFile, ValueError, sqlite3.DatabaseError, OSError) as e:
        return redirect(url_for("maintenance", err=f"Restauration impossible : {e}") + "#sauvegardes")
    finally:
        if os.path.exists(BASE + ".restauration"):
            os.remove(BASE + ".restauration")
        if not nom_existant and os.path.exists(os.path.join(SAUVEGARDES, "restauration_envoyee.zip")):
            os.remove(os.path.join(SAUVEGARDES, "restauration_envoyee.zip"))
    redemarrer()
    return redirect(url_for("maintenance", ok=f"Sauvegarde restaurée ✓ (l'état précédent est gardé dans "
                                              f"{os.path.basename(avant)}). Le serveur redémarre…") + "#sauvegardes")


# ---- tunnel WireGuard vers le VPS (magasin distant) : piloté via un script root autorisé par sudo
OUTIL_TUNNEL = "/usr/local/sbin/inventaire-tunnel"
CLE_WG = re.compile(r"[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=")
HOTE_VPS = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def outil_tunnel(*args, delai=20):
    return subprocess.run(["sudo", "-n", OUTIL_TUNNEL, *args], capture_output=True, text=True, timeout=delai)


def etat_tunnel():
    """{"acces": bool, "actif": bool, "cle": ..., "contact": "il y a 12 s", ...}"""
    try:
        r = outil_tunnel("etat", delai=10)
    except (OSError, subprocess.TimeoutExpired):
        return {"acces": False}
    if r.returncode != 0:
        return {"acces": False}
    e = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
    etat = {"acces": True, "installe": e.get("installe") == "oui", "configure": e.get("configure") == "oui",
            "actif": e.get("actif") == "oui", "cle": e.get("cle", ""), "endpoint": e.get("endpoint", "")}
    contact = int(e.get("contact") or 0)
    if contact:
        ecart = int(time.time()) - contact
        etat["recent"] = ecart < 180  # le Raspberry relance le VPS toutes les 25 s
        etat["contact"] = (f"il y a {ecart} s" if ecart < 120 else f"il y a {ecart // 60} min" if ecart < 7200
                           else f"il y a {ecart // 3600} h")
    return etat


@app.post("/maintenance/tunnel")
def maintenance_tunnel():
    action = request.form.get("action", "configurer")
    try:
        if action == "tester":
            r = subprocess.run(["ping", "-c", "3", "-W", "2", "10.66.0.1"], capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                return redirect(url_for("maintenance", ok="Tunnel OK ✓ : le VPS (10.66.0.1) répond.") + "#tunnel")
            return redirect(url_for("maintenance", err="Le VPS (10.66.0.1) ne répond pas dans le tunnel. "
                                    "Vérifiez que la clé du Raspberry est bien ajoutée sur le VPS.") + "#tunnel")
        if action == "desactiver":
            outil_tunnel("desactiver")
            return redirect(url_for("maintenance", ok="Tunnel désactivé.") + "#tunnel")
        vps = (request.form.get("vps") or "").strip().removeprefix("https://").removeprefix("http://")
        vps = vps.split("/")[0].removesuffix(":51820")
        cle = (request.form.get("cle") or "").strip()
        if not HOTE_VPS.fullmatch(vps):
            return redirect(url_for("maintenance", err="Adresse du VPS invalide (adresse IP ou nom de domaine).") + "#tunnel")
        if not CLE_WG.fullmatch(cle):
            return redirect(url_for("maintenance", err="Clé publique du VPS invalide : 44 caractères finissant par « = » "
                                    "(affichée par « sudo bash vps.sh » sur le VPS).") + "#tunnel")
        ecrire_reglage("tunnel_vps", vps)
        ecrire_reglage("tunnel_cle_vps", cle)
        r = outil_tunnel("configurer", vps, cle, delai=240)
        if r.returncode != 0:
            return redirect(url_for("maintenance", err="Échec de la configuration : "
                                    + (r.stdout + r.stderr).strip()[-300:]) + "#tunnel")
        return redirect(url_for("maintenance", ok="Tunnel configuré ✓ — ajoutez maintenant la clé du Raspberry sur "
                                "le VPS (commande ci-dessous).") + "#tunnel")
    except (OSError, subprocess.TimeoutExpired) as e:
        return redirect(url_for("maintenance", err=f"Erreur : {e}") + "#tunnel")


def hacher_mdp(mdp, sel=None):
    sel = sel or os.urandom(16).hex()
    return sel + "$" + hashlib.pbkdf2_hmac("sha256", mdp.encode("utf-8"), bytes.fromhex(sel), 200_000).hex()


def mdp_correct(mdp):
    enregistre = reglage("mdp_stock")
    if not enregistre or "$" not in enregistre:
        return False
    ok = hmac.compare_digest(hacher_mdp(mdp, enregistre.split("$")[0]), enregistre)
    if not ok:
        time.sleep(1.5)  # freine les essais au hasard
    return ok


@app.post("/maintenance/mot-de-passe")
def maintenance_mot_de_passe():
    f = request.form
    if reglage("mdp_stock") and not mdp_correct(f.get("ancien") or ""):
        return redirect(url_for("maintenance", err="Mot de passe actuel incorrect."))
    nouveau = f.get("nouveau") or ""
    if len(nouveau) < 4:
        return redirect(url_for("maintenance", err="Mot de passe trop court (4 caractères minimum)."))
    if nouveau != (f.get("confirmation") or ""):
        return redirect(url_for("maintenance", err="Les deux mots de passe ne sont pas identiques."))
    ecrire_reglage("mdp_stock", hacher_mdp(nouveau))
    return redirect(url_for("maintenance", ok="Mot de passe enregistré ✓"))


@app.post("/maintenance/stock-zero")
def maintenance_stock_zero():
    if not reglage("mdp_stock"):
        return redirect(url_for("maintenance", err="Définissez d'abord un mot de passe."))
    if not mdp_correct(request.form.get("mdp") or ""):
        return redirect(url_for("maintenance", err="Mot de passe incorrect : le stock n'a pas été modifié."))
    if not request.form.get("confirme"):
        return redirect(url_for("maintenance", err="Cochez la case de confirmation."))
    inv = inventaire_actif()
    maintenant = datetime.now()
    # Copie de sécurité du stock tel qu'il était
    dossier = os.path.join(DONNEES, "archives")
    os.makedirs(dossier, exist_ok=True)
    fichier = os.path.join(dossier, f"stock_avant_remise_a_zero_{maintenant:%Y%m%d_%H%M%S}.csv")
    noms = {a["reference"]: a["nom"] for a in db().execute("SELECT reference, nom FROM articles")}
    with open(fichier, "w", encoding="utf-8-sig", newline="") as sortie:
        w = csv.writer(sortie, delimiter=";", lineterminator="\r\n")
        w.writerow(["reference", "nom", "emplacement", "compte", "vendu", "transferts", "stock"])
        for (ref, empl), v in sorted(stock_actuel(inv["id"]).items(),
                                     key=lambda x: (cle_naturelle(x[0][0]), cle_naturelle(x[0][1]))):
            w.writerow([ref, noms.get(ref, ""), empl, v["compte"], -v["vendu"], v["transf"], v["stock"]])
    # Nouvel inventaire vide : le stock repart de zéro (l'ancien reste en base et exportable)
    db().execute("UPDATE inventaires SET actif = 0")
    db().execute("INSERT INTO inventaires (nom, debut, actif) VALUES (?, ?, 1)",
                 (f"Stock remis à zéro le {maintenant:%d/%m/%Y %H:%M}", maintenant.strftime("%Y-%m-%d %H:%M:%S")))
    db().execute("UPDATE recomptages SET statut = 'annule', fait = ? WHERE statut = 'ouvert'",
                 (maintenant.strftime("%Y-%m-%d %H:%M:%S"),))
    db().commit()
    return redirect(url_for("maintenance", ok="Stock remis à zéro ✓ — copie de l'ancien stock : "
                                              + os.path.basename(fichier)))


@app.post("/maintenance/ventes-zero")
def maintenance_ventes_zero():
    """Efface toutes les ventes de la caisse (après sauvegarde complète + copie CSV du journal)."""
    if not reglage("mdp_stock"):
        return redirect(url_for("maintenance", err="Définissez d'abord un mot de passe.") + "#remise-zero")
    if not mdp_correct(request.form.get("mdp") or ""):
        return redirect(url_for("maintenance", err="Mot de passe incorrect : les ventes n'ont pas été effacées.") + "#remise-zero")
    if not request.form.get("confirme"):
        return redirect(url_for("maintenance", err="Cochez la case de confirmation.") + "#remise-zero")
    try:
        sauvegarde = os.path.basename(creer_sauvegarde("avant-raz-ventes"))
    except Exception as e:
        return redirect(url_for("maintenance", err=f"Sauvegarde impossible ({e}) : rien n'a été effacé.") + "#remise-zero")
    maintenant = datetime.now()
    dossier = os.path.join(DONNEES, "archives")
    os.makedirs(dossier, exist_ok=True)
    fichier = os.path.join(dossier, f"ventes_avant_remise_a_zero_{maintenant:%Y%m%d_%H%M%S}.csv")
    with open(fichier, "w", encoding="utf-8-sig", newline="") as sortie:
        w = csv.writer(sortie, delimiter=";", lineterminator="\r\n")
        w.writerow(["ticket", "date", "paiement", "statut", "total_ticket", "reference", "article", "quantite",
                    "prix_unitaire_tvac", "total_tvac", "taux_tva"])
        for l in db().execute("SELECT v.id, v.date, v.paiement, v.statut, v.total, l.reference, l.nom, l.quantite, "
                              "l.prix_unitaire, l.total, l.taux_tva FROM ventes v LEFT JOIN ventes_lignes l ON l.vente = v.id "
                              "ORDER BY v.id, l.id"):
            w.writerow([l[0], l[1], MODES.get(l[2], l[2]), "annulée" if l[3] == "annulee" else "", nombre_csv(l[4]),
                        l[5] or "", l[6] or "", l[7] if l[7] is not None else "",
                        nombre_csv(l[8]) if l[8] is not None else "", nombre_csv(l[9]) if l[9] is not None else "",
                        f"{l[10]:g}" if l[10] is not None else ""])
    nb = db().execute("SELECT COUNT(*) FROM ventes").fetchone()[0]
    c = db()
    if request.form.get("stock"):
        c.execute("DELETE FROM mouvements WHERE type IN ('vente', 'annulation')")   # les pièces reviennent en stock
    else:
        c.execute("UPDATE mouvements SET vente = NULL WHERE type IN ('vente', 'annulation')")   # le stock ne bouge pas
    c.execute("DELETE FROM ventes_lignes")
    c.execute("DELETE FROM ventes")
    if request.form.get("numeros"):
        c.execute("DELETE FROM sqlite_sequence WHERE name IN ('ventes', 'ventes_lignes')")
    c.commit()
    return redirect(url_for("maintenance", ok=f"{nb} vente(s) effacée(s) ✓"
                            + (" — pièces remises en stock" if request.form.get("stock") else " — stock inchangé")
                            + f" — sauvegarde {sauvegarde}, journal copié dans {os.path.basename(fichier)}") + "#remise-zero")


@app.post("/maintenance/photos-site")
def maintenance_photos_site():
    try:
        site, page = lire_site(request.form.get("site"))
    except Exception as e:
        return redirect(url_for("maintenance", err=f"Impossible de lire le site ({e}). Le Raspberry a-t-il accès à Internet ?"))
    trouvees = photos_du_catalogue(page, site)
    if not trouvees:
        return redirect(url_for("maintenance", err=f"Aucune photo avec référence trouvée sur {site}."))
    ok, deja, inconnues, erreurs = charger_photos_site(trouvees, bool(request.form.get("remplacer")))
    message = (f"Photos du site : {ok} article(s) mis à jour ✓ — {len(trouvees)} photo(s) trouvée(s) sur le site, "
               f"{deja} article(s) avaient déjà une photo (gardée)")
    if inconnues:
        message += f", {len(inconnues)} référence(s) du site absentes des articles ({', '.join(inconnues[:8])}{' …' if len(inconnues) > 8 else ''})"
    if erreurs:
        message += f", échec pour : {', '.join(erreurs[:8])}"
    return redirect(url_for("maintenance", ok=message + "."))


def categorie_existante(nom):
    """Même catégorie déjà créée (sans tenir compte des majuscules ni des accents) ou nouvelle."""
    cle = normaliser_entete(nom)
    for c in liste_categories():
        if normaliser_entete(c) == cle:
            return c
    return nom


@app.post("/maintenance/articles-site")
def maintenance_articles_site():
    """Ajoute les articles du catalogue en ligne ; les fiches existantes ne sont complétées que là où elles sont vides
    (ou mises à jour depuis le site si la case est cochée)."""
    try:
        site, page = lire_site(request.form.get("site"))
    except Exception as e:
        return redirect(url_for("maintenance", err=f"Impossible de lire le site ({e}). Le Raspberry a-t-il accès à Internet ?"))
    produits = produits_du_catalogue(page, site)
    if not produits:
        return redirect(url_for("maintenance", err=f"Aucun article avec « Réf. » trouvé sur {site}."))
    ecraser = bool(request.form.get("ecraser"))
    maintenant_ms = int(time.time() * 1000)
    inv = inventaire_actif()
    crees, completes, inchanges = [], 0, 0
    for p in produits:
        cat = categorie_existante(p["categorie"]) if p["categorie"] else ""
        if cat:
            db().execute("INSERT OR IGNORE INTO categories (nom) VALUES (?)", (cat,))
        a = db().execute("SELECT * FROM articles WHERE reference = ? COLLATE NOCASE", (p["reference"],)).fetchone()
        site_val = {"nom": p["nom"], "categorie": cat, "par_carton": p["par_carton"]}
        if a is None:
            db().execute("INSERT INTO articles (reference, nom, categorie, par_carton, modifie) VALUES (?, ?, ?, ?, ?)",
                         (p["reference"], p["nom"], cat, p["par_carton"], maintenant_ms))
            crees.append(p["reference"])
            continue
        maj = {k: v for k, v in site_val.items() if v and (ecraser or not a[k]) and a[k] != v}
        if maj:
            db().execute(f"UPDATE articles SET {', '.join(k + ' = ?' for k in maj)}, modifie = ? WHERE reference = ?",
                         list(maj.values()) + [maintenant_ms, a["reference"]])
            if "categorie" in maj:
                db().execute("UPDATE saisies SET categorie = ? WHERE reference = ? AND inventaire = ?",
                             (maj["categorie"], a["reference"], inv["id"]))
            completes += 1
        else:
            inchanges += 1
    db().commit()
    message = (f"Catalogue du site : {len(produits)} article(s) lu(s) — {len(crees)} créé(s), "
               f"{completes} complété(s)/mis à jour, {inchanges} déjà à jour")
    if request.form.get("photos"):
        ok, _, _, erreurs = charger_photos_site({p["reference"]: p["photo"] for p in produits if p["photo"]}, False)
        message += f" ; {ok} photo(s) ajoutée(s)" + (f" (échec : {', '.join(erreurs[:5])})" if erreurs else "")
    doublons = getattr(produits_du_catalogue, "doublons", [])
    if doublons:
        message += f" ; référence(s) présente(s) plusieurs fois sur le site (seule la 1re est prise) : {', '.join(doublons[:8])}"
    sans_nom = [p["reference"] for p in produits if not p["nom"]]
    if sans_nom:
        message += f" ; nom non trouvé pour : {', '.join(sans_nom[:8])}"
    return redirect(url_for("maintenance", ok=message + "."))


@app.post("/maintenance/societe")
def maintenance_societe():
    for cle, _, _ in CHAMPS_SOCIETE:
        ecrire_reglage("societe_" + cle, (request.form.get(cle) or "").strip()[:300 if cle == "adresse" else 120])
    return redirect(url_for("maintenance", ok="Coordonnées de la société enregistrées ✓") + "#societe")


@app.post("/maintenance/tva")
def maintenance_tva():
    try:
        t = float(request.form.get("tva", "21").replace(",", "."))
        assert 0 <= t <= 100
    except (ValueError, AssertionError):
        return redirect(url_for("maintenance", err="Taux de TVA invalide.") + "#caisse")
    ecrire_reglage("tva_defaut", f"{t:g}")
    return redirect(url_for("maintenance", ok=f"Taux de TVA par défaut : {fmt_taux(t)} ✓") + "#caisse")


@app.post("/maintenance/caisse")
def maintenance_caisse():
    empl = (request.form.get("emplacement") or "").strip()[:60]
    ecrire_reglage("emplacement_caisse", empl)
    if empl:  # l'emplacement de la caisse est au magasin
        db().execute("INSERT OR IGNORE INTO emplacements (nom) VALUES (?)", (empl,))
        db().execute("UPDATE emplacements SET site = 'magasin' WHERE nom = ?", (empl,))
        db().commit()
    return redirect(url_for("maintenance", ok=f"Emplacement de la caisse : {empl or '(non défini)'} ✓"))


@app.get("/logo")
@app.get("/logo/magasin", endpoint="logo_magasin")
def logo():
    f = chemin_logo("logo_magasin" if request.path.endswith("/magasin") else "logo")
    if not f:
        return "Pas de logo", 404
    r = send_from_directory(DONNEES, os.path.basename(f), max_age=86400)
    r.headers["Content-Security-Policy"] = "script-src 'none'"  # un SVG ne peut pas exécuter de script
    return r


@app.post("/maintenance/logo")
def logo_envoyer():
    quel = request.form.get("quel") if request.form.get("quel") in LOGOS else "logo"
    fichier = request.files.get("logo")
    if fichier is None or not fichier.filename:
        return redirect(url_for("maintenance", err="Aucun fichier choisi."))
    ext = fichier.filename.rsplit(".", 1)[-1].lower() if "." in fichier.filename else ""
    if ext not in LOGO_FORMATS:
        return redirect(url_for("maintenance", err="Format non accepté (PNG, JPG, GIF, WebP ou SVG)."))
    donnees = fichier.read(LOGO_TAILLE_MAX + 1)
    if len(donnees) > LOGO_TAILLE_MAX:
        return redirect(url_for("maintenance", err="Fichier trop lourd (2 Mo maximum)."))
    signatures = {"png": [b"\x89PNG"], "jpg": [b"\xff\xd8"], "jpeg": [b"\xff\xd8"], "gif": [b"GIF8"],
                  "webp": [b"RIFF"]}
    if ext == "svg":
        valide = b"<svg" in donnees[:4096].lower()
    else:
        valide = any(donnees.startswith(s) for s in signatures[ext])
    if not valide:
        return redirect(url_for("maintenance", err="Ce fichier n'est pas une image valide."))
    for nom in os.listdir(DONNEES):  # un seul fichier par logo
        if nom.rpartition(".")[0] == quel:
            os.remove(os.path.join(DONNEES, nom))
    with open(os.path.join(DONNEES, f"{quel}.{ext}"), "wb") as f:
        f.write(donnees)
    return redirect(url_for("maintenance", ok=f"{LOGOS[quel].capitalize()} enregistré ✓") + "#societe")


@app.post("/maintenance/logo/supprimer")
def logo_supprimer():
    quel = request.form.get("quel") if request.form.get("quel") in LOGOS else "logo"
    f = chemin_logo(quel)
    if f:
        os.remove(f)
    return redirect(url_for("maintenance", ok=f"{LOGOS[quel].capitalize()} retiré ✓") + "#societe")


@app.post("/maintenance/magasin")
def maintenance_magasin():
    for cle, _, _ in CHAMPS_MAGASIN:
        ecrire_reglage("magasin_" + cle, (request.form.get(cle) or "").strip()[:300 if cle in ("adresse", "horaires") else 120])
    return redirect(url_for("maintenance", ok="Informations du magasin enregistrées ✓") + "#societe")


COLONNES_ARTICLES = ["reference", "nom", "categorie", "prix", "prix_vente", "par_carton", "cartons_par_gros",
                     "emplacement", "code_barre", "stock_min", "par_palette", "taux_tva"]
SYNONYMES = {
    "reference": "reference", "ref": "reference", "code": "reference", "article": "reference",
    "nom": "nom", "designation": "nom", "libelle": "nom", "description": "nom",
    "categorie": "categorie", "famille": "categorie",
    "prix": "prix", "prix_unitaire": "prix", "prix_piece": "prix", "prix_par_piece": "prix",
    "prix_achat": "prix", "pa": "prix", "pa_db": "prix",
    "prix_vente": "prix_vente", "prix_de_vente": "prix_vente", "pv": "prix_vente", "prix_public": "prix_vente",
    "par_carton": "par_carton", "pieces_par_carton": "par_carton", "conditionnement": "par_carton",
    "cartons_par_gros": "cartons_par_gros", "cartons_par_gros_carton": "cartons_par_gros",
    "emplacement": "emplacement", "emplacement_habituel": "emplacement",
    "code_barre": "code_barre", "code_barres": "code_barre", "codebarre": "code_barre", "ean": "code_barre",
    "ean13": "code_barre", "ean_13": "code_barre", "gencod": "code_barre", "barcode": "code_barre",
    "stock_min": "stock_min", "stock_minimum": "stock_min", "minimum": "stock_min", "stock_mini": "stock_min",
    "seuil": "stock_min", "seuil_alerte": "stock_min",
    "par_palette": "par_palette", "palette": "par_palette", "colis_par_palette": "par_palette",
    "cartons_par_palette": "par_palette",
    "taux_tva": "taux_tva", "tva": "taux_tva", "taux_de_tva": "taux_tva", "vat": "taux_tva", "tva_%": "taux_tva",
}


def normaliser_entete(t):
    t = unicodedata.normalize("NFKD", t.strip().lower()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_")


@app.get("/maintenance/articles.csv")
def exporter_articles():
    sortie = io.StringIO()
    w = csv.writer(sortie, delimiter=";", lineterminator="\r\n")
    w.writerow(COLONNES_ARTICLES)
    for a in db().execute("SELECT * FROM articles ORDER BY categorie = '', categorie, reference"):
        w.writerow([a["reference"], a["nom"], a["categorie"], nombre_csv(a["prix"]) if a["prix"] else "",
                    nombre_csv(a["prix_vente"]) if a["prix_vente"] else "", a["par_carton"] or "", a["cartons_par_gros"] or "",
                    a["emplacement"], a["code_barre"], a["stock_min"] or "", a["par_palette"] or "",
                    f"{a['taux_tva']:g}".replace(".", ",") if a["taux_tva"] is not None else ""])
    return Response("\ufeff" + sortie.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="articles_{datetime.now():%Y%m%d}.csv"'})


@app.post("/maintenance/import")
def importer_articles():
    fichier = request.files.get("fichier")
    if fichier is None or not fichier.filename:
        return redirect(url_for("maintenance", err="Aucun fichier choisi."))
    brut = fichier.read(5 * 1024 * 1024 + 1)
    if len(brut) > 5 * 1024 * 1024:
        return redirect(url_for("maintenance", err="Fichier trop lourd (5 Mo maximum)."))
    try:
        texte = brut.decode("utf-8-sig")
    except UnicodeDecodeError:
        texte = brut.decode("cp1252", errors="replace")  # CSV enregistré par un ancien Excel
    lignes = texte.splitlines()
    if not lignes:
        return redirect(url_for("maintenance", err="Fichier vide."))
    sep = ";" if ";" in lignes[0] else ("\t" if "\t" in lignes[0] else ",")
    lecteur = csv.reader(lignes, delimiter=sep)
    entetes = [SYNONYMES.get(normaliser_entete(h)) for h in next(lecteur)]
    if "reference" not in entetes:
        return redirect(url_for("maintenance", err="Colonne « reference » introuvable dans la première ligne."))
    inv = inventaire_actif()
    maintenant_ms = int(time.time() * 1000)
    crees = modifies = inchanges = 0
    erreurs = []
    for num, ligne in enumerate(lecteur, start=2):
        v = {}
        for i, cle in enumerate(entetes):
            if cle and i < len(ligne) and ligne[i].strip():
                v[cle] = ligne[i].strip()
        ref = v.pop("reference", "")[:60]
        if not ref:
            continue
        try:
            for cle in ("prix", "prix_vente"):
                if cle in v:
                    v[cle] = round(float(v[cle].replace("€", "").replace(" ", "").replace(",", ".")), 4)
                    if v[cle] < 0:
                        raise ValueError
            for cle in ("par_carton", "cartons_par_gros", "stock_min", "par_palette"):
                if cle in v:
                    chiffres = re.match(r"\d+", v[cle])  # « 20Pcs » -> 20
                    if not chiffres:
                        raise ValueError
                    v[cle] = int(chiffres.group())
            if "taux_tva" in v:  # « 21 », « 21% », « 6,0 »
                v["taux_tva"] = float(v["taux_tva"].replace("%", "").replace(",", ".").strip())
                if not 0 <= v["taux_tva"] <= 100:
                    raise ValueError
        except ValueError:
            erreurs.append(f"ligne {num} ({ref})")
            continue
        for cle in ("nom", "categorie", "emplacement"):
            if cle in v:
                v[cle] = v[cle][:120 if cle == "nom" else 60]
        if "code_barre" in v:
            v["code_barre"] = re.sub(r"\s+", "", v["code_barre"])
            autre = db().execute("SELECT reference FROM articles WHERE code_barre = ? AND reference != ?",
                                 (v["code_barre"], ref)).fetchone()
            if not CODE_VALIDE.fullmatch(v["code_barre"]) or autre:
                erreurs.append(f"ligne {num} ({ref} : code-barres {'déjà utilisé par ' + autre[0] if autre else 'invalide'})")
                del v["code_barre"]
        a = db().execute("SELECT * FROM articles WHERE reference = ?", (ref,)).fetchone()
        if a is None:
            fiche = {"reference": ref, **v, "modifie": maintenant_ms}
            db().execute(f"INSERT INTO articles ({', '.join(fiche)}) VALUES ({', '.join('?' * len(fiche))})",
                         list(fiche.values()))
            crees += 1
        elif any(a[k] != val for k, val in v.items()):
            db().execute(f"UPDATE articles SET {', '.join(k + ' = ?' for k in v)}, modifie = ? WHERE reference = ?",
                         list(v.values()) + [maintenant_ms, ref])
            modifies += 1
        else:
            inchanges += 1
            continue
        if v.get("categorie"):
            db().execute("INSERT OR IGNORE INTO categories (nom) VALUES (?)", (v["categorie"],))
        # Catégorie / prix : reportés sur les saisies de l'inventaire en cours
        maj = {k: v[k] for k in ("categorie", "prix") if k in v}
        if maj:
            db().execute(f"UPDATE saisies SET {', '.join(k + ' = ?' for k in maj)} WHERE reference = ? AND inventaire = ?",
                         list(maj.values()) + [ref, inv["id"]])
    db().commit()
    message = f"Import terminé ✓ — {crees} article(s) créé(s), {modifies} modifié(s), {inchanges} inchangé(s)."
    if erreurs:
        message += f" Lignes à vérifier : {', '.join(erreurs[:10])}" + \
                   (" …" if len(erreurs) > 10 else "")
    return redirect(url_for("maintenance", ok=message))


# ---------------------------------------------------------------- mise à jour depuis GitHub

_maj = {"verifie": 0.0, "retard": 0, "erreur": None, "en_cours": False}
VERIFIER_TOUTES_LES = 15 * 60  # secondes


def git(*args, timeout=60):
    return subprocess.run(["git", "-C", DEPOT, *args], capture_output=True, text=True, timeout=timeout)


def depot_git():
    return os.path.isdir(os.path.join(DEPOT, ".git"))


def version_installee():
    if not depot_git():
        return "inconnue (pas installé avec git clone)"
    r = git("log", "-1", "--format=%h — %cd — %s", "--date=format:%d/%m/%Y %H:%M")
    return r.stdout.strip() or "inconnue"


def verifier_maj():
    """git fetch puis compte les modifications disponibles (appelé en arrière-plan)."""
    if _maj["en_cours"] or not depot_git():
        return
    _maj["en_cours"] = True
    try:
        f = git("fetch", "--quiet", "origin")
        if f.returncode != 0:
            _maj["erreur"] = f.stderr.strip() or "git fetch a échoué (pas d'Internet ?)"
        else:
            r = git("rev-list", "--count", "HEAD..@{u}")
            _maj["retard"] = int(r.stdout.strip() or 0) if r.returncode == 0 else 0
            _maj["erreur"] = None if r.returncode == 0 else r.stderr.strip()
    except Exception as e:  # git absent, délai dépassé…
        _maj["erreur"] = str(e)
    finally:
        _maj["verifie"] = time.time()
        _maj["en_cours"] = False


def etat_maj():
    """Etat connu ; relance une vérification en arrière-plan si la dernière date de plus de 15 min."""
    if time.time() - _maj["verifie"] > VERIFIER_TOUTES_LES and not _maj["en_cours"]:
        threading.Thread(target=verifier_maj, daemon=True).start()
    return _maj


def redemarrer(delai=1.5):
    """Relance ce même programme (fonctionne qu'il tourne en service systemd ou à la main)."""
    def _relance():
        time.sleep(delai)
        # Ferme le port d'écoute et les fichiers ouverts, sinon le nouveau serveur ne peut pas reprendre le port
        try:
            maxfd = os.sysconf("SC_OPEN_MAX")
        except (ValueError, OSError):
            maxfd = 4096
        os.closerange(3, maxfd)
        os.execv(sys.executable, [sys.executable] + sys.argv)
    threading.Thread(target=_relance, daemon=True).start()


PAGE_MAJ = """
 {% if message %}<div class="{{ 'erreur' if echec else 'ok' }}">{{ message }}</div>{% endif %}
 {% if sortie %}<pre>{{ sortie }}</pre>{% endif %}
 {% if redemarrage %}<p>Le serveur redémarre… cette page se recharge toute seule.</p>
  <script>setTimeout(function(){ location.href = "/maj"; }, 6000);</script>
 {% else %}
 <p><b>Version installée :</b> {{ version }}</p>
 {% if not git_ok %}<div class="erreur">Ce serveur n'a pas été installé avec <code>git clone</code> :
  la mise à jour automatique n'est pas possible.</div>
 {% elif maj.erreur %}<div class="erreur">Vérification impossible : {{ maj.erreur }}</div>
 {% elif maj.retard %}<div class="bandeau" style="border:1px solid #E0C36A;border-radius:6px;margin-bottom:12px">
  🔄 {{ maj.retard }} modification(s) disponible(s) sur GitHub.</div>
  <form method="post" action="{{ url_for('installer_maj') }}"
        onsubmit="this.querySelector('button').disabled=true; this.querySelector('button').innerText='Installation…';">
   <button class="gros">Mettre à jour maintenant</button></form>
 {% elif maj.verifie %}<div class="ok">✓ Le serveur est à jour.</div>{% else %}<p>Vérification en cours…</p>{% endif %}
 <form method="post" action="{{ url_for('verifier_maintenant') }}"><button class="gros" style="background:#fff;color:#1F5FAD;border:1px solid #1F5FAD">
  Vérifier maintenant</button></form>
 <p class="nom">Les données (inventaire.db) et les photos ne sont jamais touchées par une mise à jour.
  L'appli du téléphone, elle, se met à jour via Obtainium.</p>
 {% endif %}
</main></body></html>"""


@app.get("/maj")
def page_maj():
    return render_template_string(
        entete("Mise à jour du serveur", "maj") + PAGE_MAJ,
        version=version_installee(), git_ok=depot_git(), maj=etat_maj(),
        message=None, sortie=None, echec=False, redemarrage=False,
    )


@app.post("/maj/verifier")
def verifier_maintenant():
    verifier_maj()
    return redirect(url_for("page_maj"))


@app.post("/maj/installer")
def installer_maj():
    def page(**kw):
        return render_template_string(
            entete("Mise à jour du serveur", "maj") + PAGE_MAJ,
            version=version_installee(), git_ok=depot_git(), maj=_maj, **kw)
    if not depot_git():
        return page(message="Pas de dépôt git.", sortie=None, echec=True, redemarrage=False)
    try:
        r = git("pull", "--ff-only", timeout=120)
    except Exception as e:
        return page(message="La mise à jour a échoué.", sortie=str(e), echec=True, redemarrage=False)
    sortie = (r.stdout + r.stderr).strip()
    if r.returncode != 0:
        return page(message="La mise à jour a échoué (rien n'a été modifié).", sortie=sortie, echec=True,
                    redemarrage=False)
    _maj.update(retard=0, verifie=time.time(), erreur=None)
    redemarrer()
    return page(message="Mise à jour installée ✓", sortie=sortie, echec=False, redemarrage=True)


initialiser()
threading.Thread(target=sauvegarde_quotidienne, daemon=True).start()

if __name__ == "__main__":
    # « :: » = IPv6 ET IPv4 : le nom du Raspberry (inventaire.local, ou le nom donné par le routeur) renvoie souvent
    # une adresse IPv6 ; en écoutant seulement en IPv4, la connexion par le nom était refusée alors que l'IP marchait.
    try:
        import socket
        socket.socket(socket.AF_INET6).close()
        hote = "::"
    except OSError:  # pas d'IPv6 sur ce système
        hote = "0.0.0.0"
    app.run(host=hote, port=PORT)
