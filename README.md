# skifer-fabric

Squelette du connecteur SQL mince pour Skifer. **Rien n'a été exécuté contre un Warehouse
Microsoft Fabric.** Aucune capacité `fabric` n'est `Supported` dans la matrice du cœur : les
capacités restent `Conditional` ou `Refused`. Conformément à la décision D4 du Plan 48, aucune
version ne doit être publiée sur PyPI avant le run réel vert du point 48.9.

<!-- FABRIC_REAL_RUN_STATUS=pending -->

Le point 48.9 remplacera la valeur `pending` du marqueur ci-dessus par `passed` seulement après
un run réel réussi et documenté. Le workflow PyPI refuse toute version tant que cette valeur
n'est pas posée. Les points 48.5 à 48.7 fournissent l'exécution du SQL appelant, une lecture
bornée du curseur natif, le catalogue et la publication hors ligne sur faux curseur.

## Installation et pilotes

La dépendance minimale provisoire est `skifer-core[dialects]>=4.2.0,<5` ; elle sera remplacée par
la release choisie qui publiera la cible `fabric` et le kit des points 48.0 à 48.3. Aucun pilote
n'est une dépendance dure. L'application crée et possède la connexion DB-API, puis l'injecte au
connecteur ; celui-ci ne lit aucun secret, ne construit aucun jeton et ne ferme jamais cette
connexion.

Le fournisseur présente le pilote recommandé `mssql-python` comme ne demandant pas de pilote
ODBC à installer séparément. Cette annonce n'est pas vérifiée ici et des bibliothèques système
peuvent rester requises sous Linux :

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
`pyodbc>=5.0.0` comme borne basse de la série 5. Les roues pour les versions récentes de Python
arrivent dans des versions 5.x ultérieures, que le résolveur sélectionne. Leur comportement
contre Fabric n'est pas prouvé par ce squelette.

## Usage minimal

L'appelant ouvre et ferme la connexion. Les arguments de connexion ci-dessous viennent de sa
propre configuration ; aucune chaîne réelle ni aucun secret n'appartient au dépôt :

```python
import mssql_python

from skifer_fabric import FabricWarehouseConnector

connection = mssql_python.connect(..., autocommit=True)  # ou réglage équivalent du pilote
connector = FabricWarehouseConnector(connection, database="Warehouse", schema="dbo")
try:
    result = connector.execute_sql_with_metadata("SELECT TOP (10) * FROM dbo.Orders")
    rows = connector.fetch_rows(result.dataframe, limit=10)  # ferme le curseur
finally:
    connection.close()  # responsabilité exclusive de l'appelant
```

Dans un environnement ODBC déjà configuré, seule l'ouverture change :

```python
import pyodbc

connection = pyodbc.connect(..., autocommit=True)  # paramètres fournis par l'application
connector = FabricWarehouseConnector(connection, database="Warehouse")
```

`pyodbc.connect` utilise `autocommit=False` par défaut. La publication exige explicitement
`connection.autocommit is True` ; un attribut absent, `False` ou seulement truthy est refusé.

`execute_sql` transmet le texte de l'appelant sans aucune modification et transfère la propriété
du curseur rendu : l'appelant doit soit le passer à `fetch_rows`, soit le fermer lui-même. Utiliser
une connexion par thread et n'y conserver qu'un résultat non consommé à la fois. Sans MARS,
pyodbc/ODBC peut refuser un second `execute` avec « connection is busy with results for another
command » tant que le curseur transféré n'est pas lu ou fermé. Ce comportement n'a pas été vérifié
contre Fabric.

`database` et `schema` acceptent chacun un seul composant, sans point ni caractère de citation.
Cette validation refuse donc aussi certains identifiants T-SQL légitimes.

## Publication

Le connecteur déclare `overwrite` et `append`, mais ces capacités restent seulement déclarées et
testées hors ligne : H1 à H3 ne seront prouvées que par le run réel 48.9.
`create_or_replace_view` émet une seule instruction `CREATE OR ALTER VIEW`. `write_table`
matérialise le `SELECT` dans une table de transit du même schéma avec `CREATE TABLE … AS`, puis :

- `overwrite` renomme directement le transit si la cible est absente ; si elle existe, elle doit
  être une `BASE TABLE` exacte et le CTAS, le `DROP TABLE` et le `sp_rename` se font entre des
  instructions `BEGIN TRANSACTION` et `COMMIT TRANSACTION` du connecteur (D6). Ce remplacement
  crée un nouvel objet : les permissions, propriétés et l'historique de la cible ne sont pas
  conservés. H11 — l'acceptation du CTAS et de `sp_rename` dans cette transaction explicite par
  Fabric Warehouse — reste à prouver ; un refus fait échouer l'overwrite d'une cible existante
  sans la perdre grâce au rollback ;
- `append` exige une `BASE TABLE` existante, compare exactement les noms et la définition des
  types, puis exécute le CTAS et l'`INSERT` dans une transaction explicite du connecteur.

Les instructions transactionnelles sont séparées afin de rendre chaque échec observable et de
pouvoir lancer un `ROLLBACK TRANSACTION` précis. Le transit porte un suffixe hexadécimal aléatoire,
reste dans la limite T-SQL de 128 caractères et est refusé s'il existe déjà. Après un échec dans
la transaction, le nettoyage n'est tenté que si le rollback réussit et si le catalogue confirme
le retour de la cible ; sinon l'exception d'origine nomme le transit et la cible à vérifier, sans
affirmer l'état de la transaction ni l'existence du transit. Un rollback raté déclenche aussi une
relecture en meilleur effort de `@@TRANCOUNT`. Une erreur de nettoyage ne masque jamais l'erreur
de publication ; sur le chemin de succès, elle émet un warning qui nomme le transit orphelin sans
pouvoir transformer la publication réussie en exception, même avec un filtre `error`.

Le SQL de l'appelant est validé par l'arbre `sqlglot` comme une unique requête en lecture seule,
puis émis sans aucune réécriture, y compris ses espaces et commentaires. Le transit est nécessaire
car T-SQL ne permet pas d'envelopper sans réécriture une requête commençant par une CTE dans la
table dérivée d'un `INSERT`. H1 — l'acceptation d'un `WITH` en tête du SELECT d'un CTAS Fabric —
reste à prouver par le run réel.

La publication est limitée à la base configurée : après résolution, la première partie du FQN
doit être exactement `database`. Comme les DDL utilisent `[schema].[objet]` et que `sp_rename`
agit dans la base courante, `SELECT DB_NAME()` doit en plus rendre exactement `database` avant
toute mutation, casse comprise. L'argument `database` doit donc être écrit avec la casse réelle
de la base.

Conformément à D7, `supports_caller_transactions=True` et
`joins_caller_transaction=False`. Avant toute mutation, la connexion doit être en autocommit et
`SELECT @@TRANCOUNT` doit rendre zéro. Pour les écritures transactionnelles, le connecteur le
relit immédiatement avant `BEGIN TRANSACTION`, puis exige de nouveau zéro juste après
`COMMIT TRANSACTION`. Le connecteur ne rejoint donc jamais et ne commit jamais une transaction
de l'appelant. Si la relecture post-commit échoue, la publication reste réussie et un warning le
signale ; une profondeur non nulle indique explicitement que le commit du connecteur a été exécuté
mais qu'une transaction englobante subsiste, donc que la durabilité n'est pas garantie. H3 — la
suffisance de ces contrôles à travers les deux pilotes — reste non prouvée.

`append_checks_types=True` signifie une égalité exacte de `DATA_TYPE`,
`CHARACTER_MAXIMUM_LENGTH`, `NUMERIC_PRECISION`, `NUMERIC_SCALE` et `DATETIME_PRECISION`, lus par
paramètres liés pour la cible et le transit. La nullabilité n'est volontairement pas comparée :
si le transit contient un `NULL` destiné à une colonne `NOT NULL`, l'`INSERT` échoue bruyamment et
la transaction est annulée. Cette égalité stricte est un choix sûr qui peut refuser des appends
légitimes lorsque le CTAS infère d'autres longueurs ou précisions. Un tel refus arrive après la
création du transit, qui est nettoyé, et toujours avant une mutation de la cible.

La suite hors ligne vérifie les séquences et le nettoyage, mais ne prouve pas encore H2 —
l'atomicité de `DROP TABLE` + `sp_rename` pour un lecteur concurrent — ni H4 — la persistance de
certains rendus comme `TRY_CAST(… AS VARCHAR(MAX))`. Si H2 échoue au point 48.9, D6 impose de
refuser `overwrite` plutôt que de publier non atomiquement.

## Cible et règles de nommage

Une seule cible du cœur, `fabric`, couvre le Warehouse T-SQL et le SQL analytics endpoint d'un
Lakehouse. Le Warehouse constitue le premier jalon. Le même connecteur visera l'endpoint en
lecture seule au point 48.10 ; cette capacité n'est pas encore implémentée ni mesurée.

La collation par défaut est `Latin1_General_100_BIN2_UTF8`, sensible à la casse ; une variante
insensible peut être choisie à la création de l'élément. Skifer exige et documente la casse
exacte. Ces propriétés restent à prouver en 48.9/48.10.

La suite hors ligne prouve que le paquet public et le connecteur s'importent sans pilote DB-API
installé, que l'exécution et la publication préservent le SQL, que la lecture reste bornée et
libère son curseur, que tous les curseurs internes sont fermés, et que les distributions source
et wheel se construisent. Elle ne prouve aucun comportement contre un endpoint Fabric.

Au point 48.6, elle couvre aussi la résolution des noms, le filtrage exact du catalogue et le
refus des charges d'injection avant tout appel SQL.

## Catalogue et résolution des noms

`resolve_fqn` résout un nom littéral non cité d'une à trois parties sans modifier sa casse. Avec
les valeurs configurées, `Orders` devient `Warehouse.dbo.Orders`, `Sales.Orders` devient
`Warehouse.Sales.Orders` et un nom de trois parties reste inchangé. La première partie peut ainsi
désigner un autre Warehouse ou Lakehouse du même espace de travail. Toute requête est précédée du
refus des composants vides ou blancs, du NUL et des délimiteurs `` ` ``, `"`, `'`, `[` et `]`.

Les méthodes `table_exists` et `columns` interrogent la vue `INFORMATION_SCHEMA` de la base
résolue avec trois paramètres liés. Le `=` du serveur pouvant suivre une collation insensible à
la casse, le connecteur compare ensuite en Python les valeurs de `TABLE_CATALOG`, `TABLE_SCHEMA`
et `TABLE_NAME` aux trois composants demandés. Une différence de casse suffit donc à considérer
la ligne comme absente, et `columns` lève alors `LookupError`. Aucun schéma ni objet n'est créé
implicitement par le catalogue. Pour une colonne trouvée, seule la valeur exacte `"YES"` de
`IS_NULLABLE` produit `nullable=True` ; toute autre valeur produit `nullable=False`, par choix
restrictif.

Sans Warehouse réel, deux comportements ne sont toujours pas prouvés : H6, la visibilité
immédiate dans `INFORMATION_SCHEMA` d'un objet créé dans la même session, et l'interrogation du
catalogue d'une autre base par un nom en trois parties. Ils seront vérifiés au point 48.9.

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
.venv/bin/ruff check src/ tests/ scripts/
.venv/bin/python -m build
.venv/bin/twine check dist/*
```

Les marqueurs `TODO(plan48-48.4)` du manifeste et de la CI rappellent cette borne provisoire. La
garde de publication PyPI exige leur retrait du manifeste avant toute release de production.

## Hypothèses ouvertes avant les runs réels

- H1 — `CREATE TABLE … AS` accepte une CTE en tête du `SELECT`.
- H2 — `DROP TABLE` puis `sp_rename` dans une transaction explicite est atomique pour un lecteur concurrent.
- H3 — `@@TRANCOUNT` suffit à détecter une transaction de l'appelant à travers le pilote.
- H4 — `TRY_CAST(… AS VARCHAR(MAX))` est accepté dans une table persistée.
- H5 — Les divergences de sens relevées par le Plan 48 se manifestent comme prévu sur Fabric.
- H6 — `INFORMATION_SCHEMA` reflète sans délai un objet créé dans la même session.
- H7 — Une vue créée sur le SQL analytics endpoint survit à la resynchronisation des métadonnées.
- H10 — Plusieurs curseurs actifs par connexion avec `mssql-python`/`pyodbc` ; hypothèse levée par
  le run réel du point 48.9.
- H11 — Le CTAS et `sp_rename` sont acceptés par Fabric Warehouse dans une transaction explicite ;
  si ce n'est pas le cas, l'overwrite d'une cible existante échoue sans perte grâce au rollback.

MIT — voir [LICENSE](LICENSE).
