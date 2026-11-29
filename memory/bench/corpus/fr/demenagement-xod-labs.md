<!-- rewrite-of: docs/moving-to-xod-labs.md -->
Réécriture française, pour le banc d'évaluation de la mémoire (ADR-016 §3.9), de la note anglaise sur le déménagement du dépôt.

# Cortex a déménagé chez xod-labs

Le 30 octobre 2026, Cortex est passé de `adorey/cortex` à `xod-labs/cortex`, l'organisation GitHub de xod labs. GitHub redirige l'ancienne adresse : rien de ce qui était en place ne cesse de marcher. Quelques mises à jour sont conseillées, selon l'usage.

## Ce qui continue de marcher

Un dépôt de test a d'abord été transféré, puis relu par chacune des anciennes adresses. Un `cortex` de 1.0.0 à 1.2.1 déjà installé continue de synchroniser et de télécharger ses specs par la redirection ; l'ancienne commande d'installation depuis `raw.githubusercontent.com/adorey/cortex` marche ; les `cortex.toml` et `cortex.local.toml` des projets ne changent pas ; un clone continue de faire `fetch`, `pull` et `push` ; les liens vers les issues, les pull requests, la documentation et les releases sont redirigés.

## Ce qu'il faut faire

Chacun réinstalle `cortex` une fois, depuis la nouvelle adresse. Le reste dépend de l'usage.

### Vous utilisez cortex

Rien ne presse. Une fois la 1.2.2 sortie, on l'installe depuis la nouvelle adresse, avec le script `install.sh` sous Linux et macOS ou `install.ps1` sous Windows : à partir de la 1.2.2, le binaire ne dépend plus de la redirection. `cortex --version` affiche alors 1.2.2, et les projets gardent la version qu'ils fixent.

### Vous avez un clone du dépôt

On fait pointer le remote `origin` vers la nouvelle adresse avec `git remote set-url`, puis on vérifie avec `git remote -v`. Un fork reste rattaché à Cortex : on fait pointer son remote `upstream` vers la nouvelle adresse de la même façon.

### Un script, un job de CI ou un provisionnement télécharge Cortex

On remplace `github.com/adorey/cortex` par `github.com/xod-labs/cortex`, et de même pour `raw.githubusercontent.com`. Les fichiers de release n'ont pas changé : un SHA-256 épinglé reste valable. En attendant, l'ancienne adresse redirige.

### Vous avez réglé CORTEX_RELEASES_URL

S'il nomme les releases de `adorey/cortex`, on le règle sur celles de `xod-labs/cortex`, ou on le retire : c'est la valeur par défaut à partir de la 1.2.2.

### Vous vérifiez les attestations

À partir de la 1.2.2, les attestations nomment le nouveau dépôt, et `gh attestation verify` se lance avec `--repo xod-labs/cortex`. Une attestation garde le dépôt où elle a été faite : celles de 1.0.0 à 1.2.1 nomment `adorey/cortex`, et GitHub les range sous le compte `adorey`, si bien que `--repo adorey/cortex` ne les trouve plus. On les vérifie par leur propriétaire, avec `--owner adorey`, en épinglant le workflow qui les a signées avec `--signer-workflow`.

## Questions

On ouvre une issue sur le dépôt `xod-labs/cortex`. L'ADR-008 consigne le déménagement dans ses amendements.
