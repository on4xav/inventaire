#!/bin/bash
# Installation complète du serveur d'inventaire sur un Raspberry Pi vierge (Raspberry Pi OS).
# A lancer avec l'utilisateur normal (pas root) :
#   curl -sSL https://raw.githubusercontent.com/on4xav/inventaire/main/serveur/installer.sh | bash
set -e

DEPOT_URL="https://github.com/on4xav/inventaire.git"
DOSSIER="$HOME/inventaire"
UTILISATEUR="$(id -un)"

if [ "$(id -u)" = "0" ]; then
  echo "Lancez ce script avec votre utilisateur normal (sans sudo) : il demandera le mot de passe quand il faut."
  exit 1
fi

echo "== 1/5 Logiciels nécessaires"
sudo apt-get update -qq
sudo apt-get install -y -qq git python3-flask avahi-daemon sqlite3 python3-pil

echo "== 2/5 Programme (GitHub)"
if [ -d "$DOSSIER/.git" ]; then
  git -C "$DOSSIER" pull --ff-only
else
  git clone "$DEPOT_URL" "$DOSSIER"
fi

echo "== 3/5 Démarrage automatique (service inventaire)"
sudo tee /etc/systemd/system/inventaire.service > /dev/null <<EOF
[Unit]
Description=Serveur d'inventaire (Flask)
After=network-online.target
Wants=network-online.target

[Service]
User=$UTILISATEUR
WorkingDirectory=$DOSSIER/serveur
ExecStart=/usr/bin/python3 $DOSSIER/serveur/serveur_inventaire.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now inventaire
sudo systemctl restart inventaire

echo "== 4/5 Annonce sur le Wi-Fi (l'appli trouve le Raspberry toute seule)"
sudo cp "$DOSSIER/serveur/inventaire-avahi.service" /etc/avahi/services/inventaire.service
sudo systemctl enable --now avahi-daemon >/dev/null 2>&1 || true

echo "== 5/5 Vérification"
sleep 3
if systemctl is-active --quiet inventaire; then
  IP="$(hostname -I | awk '{print $1}')"
  echo
  echo "✔ Installation terminée."
  echo "  Ouvrez dans un navigateur du même réseau :"
  echo "    http://$(hostname).local:5000"
  echo "    ou http://$IP:5000"
else
  echo "✖ Le service ne démarre pas. Détail :"
  sudo journalctl -u inventaire -n 30 --no-pager
  exit 1
fi
