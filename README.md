# skifer-fabric

Squelette du connecteur SQL mince pour Skifer. **Rien n'a été exécuté contre un Warehouse
Microsoft Fabric.** Aucune capacité `fabric` n'est `Supported` dans la matrice du cœur : les
capacités restent `Conditional` ou `Refused`. Conformément à la décision D4 du Plan 48, aucune
version ne doit être publiée sur PyPI avant le run réel vert du point 48.9.

<!-- FABRIC_REAL_RUN_STATUS=pending -->

Le point 48.9 remplacera la valeur `pending` du marqueur ci-dessus par `passed` seulement après
un run réel réussi et documenté. Le workflow PyPI refuse toute version tant que cette valeur
n'est pas posée. Les points 48.5 à 48.8 fournissent l'exécution du SQL appelant, une lecture
bornée du curseur natif, le catalogue, la publication et leurs preuves hors ligne.

## Ce qui est prouvé / ce qui ne l'est pas

Le kit commun `ConnectorConformance` passe contre un émulateur à état. SQLite exécute réellement
les mutations et les rollbacks ; `sqlglot` translate le T-SQL ordinaire, et une couche explicite
émule `@@TRANCOUNT`, `DB_NAME()`, `sp_rename`, `CREATE OR ALTER VIEW` et
`INFORMATION_SCHEMA`. Chaque contrôle vérifie que tous les curseurs internes du connecteur sont
fermés. Les cas de parité du cœur sont aussi figés à l'octet, qu'ils produisent un rendu Fabric
ou un refus explicite relié à la matrice de capacités ou à une garde nommée.

**Cela ne prouve rien sur Microsoft Fabric.** L'émulateur ne reproduit ni le parseur du
Warehouse, ni ses types, son catalogue, ses verrous, ses transactions distribuées, ni le
comportement de `mssql-python`. Les goldens prouvent seulement la stabilité du compilateur. Leur
reparse par `sqlglot` est une vérification circulaire pour le T-SQL puisque le même parseur produit
et relit sa sortie ; elle ne prouve ni que le Warehouse accepte le SQL, ni sa sémantique. Seule la
suite opt-in de 48.9 peut transformer une capacité en `Supported`.

## Installation et pilotes

La dépendance minimale provisoire est `skifer-core[dialects]>=4.2.0,<5` ; elle sera remplacée par
la release choisie qui publiera la cible `fabric` et le kit des points 48.0 à 48.3. Aucun pilote
n'est une dépendance dure. L'application crée et possède la connexion DB-API, puis l'injecte au
connecteur ; celui-ci ne lit aucun secret, ne construit aucun jeton et ne ferme jamais cette
connexion.

Fabric Warehouse accepte uniquement l'authentification Microsoft Entra. Le connecteur reçoit une
connexion déjà ouverte : il n'accepte ni ne construit un mode utilisateur/mot de passe SQL.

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

## Run réel écrit pour 48.9

La suite `tests/test_integration.py` n'importe le pilote qu'après activation et crée pour chaque
contrôle un schéma jetable `skifer_it_<horodatage>_<uuid>`, vidé puis supprimé en `finally`.
Installer le pilote recommandé :

```bash
pip install 'skifer-fabric[mssql]'
```

Le run accepte uniquement une chaîne de connexion fournie par l'environnement, plus le nom exact
de la base. Cet exemple est entièrement fictif et utilise un principal de service Microsoft Entra :

```bash
export SKIFER_FABRIC_DATABASE='ExampleWarehouse'
export SKIFER_FABRIC_CONNECTION_STRING='Server=tcp:example.datawarehouse.fabric.microsoft.com,1433;Database=ExampleWarehouse;Authentication=ActiveDirectoryServicePrincipal;User Id=00000000-0000-0000-0000-000000000000;Password=EXAMPLE_ONLY_NOT_A_SECRET;Encrypt=yes;TrustServerCertificate=no'
```

Selon le pilote et l'identité d'exécution, `Authentication=ActiveDirectoryDefault` ou un jeton
d'accès Microsoft Entra fourni au pilote conviennent aussi. La suite ne copie jamais la chaîne
dans ses messages d'erreur et ne la conserve pas dans une variable locale au-delà de l'appel de
connexion.

Lancer explicitement :

```bash
SKIFER_FABRIC_INTEGRATION=1 .venv/bin/pytest -q tests/test_integration.py
```

Sans le drapeau, les contrôles se collectent et se sautent. Avec le drapeau, toute configuration
incomplète fait échouer la collecte au lieu de produire un saut silencieux. Chaque contrôle ouvre
sa propre connexion et son propre schéma horodaté `skifer_it_*`. Le teardown annule toute
transaction encore ouverte, tente chaque `DROP` en agrégeant les erreurs, puis tente le
`DROP SCHEMA`. Au démarrage, un balayage supprime les schémas horodatés abandonnés depuis plus de
24 heures.

La parité utilise exactement `skifer.testing.normalize`. Le SHA-256
`72e5a80ded41ff4cc1ce8387e19fa6c9737da20b941624c021e3514e73e6fcdd` est une garde d'intégrité
des octets copiés de la fixture Spark ; il ne prouve pas à lui seul leur provenance. Le cas
`decimal_text_on_non_integer_columns` reste paramétré mais fait échouer le run réel tant qu'une
nouvelle référence Spark ne lui fournit pas de lignes : il n'est ni omis ni comparé par une règle
assouplie. Tout autre écart doit devenir une ligne `Conditional` ou `Refused` motivée dans le
cœur, jamais une adaptation de la comparaison.

## Hypothèses ouvertes avant les runs réels

| Hypothèse | Scénario qui doit la lever |
| --- | --- |
| H1 — CTAS avec `WITH` | `test_h1_ctas_accepts_a_leading_with_clause` (48.9) |
| H2 — atomicité `DROP` + `sp_rename` pour un lecteur concurrent | `test_h2_drop_and_sp_rename_are_atomic_for_a_concurrent_reader` soumet la lecture avant COMMIT et rapporte blocage, ancien instantané ou erreur (48.9) |
| H3 — garde transactionnelle via le pilote | kit réel complet et `test_h3_autocommit_false_is_refused_before_any_mutation_or_begin` (48.9) |
| H4 — `TRY_CAST(... AS VARCHAR(MAX))` persisté | `test_h4_try_cast_varchar_max_persists_through_ctas` (48.9) |
| H5 — divergences de sens du Plan 48 §2.1 | `test_h5_non_refused_case_matches_unmodified_spark_reference` (48.9) |
| H6 — visibilité immédiate `INFORMATION_SCHEMA` | kit réel complet et `test_h6_information_schema_is_immediately_visible` (48.9) |
| H7 — vue du SQL endpoint après resynchronisation | scénario SQL analytics endpoint à écrire/exécuter en 48.10 ; hors Warehouse 48.9 |
| H8 — `SHALLOW CLONE` sur le runtime Delta | sonde Lakehouse Spark 48.11 ; hors de ce connecteur Warehouse |
| H9 — FQN trois parties dans un notebook | sonde Lakehouse Spark 48.11 ; hors de ce connecteur Warehouse |
| H10 — curseurs multiples par connexion | `test_h10_records_two_active_cursor_behaviour` rapporte `accepted` ou `busy` après un seul `fetchone` sur un résultat volumineux (48.9) |
| H11 — CTAS/`sp_rename` en transaction explicite | kit réel complet ; profondeur lue au DROP et échec injecté après DROP avec rollback sans perte (48.9) |
| H12 — Un Warehouse accepte l'instruction `CREATE OR ALTER VIEW` émise par le connecteur. | `test_h12_warehouse_accepts_create_or_alter_view` (48.9) |
| H13 — `DB_NAME()` identifie fiablement la base courante sur la connexion Warehouse. | `test_h13_db_name_reliably_identifies_the_current_database` (48.9) |
| H14 — Les DDL à deux parties et `sp_rename` s'exécutent dans la base courante vérifiée. | `test_h14_two_part_ddl_and_sp_rename_run_in_the_current_database` (48.9) |
| H15 — `autocommit=True` n'altère pas les transactions explicites utilisées pour publier. | `test_h15_autocommit_true_preserves_explicit_publication_transactions` (48.9) |

## Matrice de capacités Fabric

Cette table est générée depuis la matrice du cœur par
`python scripts/render_capabilities.py`. Aucun statut n'est `Supported` avant 48.9.

<!-- capability-matrix:start -->
| Clé | Statut | Motif |
| --- | --- | --- |
| `agg:approx_count_distinct` | Conditional | APPROX_COUNT_DISTINCT uses an engine-specific approximate algorithm |
| `agg:avg` | Conditional | T-SQL AVG over an integer expression returns an integer |
| `agg:count` | Conditional | parity not executed against a Fabric Warehouse |
| `agg:count_distinct` | Conditional | T-SQL COUNT(DISTINCT ...) treats values differing only by trailing spaces as equal |
| `agg:first` | Refused | T-SQL has no FIRST/LAST aggregate, and the result would be non-deterministic without ORDER BY |
| `agg:last` | Refused | T-SQL has no FIRST/LAST aggregate, and the result would be non-deterministic without ORDER BY |
| `agg:max` | Conditional | parity not executed against a Fabric Warehouse |
| `agg:min` | Conditional | parity not executed against a Fabric Warehouse |
| `agg:stddev` | Conditional | parity not executed against a Fabric Warehouse |
| `agg:sum` | Conditional | T-SQL SUM over an INT expression returns INT and raises on overflow; Spark returns BIGINT |
| `agg:sum_distinct` | Conditional | parity not executed against a Fabric Warehouse |
| `agg:variance` | Conditional | parity not executed against a Fabric Warehouse |
| `filter:between` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:contains` | Conditional | only '[' opens a T-SQL LIKE character class; the Fabric guard also refuses ']' and '\' conservatively because Spark patterns are not portable |
| `filter:ends_with` | Conditional | only '[' opens a T-SQL LIKE character class; the Fabric guard also refuses ']' and '\' conservatively because Spark patterns are not portable |
| `filter:equals` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:greater_than` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:greater_than_equal` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:in` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:is_not_null` | Conditional | parity not executed against a Fabric Warehouse |
| `filter:is_null` | Conditional | parity not executed against a Fabric Warehouse |
| `filter:less_than` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:less_than_equal` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:like` | Conditional | only '[' opens a T-SQL LIKE character class; the Fabric guard also refuses ']' and '\' conservatively because Spark patterns are not portable |
| `filter:not_between` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:not_contains` | Conditional | only '[' opens a T-SQL LIKE character class; the Fabric guard also refuses ']' and '\' conservatively because Spark patterns are not portable |
| `filter:not_equals` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:not_in` | Conditional | T-SQL pads the shorter string with trailing spaces before string comparisons |
| `filter:not_like` | Conditional | only '[' opens a T-SQL LIKE character class; the Fabric guard also refuses ']' and '\' conservatively because Spark patterns are not portable |
| `filter:sql` | Refused | raw SQL fragments are authored in Spark SQL and are not rendered for another target |
| `filter:starts_with` | Conditional | only '[' opens a T-SQL LIKE character class; the Fabric guard also refuses ']' and '\' conservatively because Spark patterns are not portable |
| `join:cross` | Conditional | sqlglot renders a keyless cross join as CROSS JOIN, without executed Warehouse parity |
| `join:full` | Conditional | same-named keys emit USING and are refused by the Fabric guard; differently named keys emit ON |
| `join:inner` | Conditional | same-named keys emit USING and are refused by the Fabric guard; differently named keys emit ON |
| `join:left` | Conditional | same-named keys emit USING and are refused by the Fabric guard; differently named keys emit ON |
| `join:left_anti` | Conditional | same-named keys emit USING and are refused by the Fabric guard; differently named keys render as WHERE NOT EXISTS |
| `join:left_semi` | Conditional | same-named keys emit USING and are refused by the Fabric guard; differently named keys render as WHERE EXISTS |
| `join:right` | Conditional | same-named keys emit USING and are refused by the Fabric guard; differently named keys emit ON |
| `literal:decimal_text` | Conditional | T-SQL type precedence implicitly converts decimal-looking text according to the compared column type |
| `literal:like_backslash` | Refused | '\' is a LIKE escape on Spark and a literal character on the target |
| `op:abs` | Conditional | parity not executed against a Fabric Warehouse |
| `op:cast` | Conditional | TRY_CAST returns NULL where Spark ANSI raises; sqlglot maps type names, and the Fabric guard refuses DECIMAL or BINARY without parameters |
| `op:ceil` | Conditional | parity not executed against a Fabric Warehouse |
| `op:coalesce` | Conditional | parity not executed against a Fabric Warehouse |
| `op:col` | Conditional | parity not executed against a Fabric Warehouse |
| `op:else` | Conditional | parity not executed against a Fabric Warehouse |
| `op:expr` | Refused | raw SQL fragments are authored in Spark SQL and are not rendered for another target |
| `op:length` | Conditional | T-SQL LEN ignores trailing spaces |
| `op:lit` | Conditional | parity not executed against a Fabric Warehouse |
| `op:lower` | Conditional | parity not executed against a Fabric Warehouse |
| `op:nvl` | Conditional | parity not executed against a Fabric Warehouse |
| `op:round` | Conditional | Spark rounds a DOUBLE half-up on its decimal representation; T-SQL ROUND over FLOAT operates on the binary floating-point value |
| `op:split` | Refused | T-SQL has no indexable SPLIT scalar function; STRING_SPLIT is a table-valued function |
| `op:substring` | Conditional | in T-SQL, a start less than or equal to 0 does not follow Spark semantics: Spark treats 0 as 1 and a negative start from the end; the Fabric guard therefore requires a literal start greater than or equal to 1 |
| `op:then` | Conditional | parity not executed against a Fabric Warehouse |
| `op:to_date` | Refused | sqlglot renders every Skifer to_date format through STR_TO_TIME, which the Fabric guard refuses |
| `op:trim` | Conditional | parity not executed against a Fabric Warehouse |
| `op:upper` | Conditional | parity not executed against a Fabric Warehouse |
| `op:when` | Conditional | parity not executed against a Fabric Warehouse |
<!-- capability-matrix:end -->

MIT — voir [LICENSE](LICENSE).
