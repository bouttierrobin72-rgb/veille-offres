# Veille offres d'emploi

Cet outil consulte **toutes les 5 minutes** les sites carrières des labos et des instituts (CEA, Pasteur, Curie, Gustave Roussy, Inserm, ICM), garde les offres dont le titre correspond à tes mots clés et t'envoie une notification sur ton téléphone pour chaque offre **nouvelle**. Il tourne sur GitHub, ton ordinateur peut rester éteint.

## Comment il juge le niveau

Chaque nouvelle offre est ouverte et sa description lue pour trouver l'expérience exigée (« 3+ years of experience », « 2 à 4 ans d'expérience », « jeune diplômé accepté »…) :

| Ce que dit l'offre | Ce que tu reçois |
|---|---|
| VIE | 🚨 alerte urgente (sonnerie forte, passe en tête) |
| 0 à 2 ans d'expérience, débutant accepté | 🚨 alerte urgente |
| 3 ou 4 ans, ou rien de précisé | notification normale |
| 5 ans ou plus | rien, l'offre est écartée |

Quand l'expérience n'est pas précisée, un titre contenant junior, analyst, associate, graduate, stage… déclenche aussi l'alerte urgente. Tous ces seuils se règlent dans `config.yaml` (`niveau`, `priorite`). Pour ne recevoir que les alertes junior et VIE, mets `seulement_prioritaires: true`.

**Sponsoring de visa :** si une offre hors Union européenne et hors Suisse indique qu'elle ne sponsorise pas de visa (« unable to sponsor », « without sponsorship », « right to work in the UK »…), elle est écartée. Les VIE sont toujours gardés. Quand une offre précise qu'elle sponsorise, la notification l'indique.

## CV ATS sur mesure

Pour chaque nouvelle offre junior ou VIE, Claude rédige un CV d'une page adapté à l'offre, dans sa langue (français ou anglais), au format Word lisible par les ATS. Le CV arrive en pièce jointe du mail d'alerte, avec la liste des mots clés de l'offre absents de ton CV (à ajouter seulement s'ils sont vrais). Rien n'est inventé : le CV est construit uniquement à partir de ton CV de référence.

Il faut pour cela les secrets `ANTHROPIC_API_KEY`, `CV_BASE` (contenu de `cv_base.md`) et l'envoi de mail (`SMTP_USER`, `SMTP_PASSWORD`). Coût indicatif : quelques centimes par CV.

⚠️ Ne dépose jamais `cv_base.md` dans le dépôt (surtout s'il est public) : il contient ton téléphone et ton mail. Colle son contenu uniquement dans le secret `CV_BASE`. Les CV générés ne sont jamais enregistrés dans le dépôt.

## Évaluation par Claude

Option plus fine : ajoute le secret `ANTHROPIC_API_KEY` (clé API Claude, console.anthropic.com). Claude lit alors chaque nouvelle offre et juge le niveau lui même, avec une phrase d'explication dans la notification. Coût de l'ordre de quelques centimes par mois. Sans clé, l'outil applique ses propres règles de lecture.

## Sources surveillées (45)

**Pharmas et biotechs :** AstraZeneca, Pfizer, GSK, Bristol Myers Squibb, Johnson & Johnson, Moderna (sites Workday, souvent bloqués depuis GitHub), Lilly, Novartis, Sanofi, Takeda, Ipsen, AbbVie, Angelini Pharma, Servier, Novo Nordisk, Roche, UCB, Merck KGaA, Abbott, Sobi, Galapagos, Debiopharm, Chiesi, Grünenthal, Recordati, Idorsia, Almirall, LEO Pharma, BioNTech, STADA, Ascendis Pharma, Evotec, Guerbet.

**Conseil :** Alcimed.

**Instituts et secteur public :** CEA, Institut Pasteur, Institut Curie, Inserm, CNRS, AP HP, et une recherche large sur Choisir le service public (valorisation, transfert de technologie, partenariats).

**Recherches générales :** Adzuna et France Travail (avec leurs clés), Business France pour les VIE et VIA du secteur santé (source à l'essai).

**Désactivées ou non lisibles :** Pierre Fabre (passé sur Workday), Lundbeck et bioMérieux (refusent les robots), argenx, Gustave Roussy, Institut du Cerveau, Boehringer Ingelheim, Bayer, Menarini, Genmab, Zealand Pharma. Pour celles ci, utiliser des alertes LinkedIn, Indeed ou Welcome to the Jungle.

## Mise en place (environ 15 minutes, à faire depuis un ordinateur)

**1. Notifications sur le téléphone**
Installe l'application gratuite **ntfy** (iOS ou Android), appuie sur « + » et abonne toi à un sujet au nom difficile à deviner, par exemple `veille_robin_8f3k2`. N'importe qui connaissant ce nom pourrait lire tes notifications, d'où l'intérêt d'un nom compliqué.

**2. Dépôt GitHub**
Crée un compte sur github.com si besoin, puis un nouveau dépôt nommé `veille-offres`.

**Public ou privé ?** Un passage toutes les 5 minutes représente environ 8 600 minutes de calcul par mois. C'est gratuit et illimité pour un dépôt **public**, mais un dépôt privé n'a que 2 000 minutes gratuites. En public, ta liste d'entreprises et les offres détectées sont visibles (tes secrets, eux, restent cachés). Si tu préfères un dépôt privé, remplace dans `.github/workflows/veille.yml` la ligne `cron: "3-59/10 * * * *"` par `cron: "3-59/30 * * * *"` (toutes les 30 minutes).

**Encore plus vite :** les sites carrières ne préviennent personne quand ils publient, il faut donc aller voir régulièrement. GitHub ne descend pas sous 5 minutes et décale parfois un passage. Pour vérifier toutes les 2 minutes, lance l'outil sur un ordinateur ou un petit serveur toujours allumé : `python veille.py --boucle 120`. Clique sur « uploading an existing file » et glisse tout le contenu du dossier décompressé, y compris le dossier `.github` (sur Mac, Cmd+Maj+point affiche les dossiers cachés).

**3. Secrets**
Dans le dépôt : Settings, puis Secrets and variables, puis Actions, puis « New repository secret ». Ajoute :

| Nom | Valeur |
|---|---|
| `NTFY_TOPIC` | le nom de ton sujet ntfy |
| `SMTP_USER` | (facultatif) ton adresse Gmail, pour recevoir aussi un mail |
| `SMTP_PASSWORD` | (facultatif) un mot de passe d'application Gmail (myaccount.google.com/apppasswords) |
| `MAIL_TO` | (facultatif) l'adresse qui reçoit les mails |
| `ANTHROPIC_API_KEY` | (facultatif) clé API Claude : évaluation du niveau et CV sur mesure |
| `CV_BASE` | (facultatif) tout le texte de `cv_base.md`, pour les CV sur mesure |

**4. Vérifier les sources**
Onglet Actions, « Veille offres », « Run workflow », coche « Mode vérification », lance. Le journal affiche pour chaque entreprise le nombre d'offres lues et celles qui passent tes filtres. Une source en erreur ou avec 0 offre lue a une adresse à corriger dans `config.yaml`.

**5. Premier vrai passage**
Relance « Run workflow » sans cocher la case. Ce premier passage mémorise les offres déjà en ligne **sans te notifier** (sinon tu recevrais des dizaines d'alertes). Ensuite, seules les nouveautés déclenchent une notification. Même logique quand tu ajoutes une entreprise.

## Ajouter une entreprise

Ouvre `config.yaml` sur GitHub (icône crayon), ajoute un bloc dans `sources`, puis enregistre :

* **Adresse en myworkdayjobs.com** : `type: workday` et colle l'adresse de la page des offres (ex. `https://astrazeneca.wd3.myworkdayjobs.com/Careers`).
* **Adresse en greenhouse.io, lever.co, smartrecruiters.com ou ashbyhq.com** : le type correspondant, avec dans `entreprise` le nom qui suit le domaine dans l'adresse.
* **Autre site** (instituts, sites maison) : `type: page`, l'adresse de la liste des offres, et dans `motif_lien` le morceau d'adresse que partagent les liens vers les offres (ouvre une offre et regarde son adresse : `/job/`, `/offre/`, `/emploi/`…). Si le site a une recherche par mot clé dans l'adresse, remplace le mot par `{q}`.

Limite : certains sites affichent leurs offres uniquement via JavaScript. Le mode `page` n'y voit alors rien (0 offre lue en vérification). Dans ce cas, cherche si l'entreprise utilise Workday, Greenhouse, etc. en ouvrant une offre : l'adresse du formulaire de candidature le révèle souvent.

## Réglages utiles

* **Mots clés et exclusions** : section `filtres` de `config.yaml`. Un terme en MAJUSCULES (VIE, S&E) respecte la casse, ce qui évite de capter « qualité de vie ».
* **Pays** : remplis `lieux` (ex. `[France, Switzerland, Suisse, Belgium, Canada, Boston]`) pour ne garder que ces zones.
* **Fréquence** : ligne `cron` dans `.github/workflows/veille.yml` (5 minutes au minimum sur GitHub).
* **Historique** : `dernieres_offres.md` liste toutes les offres détectées, les plus récentes en haut, avec le niveau jugé.
* **Instituts** : ils ont leurs propres mots clés (partenariat, valorisation, transfert de technologie, chargé de mission…) et excluent thèses, postdocs et postes techniques. Le type `talentsoft` fonctionne pour tout site carrières dont l'adresse se termine en `.aspx` (beaucoup d'hôpitaux et organismes publics français).

## Lancer sur ton ordinateur (facultatif)

```
pip install -r requirements.txt
python veille.py --verifier
python veille.py
```
