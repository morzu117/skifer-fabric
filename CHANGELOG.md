# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- Plan 48.8 re-development: hardened the SQLite/sqlglot emulator with explicit schemas,
  case-sensitive names, cross-database write refusal, named catalog predicates, type facets and
  complete batch execution. Every shared-kit control now has a biting faulty variant or an
  explicit motivated exemption, including pre-refusal mutation, failed-overwrite preservation,
  COMMIT failure, error-path cursor leaks and append facets. The opt-in Warehouse suite now fails
  on incomplete configuration, uses Microsoft Entra connection strings only, isolates every test,
  sweeps stale schemas, and records synchronized H2/H10 observations while strengthening H3, H4
  and H11. The offline suite still proves no Fabric behavior; the Spark fixture hash is only an
  integrity guard and a missing reference case still fails loudly rather than weakening parity.
- Plan 48.7: hardened byte-preserving view and table publication with an exact `DB_NAME()` guard,
  transaction-depth checks around connector transactions, commit-safe warnings, uncertain-outcome
  rollback diagnostics, named orphan-cleanup notes, full append type-detail comparison, escaped
  `sp_rename` literals, and differential T-SQL validation tests. Overwrite replaces the object
  rather than preserving its permissions or properties; H1-H3, H11, and both declared write modes
  remain unproved until the real Warehouse run in 48.9.
- Plan 48.6: literal one-to-three-part name resolution, parameterized Fabric
  `INFORMATION_SCHEMA` reads with an exact Python-side case check, shared pipeline compile and
  execution delegation, and offline tests for validation, cursor ownership and failure cleanup.
  Writes remain disabled and cross-database catalog access has not been run against Fabric.
- Plan 48.5: borrowed-connection Fabric execution, native cursor ownership transfer, bounded row
  reads hardened against driver over-return, lazy semantic runtime construction, and programmed
  offline DB-API contract tests with driver-like cursor release failures. The one-live-result
  connection constraint is documented. Catalog and publication remain deferred, and no real
  Fabric Warehouse execution has occurred.
- Plan 48.4: repository skeleton, setuptools packaging, optional DB-API driver extras,
  import-boundary tests, CI and token-based PyPI/TestPyPI workflows. No real Fabric Warehouse
  execution has occurred and no Fabric capability is Supported.
