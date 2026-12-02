# skifer-fabric

Squelette du connecteur SQL mince pour Skifer. **Rien n'a été exécuté contre un Warehouse
Microsoft Fabric.** Aucune capacité `fabric` n'est `Supported` dans la matrice du cœur : les
capacités restent `Conditional` ou `Refused`. Conformément à la décision D4 du Plan 48, aucune
version 0.1 finale ne doit être publiée sur PyPI avant le run réel vert du point 48.9.

<!-- FABRIC_REAL_RUN_STATUS=pending -->

Le point 48.9 remplacera la valeur `pending` du marqueur ci-dessus par `passed` seulement après
un run réel réussi et documenté. Le workflow PyPI refuse une version finale 0.1.x tant que cette
valeur n'est pas posée. Le paquet 48.4 ne contient pas encore de classe connecteur : elle arrive
au point 48.5.

## Installation et pilotes

La dépendance minimale est `skifer-core[dialects]>=4.2.0,<5`. Aucun pilote n'est une dépendance
dure. L'application crée et possède la connexion DB-API, puis l'injecte au futur connecteur ; le
connecteur ne lira aucun secret, ne construira aucun jeton et ne fermera pas cette connexion.

Le pilote recommandé est `mssql-python`, qui ne demande pas l'installation d'un gestionnaire
ODBC système :

```bash
pip install 'skifer-fabric[mssql]'
```

`pyodbc` reste disponible comme alternative lorsque l'environnement ODBC est déjà configuré :

```bash
pip install 'skifer-fabric[pyodbc]'
```

La couche sémantique complète est volontairement optionnelle :

```bash
pip install 'skifer-fabric[semantic]'
```

Les bornes basses sont `mssql-python>=1.0.0` pour partir de sa première ligne stable et
`pyodbc>=5.0.0` pour cibler sa branche majeure moderne sur les versions de Python prises en
charge. Leur comportement contre Fabric n'est pas prouvé par ce squelette.

## Cible et règles de nommage

Une seule cible du cœur, `fabric`, couvre le Warehouse T-SQL et le SQL analytics endpoint d'un
Lakehouse. Le Warehouse constitue le premier jalon. Le même connecteur visera l'endpoint en
lecture seule au point 48.10 ; cette capacité n'est pas encore implémentée ni mesurée.

La collation par défaut de Fabric est sensible à la casse. Les noms de bases, schémas, tables et
colonnes devront donc conserver leur casse exacte ; aucun repli implicite n'est promis.

## Développement local contre le checkout du cœur

Tant que la version publiant les points 48.0 à 48.3 n'est pas disponible, installer les deux
sous-projets depuis un checkout local de Skifer, puis ce dépôt sans résoudre à nouveau ses
dépendances :

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python \
  '/path/to/skifer/packaging/skifer-core[dialects]' \
  /path/to/skifer/packaging/skifer pytest ruff build twine
uv pip install --python .venv/bin/python --no-deps -e '.[semantic,dev]'
.venv/bin/pytest -q
.venv/bin/ruff check src/ tests/
.venv/bin/python -m build
.venv/bin/twine check dist/*
```

La borne `4.2.0` est provisoire. Les marqueurs `TODO(plan48-48.4)` du manifeste et de la CI
demandent de la remplacer par la release choisie qui publiera la cible `fabric` et le kit des
points 48.0 à 48.3.

## Hypothèses ouvertes avant les runs réels

- H1 — `CREATE TABLE … AS` accepte une CTE en tête du `SELECT`.
- H2 — `DROP TABLE` puis `sp_rename` dans une transaction explicite est atomique pour un lecteur concurrent.
- H3 — `@@TRANCOUNT` suffit à détecter une transaction de l'appelant à travers le pilote.
- H4 — `TRY_CAST(… AS VARCHAR(MAX))` est accepté dans une table persistée.
- H5 — Les divergences de sens relevées par le Plan 48 se manifestent comme prévu sur Fabric.
- H6 — `INFORMATION_SCHEMA` reflète sans délai un objet créé dans la même session.
- H7 — Une vue créée sur le SQL analytics endpoint survit à la resynchronisation des métadonnées.

MIT — voir [LICENSE](LICENSE).
