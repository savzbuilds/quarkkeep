"""Standard library sqlite3 WAL repositories for the shared gateway database.

Two tables live in one WAL-mode SQLite file, both matching their DDL in
``contracts/``:

* ``tool_audit_log`` — :mod:`quarkkeep_py.audit.repository`, the interception
  audit trail written on every policy decision.
* ``tool_approvals`` — :mod:`quarkkeep_py.audit.approvals`, the human-in-the-loop
  tickets raised for ``require_approval`` outcomes and decided by operators.
"""
