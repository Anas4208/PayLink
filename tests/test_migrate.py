"""Tests for the migration runner's rules.

No database: these cover discovery, ordering, the checksum and the history
checks, which is where a mistake costs the most (a renamed or edited migration
that the runner would otherwise apply twice or silently skip).
"""

from __future__ import annotations

import pytest

from scripts.migrate import (
    Applied,
    MigrationError,
    check_history,
    checksum_of,
    discover,
    pending,
)

HEADER = "-- test migration\n"


def write(directory, name: str, body: str = "SELECT 1;\n") -> None:
    (directory / name).write_text(HEADER + body, encoding="utf-8")


def applied_from(migration) -> Applied:
    return Applied(filename=migration.filename, checksum=migration.checksum, applied_at=None)


def test_discovers_the_real_migrations_in_version_order():
    versions = [migration.version for migration in discover()]
    assert versions == sorted(versions)
    assert "0001" in versions


def test_applies_in_version_order_not_filename_order(tmp_path):
    write(tmp_path, "0010_ten.sql")
    write(tmp_path, "0009_nine.sql")
    write(tmp_path, "0002_two.sql")
    assert [m.version for m in discover(tmp_path)] == ["0002", "0009", "0010"]


def test_rejects_a_name_without_a_zero_padded_version(tmp_path):
    write(tmp_path, "10_ten.sql")
    with pytest.raises(MigrationError, match="NNNN_lower_snake_case"):
        discover(tmp_path)


def test_rejects_two_files_with_the_same_version(tmp_path):
    write(tmp_path, "0002_wallet_limits.sql")
    write(tmp_path, "0002_fee_rules.sql")
    with pytest.raises(MigrationError, match="both use version 0002"):
        discover(tmp_path)


def test_rejects_a_file_that_opens_its_own_transaction(tmp_path):
    write(tmp_path, "0002_wallet_limits.sql", "BEGIN;\nSELECT 1;\nCOMMIT;\n")
    with pytest.raises(MigrationError, match="must not start or end one"):
        discover(tmp_path)


def test_allows_a_commented_transaction_control(tmp_path):
    write(tmp_path, "0002_wallet_limits.sql", "-- BEGIN;\nSELECT 1;\n")
    assert discover(tmp_path)[0].version == "0002"


def test_checksum_ignores_line_endings_but_not_content():
    assert checksum_of(b"SELECT 1;\r\n") == checksum_of(b"SELECT 1;\n")
    assert checksum_of(b"SELECT 1;\n") != checksum_of(b"SELECT 2;\n")


def test_check_history_accepts_the_files_it_applied(tmp_path):
    write(tmp_path, "0002_two.sql")
    migrations = discover(tmp_path)
    check_history({m.version: applied_from(m) for m in migrations}, migrations)


def test_check_history_refuses_a_file_that_changed_after_it_was_applied(tmp_path):
    write(tmp_path, "0002_two.sql")
    migrations = discover(tmp_path)
    applied = {m.version: applied_from(m) for m in migrations}
    write(tmp_path, "0002_two.sql", "SELECT 2;\n")
    with pytest.raises(MigrationError, match="changed after it was applied"):
        check_history(applied, discover(tmp_path))


def test_check_history_refuses_an_applied_file_that_is_gone(tmp_path):
    write(tmp_path, "0002_two.sql")
    migrations = discover(tmp_path)
    applied = {m.version: applied_from(m) for m in migrations}
    with pytest.raises(MigrationError, match="no file with that version"):
        check_history(applied, [])


def test_pending_lists_only_the_versions_that_are_not_applied(tmp_path):
    write(tmp_path, "0002_two.sql")
    write(tmp_path, "0003_three.sql")
    migrations = discover(tmp_path)
    applied = {migrations[0].version: applied_from(migrations[0])}
    assert [m.version for m in pending(applied, migrations)] == ["0003"]
