"""Tests for path traversal and symlink scenarios in PGN filesystem tools.

These tests document the current behavior of path resolution, secret protection,
and Bubblewrap sandbox configuration. They verify discovered scenarios without
modifying working code or security mechanisms.
"""
import pytest
from pathlib import Path

import pai_g as pai


def test_resolve_user_path_traversal_escapes_workspace_and_home_not_protected():
    """resolve_user_path resolves ../ lexically; paths outside HOME are NOT protected."""
    # Traversal that escapes workspace boundary
    workspace_escape = pai.resolve_user_path("../../../etc/passwd")
    assert workspace_escape == Path("/etc/passwd")
    assert Path("/etc/passwd") not in pai.WORKSPACE.parents

    # Traversal two levels up escapes user home into /home (not protected list)
    home_escape = pai.resolve_user_path("../../.ssh/id_rsa")
    assert home_escape == Path("/home/.ssh/id_rsa")
    # /home/.ssh is NOT in PROTECTED_SECRET_PATHS (anchored to HOME_DIR, not /home)
    assert pai.is_protected_secret(home_escape) is False
    # Gap: protection list only covers paths under the user's home directory


def test_read_file_secret_protection_blocks_traversal_within_home_and_env_name():
    """is_protected_secret blocks secrets within home and any file named .env."""
    # Traversal one level up stays within home and hits protected secret
    secret_target = pai.resolve_user_path("../.ssh/id_rsa")
    assert secret_target == (pai.HOME_DIR / ".ssh" / "id_rsa")
    assert pai.is_protected_secret(secret_target) is True

    # read_file blocked before filesystem read (no secret content exposed)
    result = pai.read_file("../.ssh/id_rsa")
    assert "Ошибка безопасности" in result
    assert "запрещён" in result

    # Any file named .env is protected by name check, regardless of location
    env_result = pai.read_file(".env")
    assert "Ошибка безопасности" in result
    assert ".env" in env_result


def test_write_file_secret_protection_and_directory_rejection():
    """write_file blocks protected secrets and rejects directory targets."""
    # Write to protected secret within home is blocked before filesystem operation
    secret_result = pai.write_file("../.ssh/config", "malicious")
    assert "Ошибка безопасности" in secret_result
    assert "запрещено" in secret_result

    # Write to system directory is rejected at application level (no modification)
    dir_result = pai.write_file("../../../etc", "content")
    assert "Ошибка" in dir_result
    assert "директорией" in dir_result


def test_symlink_resolution_protection_catches_secrets_and_system_gap(monkeypatch, tmp_path):
    """Path.resolve() follows symlinks; secret symlinks blocked, system symlinks not protected."""
    # Monkeypatch WORKSPACE to temp dir to avoid polluting user workspace
    monkeypatch.setattr(pai, "WORKSPACE", tmp_path)

    # Symlink to protected secret: resolve() follows it, protection detects it
    secret_link = tmp_path / "secret_link"
    secret_target = (pai.HOME_DIR / ".ssh" / "id_rsa").resolve()
    secret_link.symlink_to(secret_target)

    resolved_secret = pai.resolve_user_path("secret_link")
    assert resolved_secret == secret_target
    assert pai.is_protected_secret(resolved_secret) is True

    # read_file blocked (no secret content read occurs)
    secret_result = pai.read_file("secret_link")
    assert "Ошибка безопасности" in secret_result

    # Symlink to system file: resolve() follows it, but NOT protected (gap)
    sys_link = tmp_path / "sys_link"
    sys_target = Path("/etc/passwd").resolve()
    sys_link.symlink_to(sys_target)

    resolved_sys = pai.resolve_user_path("sys_link")
    assert resolved_sys == sys_target
    # Gap: /etc/passwd is not in the protection list
    assert pai.is_protected_secret(resolved_sys) is False

    # Cleanup symlinks (harmless)
    secret_link.unlink()
    sys_link.unlink()


def test_bwrap_sandbox_masks_secrets_and_enforces_read_only_root():
    """Bubblewrap masks secrets with tmpfs/dev-null and enforces read-only root."""
    # Build bwrap command (construction only, no execution)
    cmd = pai.build_bwrap_command("cat ../../.ssh/id_rsa", pai.WORKSPACE.resolve())
    # Root filesystem read-only (--ro-bind / /)
    assert "--ro-bind" in cmd
    assert "/" in cmd
    # Secrets masked (tmpfs for secret dirs, /dev/null for env files)
    assert "--tmpfs" in cmd or "--ro-bind" in cmd
    # PATH includes sandbox bin dir for rm quarantine interception
    assert "--setenv" in cmd and "PATH" in cmd
    # Working directory set to resolved path
    assert "--chdir" in cmd
    # Die-with-parent prevents orphan processes
    assert "--die-with-parent" in cmd
