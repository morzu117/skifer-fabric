# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- Plan 48.8: stateful SQLite/sqlglot conformance emulator with internal-cursor leak checks,
  connector-specific faulty variants, 24 compiler goldens and a generated Fabric capability
  table, plus a fully collected but opt-in real-Warehouse suite covering H1-H6 and H10-H11.
  The offline suite proves no Fabric behavior; one pre-transaction-guard mutation variant exposes
  a shared-kit gap, and the copied 23-case Spark reference intentionally fails loudly for the
  newer twenty-fourth case rather than weakening parity.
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
