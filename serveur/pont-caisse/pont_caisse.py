#!/usr/bin/env python3
"""Pont d'impression du poste de caisse (Cliteur – inventaire / caisse).

Petit programme à faire tourner SUR LE PC DE CAISSE (celui où sont branchés l'imprimante tickets
et le tiroir-caisse). La page de caisse (navigateur) lui envoie le ticket déjà mis en forme
(commandes ESC/POS) et l'ordre d'ouvrir le tiroir ; il les transmet au périphérique.

 * n'écoute que sur 127.0.0.1 (le PC lui-même) — rien n'est ouvert sur le réseau ;
 * aucune dépendance obligatoire (Python 3 seul) ; sous Windows, « pywin32 » permet d'imprimer
   sur une imprimante installée par son nom, « pyserial » est facultatif ;
 * destinations acceptées :
     /dev/usb/lp0, /dev/lp0          imprimante USB / parallèle (Linux)
     /dev/ttyUSB0, /dev/ttyACM0, /dev/ttyS0, /dev/serial/by-id/…   port série (Linux)
     COM3                            port série (Windows)
     tcp:192.168.1.50:9100           imprimante réseau
     win:EPSON TM-T20II              imprimante Windows (par son nom, impression brute)

Lancement :  python3 pont_caisse.py            (port 8765)
             python3 pont_caisse.py --port 8766
"""
import base64
import glob
import json
import os
import re
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0"
CIBLE_VALIDE = re.compile(
    r"^(/dev/(usb/lp\d+|lp\d+|ttyUSB\d+|ttyACM\d+|ttyS\d+|serial/by-id/[\w.:+@-]+)"
    r"|COM\d{1,3}|tcp:[\w.-]+:\d{1,5}|win:[^\x00-\x1f]{1,120})$")
TAILLE_MAX = 2 * 1024 * 1024


def ecrire_serie_linux(chemin, donnees, vitesse=9600):
    import termios
    fd = os.open(chemin, os.O_RDWR | os.O_NOCTTY)
    try:
        try:
            attrs = termios.tcgetattr(fd)
            v = getattr(termios, f"B{vitesse}", termios.B9600)
            attrs[0] = 0                                   # iflag : brut
            attrs[1] = 0                                   # oflag : brut
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] = 0                                   # lflag : brut
            attrs[4] = attrs[5] = v
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except termios.error:
            pass
        os.write(fd, donnees)
        try:
            termios.tcdrain(fd)
        except termios.error:
            pass
    finally:
        os.close(fd)


def envoyer(cible, donnees, vitesse=9600):
    if not CIBLE_VALIDE.match(cible or ""):
        raise ValueError(f"destination non acceptée : {cible!r}")
    if cible.startswith("tcp:"):
        _, hote, port = cible.split(":")
        with socket.create_connection((hote, int(port)), timeout=6) as s:
            s.sendall(donnees)
        return
    if cible.startswith("win:"):
        import win32print  # pywin32
        h = win32print.OpenPrinter(cible[4:])
        try:
            win32print.StartDocPrinter(h, 1, ("Ticket", None, "RAW"))
            win32print.StartPagePrinter(h)
            win32print.WritePrinter(h, donnees)
            win32print.EndPagePrinter(h)
            win32print.EndDocPrinter(h)
        finally:
            win32print.ClosePrinter(h)
        return
    if cible.upper().startswith("COM"):
        try:
            import serial  # pyserial (facultatif)
            with serial.Serial(cible, vitesse, timeout=3) as p:
                p.write(donnees)
                p.flush()
        except ImportError:
            with open(r"\\.\%s" % cible, "wb", buffering=0) as f:
                f.write(donnees)
        return
    if re.match(r"^/dev/(tty|serial/)", cible):
        ecrire_serie_linux(cible, donnees, vitesse)
        return
    with open(cible, "wb", buffering=0) as f:     # /dev/usb/lp0 …
        f.write(donnees)


def peripheriques():
    """Périphériques trouvés sur ce PC (aide au réglage dans Maintenance)."""
    trouves = []
    if os.name == "nt":
        try:
            import win32print
            for p in win32print.EnumPrinters(win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS):
                trouves.append({"cible": "win:" + p[2], "type": "imprimante Windows"})
        except Exception:
            pass
        try:
            import serial.tools.list_ports
            for p in serial.tools.list_ports.comports():
                trouves.append({"cible": p.device, "type": f"port série — {p.description}"})
        except Exception:
            for i in range(1, 21):
                try:
                    with open(r"\\.\COM%d" % i, "rb"):
                        trouves.append({"cible": f"COM{i}", "type": "port série"})
                except OSError:
                    pass
    else:
        for motif, genre in (("/dev/usb/lp*", "imprimante USB"), ("/dev/lp[0-9]*", "imprimante parallèle"),
                             ("/dev/ttyUSB*", "port série USB (module tiroir, imprimante série…)"),
                             ("/dev/ttyACM*", "port série USB (ACM)"), ("/dev/serial/by-id/*", "port série (nom fixe)")):
            for c in sorted(glob.glob(motif)):
                info = genre
                if not os.access(c, os.W_OK):
                    info += " — ⚠ pas le droit d'écrire (groupe lp / dialout ?)"
                trouves.append({"cible": c, "type": info})
    return trouves


class Pont(BaseHTTPRequestHandler):
    server_version = "PontCaisse/" + VERSION

    def entetes_cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")   # Chrome : page du réseau -> 127.0.0.1

    def repondre(self, code, obj):
        corps = json.dumps(obj).encode()
        self.send_response(code)
        self.entetes_cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(corps)))
        self.end_headers()
        self.wfile.write(corps)

    def do_OPTIONS(self):
        self.send_response(204)
        self.entetes_cors()
        self.end_headers()

    def do_GET(self):
        if self.path.startswith("/etat"):
            self.repondre(200, {"ok": True, "version": VERSION, "systeme": sys.platform})
        elif self.path.startswith("/peripheriques"):
            self.repondre(200, {"ok": True, "peripheriques": peripheriques()})
        else:
            self.repondre(404, {"ok": False, "erreur": "inconnu"})

    def do_POST(self):
        if self.path not in ("/imprimer", "/tiroir"):
            self.repondre(404, {"ok": False, "erreur": "inconnu"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > TAILLE_MAX:
                raise ValueError("envoi trop gros")
            d = json.loads(self.rfile.read(n) or b"{}")
            donnees = base64.b64decode(d.get("data") or "")
            if not donnees:
                raise ValueError("rien à envoyer")
            envoyer(str(d.get("cible") or ""), donnees, int(d.get("vitesse") or 9600))
            self.repondre(200, {"ok": True})
        except Exception as e:  # message clair renvoyé à la caisse
            self.repondre(200, {"ok": False, "erreur": f"{type(e).__name__} : {e}"})

    def log_message(self, fmt, *args):
        sys.stderr.write("pont-caisse: " + (fmt % args) + "\n")


def main():
    port = 8765
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    print(f"Pont d'impression de la caisse : http://127.0.0.1:{port} (Ctrl+C pour arrêter)")
    ThreadingHTTPServer(("127.0.0.1", port), Pont).serve_forever()


if __name__ == "__main__":
    main()
