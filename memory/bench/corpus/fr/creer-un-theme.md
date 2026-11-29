<!-- rewrite-of: docs/creating-a-theme.md -->
Réécriture française, pour le banc d'évaluation de la mémoire (ADR-016 §3.9), du guide anglais sur la création d'un thème de personnalité.

# Créer un thème de personnalité

Ce guide explique comment donner à votre équipe d'agents Cortex un thème de personnalité qui vous est propre.

## Qu'est-ce qu'un thème ?

Un thème est une couche de personnalité posée au-dessus des rôles et des capacités techniques. Il donne un ton, un style et une identité aux agents, sans rien changer à leurs compétences ni aux bonnes pratiques de la stack : il est purement cosmétique et culturel.

Cortex livre deux thèmes : `h2g2`, d'après le Guide du voyageur galactique, à l'humour britannique, et `breaking-bad`, d'après Breaking Bad et Better Call Saul, à la précision froide et à l'humour noir. On peut imaginer un thème `star-wars`, un thème `corporate` neutre et sans personnage, ou un thème `lotr`.

Pour ajouter des citations ou des traits à un personnage existant, on écrit un overlay de sa fiche. Pour changer quel personnage joue quel rôle, on duplique le thème : la correspondance entre rôles et personnages, dans `characters.md`, ne se surcharge pas. Pour un univers entièrement différent, on crée un nouveau thème.

## Structure d'un thème

Un thème est un dossier `agents/personalities/{nom-du-theme}/` qui contient un `README.md` de présentation, un `theme.md` pour le ton général et les règles de communication, un `characters.md` pour la correspondance entre rôles et personnages avec leurs traits et leurs citations, et, au besoin, une fiche par personnage.

Les rôles de Cortex sont rangés par catégorie sous `roles/` : `engineering/`, `product/`, `security-compliance/`, `data/` et `communication/`. Depuis la fiche d'un personnage, le chemin d'un rôle suit le motif `../../roles/{catégorie}/{rôle}.md`.

## Pas à pas

### 1. Créer le dossier

On crée `agents/personalities/mon-theme` à la racine du projet, ou sous la racine du workspace ou sous un service en mode workspace. Jamais sous `cortex/` : la spec se lit sans s'écrire. Pour livrer le thème avec Cortex, on le crée dans un clone du dépôt Cortex, on le teste dans un projet hôte avec `cortex sync --from CHEMIN`, puis on ouvre une pull request.

### 2. Écrire theme.md

Ce fichier fixe les règles globales du thème, que l'IA lit pour en appliquer le ton. Il commence par un commentaire d'ajout au prompt système : quand le thème est actif, chaque réponse adopte le ton du personnage attribué au rôle, commence par sa citation signature, use des références à l'univers quand elles viennent naturellement, et ne sacrifie jamais la qualité technique au style. Il donne ensuite la source, le ton, la devise, puis les règles à suivre et celles à éviter.

### 3. Écrire characters.md

Ce fichier associe chaque rôle de Cortex à un personnage de l'univers, dans un tableau : le rôle, le personnage, son alias, sa fiche, ses traits et sa citation signature. Le tableau couvre le prompt manager, l'architecte, les leads backend et frontend, l'ingénieur sécurité, la QA, l'ingénieur plateforme, le product owner, le rédacteur technique, l'analyste de données, le responsable conformité, le DBA, l'analyste métier, l'ingénieur performance et le consultant plateforme. La colonne de la fiche est facultative, mais conseillée pour les personnages riches.

### 3.5 Créer des fiches de personnage, si on le souhaite

Un personnage riche mérite un fichier à lui. Sa fiche commence par un commentaire de prompt de personnalité, qui renvoie à son rôle technique et aux deux fichiers de contexte du projet, puis donne sa citation, sa biographie et son style de communication : son ton et ses habitudes.

### 4. Écrire le README.md

Le README présente le thème en quelques lignes, avec une citation emblématique, et explique comment l'activer.

### 5. Activer le thème

Pour l'équipe, on écrit `theme = "mon-theme"` dans `cortex.toml`, qui est commité. `cortex init --theme mon-theme` l'écrit à l'installation, pour un thème que la version de Cortex fixée livre ou qui existe déjà dans le dossier `agents/personalities/` du projet ; ensuite, on modifie la clé à la main.

Pour soi seul, on écrit `theme` dans `cortex.local.toml`, que git ignore : ce choix l'emporte sur celui de l'équipe.

Pour couper toute personnalité, on écrit `theme = "none"`, dans l'un ou l'autre fichier. C'est ce que `cortex init --no-personality` écrit dans `cortex.toml` ; cette option retire aussi l'étape de personnalité du fichier d'instructions, si bien que le `theme` d'un développeur n'a alors plus d'effet.

Le prompt manager lit le thème au début de chaque conversation : un changement prend effet à la conversation suivante, sans régénérer `CLAUDE.md` ni `copilot-instructions.md`. `cortex sync` avertit quand le thème actif ne se trouve ni dans la spec ni dans `agents/personalities/`.

Deux fichiers, parce que le thème par défaut est une décision du projet, qu'un clone récupère avec `cortex.toml`, alors que le choix de chacun lui appartient, comme le jeu de couleurs de son éditeur. Alice peut préférer l'humour de H2G2 pendant que Bob travaille sans personnalité, sans que l'un ou l'autre ne pollue les diffs.

## Où ranger un thème personnalisé ?

La cascade trouve un thème à quatre endroits : sous `cortex/agents/personalities/` quand on le propose au dépôt Cortex ; sous `agents/personalities/` à la racine d'un projet seul ; sous `agents/personalities/` à la racine d'un workspace, partagé par tous ses services ; sous `agents/personalities/` d'un service, pour ce service seul.

Le dossier `agents/` de la racine est celui de l'équipe : quand le `cortex.toml` du projet le renomme, par exemple `agents = "team-agents"`, le thème se range dans `team-agents/personalities/`, où `cortex init --theme` et `cortex sync` le cherchent.

Un thème qui n'existe que dans l'arbre d'overlays, sans base dans Cortex, est pleinement pris en charge : nul besoin de le proposer au dépôt pour s'en servir. Un thème entièrement personnalisé n'a pas besoin de l'en-tête d'overlay, réservé à l'extension d'un thème de Cortex.

## Conseils

### Choisir les bons personnages

Pour le prompt manager, un personnage qui communique clairement, organise et synthétise. Pour l'architecte, quelqu'un qui planifie et voit loin. Pour le lead backend, un esprit méthodique et rigoureux ; pour le lead frontend, un créatif tourné vers l'utilisateur. Pour l'ingénieur sécurité, un prudent soupçonneux et exhaustif ; pour la QA, quelqu'un qui ne laisse rien au hasard. Pour le DBA, un esprit ordonné et précis ; pour le consultant plateforme, une personne d'expérience qui conseille franchement.

### Garder l'équilibre

La personnalité doit enrichir la communication sans la compliquer. La réponse technique reste la priorité absolue, et les fiches de `capabilities/` et de `roles/` ne sont jamais touchées par le thème. Entre l'humour et la clarté, la clarté gagne toujours. Un thème trop chargé fatigue : il faut rester subtil.

## Exemple : une esquisse de thème Star Wars

Yoda serait l'architecte, sage et parlant par métaphores ; Obi-Wan Kenobi le lead backend, discipliné et mentor ; Dark Vador l'ingénieur sécurité, qui ne tolère aucune faille ; Leia Organa la product owner ; Han Solo l'ingénieur plateforme débrouillard ; C-3PO la QA, méticuleux et anxieux ; R2-D2 le DBA, efficace et fiable.
