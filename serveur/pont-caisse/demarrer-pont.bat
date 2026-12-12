@echo off
rem Pont d impression de la caisse (Windows). Placer ce fichier a cote de pont_caisse.py,
rem puis un raccourci vers ce fichier dans le dossier de demarrage (Win+R : shell:startup).
cd /d "%~dp0"
start "" pythonw pont_caisse.py
