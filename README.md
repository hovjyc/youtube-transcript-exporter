# Exporter les transcriptions YouTube

Le script `youtube_transcripts.py` télécharge les sous-titres d’une vidéo, d’une chaîne ou d’une playlist. Il privilégie les pistes françaises fournies ou générées à partir de l’audio français, puis les pistes dans une autre langue d’origine. La console et le Markdown indiquent la langue de la piste choisie.

## Installation Windows

Installez Python 3.11 ou plus récent depuis [python.org](https://www.python.org/downloads/windows/) en activant **Add python.exe to PATH**, puis ouvrez PowerShell dans ce dossier :

```powershell
python -m pip install -r requirements.txt
```

## Utilisation

Après l’installation, double-cliquez sur `youtube_transcripts.py` pour ouvrir l’interface graphique Windows. Vous pouvez y saisir l’URL, choisir le dossier d’export, régler le nombre de vidéos, l’ordre et les dates. Le panneau **Console de progression** affiche les filtres appliqués, le nombre de vidéos retenues et l’avancement du téléchargement. **Vider la console** efface son affichage; **Arrêter** interrompt le processus en conservant les sous-titres déjà récupérés. La pause de récupération est fixée à une seconde.

L’interface utilise Tkinter, inclus avec la plupart des installations Windows de Python. Si le double-clic ouvre un éditeur de texte, choisissez Python comme application associée aux fichiers `.py`. Le mode ligne de commande ci-dessous reste disponible.

```powershell
python .\youtube_transcripts.py "https://www.youtube.com/@chaine" -o .\export
python .\youtube_transcripts.py "https://www.youtube.com/watch?v=VIDEO_ID" -o .\export_video
```

## Choisir les vidéos

Les options de nombre et de date peuvent être combinées. Le tri dans le Markdown reste chronologique, du plus ancien au plus récent.

```powershell
# Les 100 vidéos les plus récentes
python .\youtube_transcripts.py "URL_DE_CHAINE" -o .\export --limit 100 --order newest

# Les 100 vidéos les plus anciennes
python .\youtube_transcripts.py "URL_DE_CHAINE" -o .\export --limit 100 --order oldest

# Du 1er janvier au 31 décembre 2024 inclus
python .\youtube_transcripts.py "URL_DE_CHAINE" -o .\export --from-date 2024-01-01 --to-date 2024-12-31

# Depuis le 1er janvier 2024 inclus, jusqu'à la vidéo la plus récente
python .\youtube_transcripts.py "URL_DE_CHAINE" -o .\export --date 2024-01-01

# Les plus récentes 100 vidéos depuis le 1er janvier 2024
python .\youtube_transcripts.py "URL_DE_CHAINE" -o .\export --date 2024-01-01 --limit 100
```

Les dates acceptent les formats `JJ/MM/AAAA` et `AAAA-MM-JJ`. `--date DATE` est un raccourci pour une date de début incluse sans date de fin. Avec `--from-date` seul, le résultat commence à cette date; avec `--to-date` seul, il s'arrête à cette date. Pour les URL de chaîne, l’onglet Vidéos est parcouru du plus récent au plus ancien et le contrôle des dates s’arrête dès qu’il passe avant la date de début.

Pour Thami Kabbaj :

```powershell
python .\youtube_transcripts.py "https://www.youtube.com/channel/UCUfXGbq1NnA-DogpIFQpWtw" -o .\export_thami_kabbaj
```

Les exports se trouvent dans `transcriptions_001.md`, etc. La limite par défaut est 950 000 tokens estimés afin de rester sous le seuil d'un million. `transcriptions_manquantes.md` répertorie les vidéos sans sous-titres accessibles. `downloaded.txt`, les fichiers `.vtt` et `videos.json` permettent de reprendre une exécution interrompue en relançant la même commande avec le même dossier.

Pour régénérer le Markdown à partir des sous-titres déjà téléchargés, sans requête réseau :

```powershell
python .\youtube_transcripts.py "https://www.youtube.com/channel/UCUfXGbq1NnA-DogpIFQpWtw/videos" -o .\outputs\thami_kabbaj --build-only
```

En ligne de commande, `--pause` permet de changer le délai (une seconde par défaut). En cas de restriction liée au compte ou à l'âge, vous pouvez toujours fournir un fichier `cookies.txt` avec `--cookies .\cookies.txt`; ces réglages avancés ne sont pas exposés dans l’interface graphique. Le script n'essaie pas de contourner les restrictions d'accès et n'utilise ni API d'IA, ni base de données, ni serveur MCP.

Si YouTube répond **HTTP 429**, la récupération s’interrompt et les fichiers déjà récupérés restent disponibles. Réessayez plus tard avec le même dossier pour reprendre.

Les répétitions exactes et les chevauchements de mots des sous-titres à défilement sont retirés; aucun résumé n'est produit. Les horodatages indiquent le début de chaque segment. Le comptage de tokens est une estimation prudente, sans service externe.
