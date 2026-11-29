<!-- rewrite-of: docs/who-pins-the-version.md -->
Réécriture française, pour le banc d'évaluation de la mémoire (ADR-016 §3.9), du guide anglais sur la version de Cortex qu'un projet lit.

# Qui fixe la version ?

Depuis la 1.8.1, la version de Cortex que lit un projet peut venir de trois fichiers : le `cortex.toml` du projet, le fichier de l'équipe `agents/cortex.team.toml`, et le `cortex.local.toml` d'un développeur. Ce guide parcourt les cas qu'une équipe rencontre : quel fichier gagne, quelle commande le change, et ce que voient les coéquipiers. Dans tous les cas, `cortex config` répond à la question « pourquoi suis-je sur cette version ? », sans rien écrire.

## La réponse courte

Un projet seul, ou un workspace dont la racine est un dépôt git, a sa version fixée par le `cortex.toml` commité, que `cortex upgrade VERSION` change. Un workspace dont la racine n'est dans aucun dépôt a sa version fixée par `agents/cortex.team.toml`, dans le dépôt de l'équipe, que `cortex upgrade --team VERSION` change. Un `cortex.toml` commité à côté d'un fichier d'équipe garde sa propre version quand il en fixe une ; sinon le fichier de l'équipe s'applique. Un développeur qui essaie une version plus récente sur sa machine l'écrit dans `cortex.local.toml` avec `cortex upgrade --local VERSION`, et elle n'est lue que si elle dépasse celle de l'équipe. Un essai n'est jamais plus bas que la version de l'équipe, et la clé `version` ne se verrouille jamais.

## Lire cortex config

La commande affiche trois colonnes : le réglage, sa valeur, et son origine — un fichier, une variable d'environnement ou `default`. La mention `— locked` après l'origine signale que le fichier de l'équipe impose la valeur. `cortex config version` n'affiche que la valeur ; `cortex config --locked` ignore le `cortex.local.toml` et donne la version que vérifie la CI et que lit le runtime ; `cortex config --json` donne tout en un objet, avec ce que chaque valeur a remplacé, si `cortex.toml` est commité, et les avertissements.

## Cas 1 — Un projet seul

`cortex init` écrit un `cortex.toml` que l'on commite, avec la version et le thème de l'équipe : ce fichier fixe la version pour quiconque clone le dépôt. Un workspace dont la racine est un dépôt git, la variante 2.A de l'ADR-006, fonctionne de la même façon. Pour changer de version, on lance `cortex upgrade VERSION`, après un `--dry-run` : la commande réécrit `cortex.toml`, `cortex.lock` et un bootstrap resté intact, puis dit quoi commiter ; les coéquipiers lancent `cortex sync` après avoir tiré.

## Cas 2 — Un workspace dont la racine n'est dans aucun dépôt

Dans la variante 2.B, chaque service est un dépôt et la racine n'est dans aucun : son `cortex.toml` n'est commité nulle part et ne fixe la version que pour la machine. L'équipe la fixe dans son propre dépôt, `agents/`, avec un fichier d'équipe que personne ne crée à sa place : `cortex upgrade --team` refuse tant qu'il n'existe pas. L'équipe écrit et commite `agents/cortex.team.toml`, avec sa version, son thème et la liste des clés qu'elle verrouille. Dès lors, une `version` laissée dans le `cortex.toml` de la racine ne change rien, et `cortex sync` le signale. On retire alors `version` et `theme` de ce fichier et on commite le verrou `cortex.team.lock` dans `agents/`. Le fichier de l'équipe n'est lu qu'à partir d'une version d'équipe 1.8.0 ; un coéquipier dont le cortex est plus ancien lance une fois `cortex self-update`, puis `cortex sync`.

## Cas 3 — Un cortex.toml commité à côté d'un fichier d'équipe

Un projet qui commite son propre `cortex.toml` garde sa version : le fichier commité l'emporte sur celui de l'équipe. Quand ce `cortex.toml` fixe une version antérieure à 1.8.0, le fichier de l'équipe n'est pas lu du tout. Si l'on retire `version` du `cortex.toml` commité, le projet suit le fichier de l'équipe, mais une clé que `cortex.toml` fixe encore, comme le thème, reste la sienne.

## Cas 4 — Un coéquipier qui n'a pas encore synchronisé

Un coéquipier a changé la version et l'on a tiré son commit : la machine garde la spec de la version précédente, et Cortex refuse de la lire, `cortex validate` demandant de lancer `cortex sync`. `cortex sync` place la version fixée dans le store. L'assistant le lance lui-même, en le disant, quand le bootstrap trouve la spec d'une autre version, ou quand les versions que `cortex sync` a notées dans la clé `synced` de `cortex.local.toml` ne correspondent plus. L'assistant ne change jamais la version de lui-même : `cortex upgrade` ne tourne que si quelqu'un le demande.

## Cas 5 — Essayer une version plus récente sur sa machine

`cortex upgrade --local VERSION` écrit la version dans le `cortex.local.toml`, ignoré par git : on la lit seul, et aucun fichier commité ne suit. Elle n'est lue que si elle dépasse la version de l'équipe, et seulement à partir d'une version d'équipe 1.8.0. Pendant l'essai, chaque `cortex sync`, `cortex upgrade` et `cortex validate` rappelle qu'on est en avance sur l'équipe. Un `cortex upgrade --local` au niveau de la version de l'équipe, ou en dessous, retire l'essai. Quand la version convient, on fait passer l'équipe, par le cas 1 ou le cas 2.

## Cas 6 — La CI

La CI lit la résolution de l'équipe, sans aucun `cortex.local.toml`, et installe cette version : `cortex config version --locked`, puis `cortex sync --locked`, puis `cortex validate --strict`. `cortex sync --locked` n'écrit jamais de verrou : un verrou absent, ou qui nomme une autre version que celle fixée, fait échouer le job.

## Les verrous

Le fichier de l'équipe peut imposer des clés en les listant dans `locked`. Une clé verrouillée prend la valeur de l'équipe, et celle du développeur est signalée puis ignorée. Deux clés font exception : `version` ne se verrouille jamais, pour qu'un développeur puisse essayer une version plus récente avant l'équipe, et `claude_access` ne se verrouille qu'à `false`, car une équipe peut interdire une permission sur la machine d'un développeur, jamais l'accorder.

## Quand la réponse surprend

On lance `cortex config` et on lit la troisième colonne de `version`. Si elle nomme un fichier inattendu, on retrouve son cas ci-dessus. Si elle dit ce qu'on attend mais que l'assistant lit une autre spec, on lance `cortex sync`. Si rien de cela ne l'explique, on ouvre une issue avec la sortie de `cortex config --json`.
