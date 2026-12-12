#!/bin/bash
# Installe le pont d'impression sur le PC de caisse (Linux : Ubuntu, Debian, Raspberry Pi OS…).
# Le serveur remplace __SERVEUR__ par sa propre adresse quand on télécharge ce script depuis la page Maintenance.
set -e
SERVEUR="__SERVEUR__"
DEST="$HOME/.local/share/pont-caisse"
U="$(id -un)"
command -v python3 >/dev/null || { echo "Python 3 est nécessaire : sudo apt install python3"; exit 1; }
mkdir -p "$DEST"
curl -fsSL "$SERVEUR/pont-caisse/pont_caisse.py" -o "$DEST/pont_caisse.py"
echo "→ Droits sur l'imprimante (groupe lp) et les ports série (groupe dialout) pour $U"
sudo usermod -aG lp,dialout "$U"
sudo tee /etc/systemd/system/pont-caisse.service >/dev/null <<UNIT
[Unit]
Description=Pont d'impression de la caisse (imprimante tickets + tiroir)
After=network.target

[Service]
User=$U
SupplementaryGroups=lp dialout
ExecStart=/usr/bin/python3 $DEST/pont_caisse.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now pont-caisse
sleep 1
if curl -fs http://127.0.0.1:8765/etat >/dev/null; then
  echo "✔ Pont d'impression installé et démarré (il redémarre tout seul avec le PC)."
  echo "  Périphériques trouvés :"
  curl -fs http://127.0.0.1:8765/peripheriques | python3 -c 'import json,sys; [print("   ", p["cible"], "—", p["type"]) for p in json.load(sys.stdin)["peripheriques"]] or print("    aucun (imprimante branchée et allumée ?)")'
else
  echo "✖ Le pont ne répond pas : sudo journalctl -u pont-caisse -n 30"
fi
