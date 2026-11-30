# Serveur d'inventaire sur Raspberry Pi

Reçoit les saisies de l'appli Inventaire par le Wi-Fi local, affiche les totaux en direct
et exporte les CSV pour Excel.

## Installation (une seule fois)

```bash
sudo apt update && sudo apt install -y git python3-flask
cd ~
git clone https://github.com/on4xav/inventaire.git
cd inventaire/serveur
python3 serveur_inventaire.py        # test : Ctrl+C pour arrêter
```

Depuis un PC du même réseau : `http://<ip-du-pi>:5000` (l'IP s'obtient avec `hostname -I`).

### Démarrage automatique

Si votre utilisateur n'est pas `pi`, corrigez `User=` et les chemins dans `inventaire.service`, puis :

```bash
sudo cp inventaire.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now inventaire
sudo systemctl status inventaire     # doit afficher "active (running)"
```

## Mise à jour

```bash
cd ~/inventaire && git pull && sudo systemctl restart inventaire
```

La base `inventaire.db` n'est pas dans git : elle n'est jamais écrasée par une mise à jour.

## Sur le téléphone

Bouton ⚙ de l'appli → adresse `http://<ip-du-pi>:5000` + un nom pour le téléphone.
La ligne sous le compteur indique « ✓ tout est envoyé » ou le nombre de saisies en attente.
Toucher cette ligne force un envoi immédiat. Sans réseau, les saisies restent sur le téléphone
et partent automatiquement dès que le Pi est de nouveau joignable (essai toutes les 30 s).

Conseil : donnez au Pi une IP fixe (réservation DHCP dans la box) pour ne pas devoir
changer l'adresse dans l'appli.
