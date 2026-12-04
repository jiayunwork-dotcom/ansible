# (c) 2026, Ansible Project
#
# This file is part of Ansible
#
# Ansible is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Ansible is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Ansible.  If not, see <http://www.gnu.org/licenses/>.

"""Tests for crash-safe batch rekey (``VaultEditor.rekey_batch`` /
``VaultEditor.recover_rekey`` and the ``ansible-vault rekey --batch-dir`` /
``ansible-vault rekey-recover`` CLI).

The tests use the repository's own AES256 format 1.1 and 1.2 fixtures::

    test/integration/targets/ansible-vault/format_1_1_AES256.yml
        header: $ANSIBLE_VAULT;1.1;AES256
    test/integration/targets/ansible-vault/format_1_2_AES256.yml
        header: $ANSIBLE_VAULT;1.2;AES256;test_vault_id

Both are encrypted with the password ``test-vault-password`` (see
``test/integration/targets/ansible-vault/vault-password``) and contain the
plaintext ``foobar\\n``.

Command usage (manual verification)::

    # Batch rekey every named file inside DIR with the old password from
    # old.pw and the new password from new.pw (existing vault options apply):
    ansible-vault rekey \\
        --vault-password-file old.pw \\
        --new-vault-password-file new.pw \\
        --batch-dir /path/to/batch \\
        format_1_1_AES256.yml format_1_2_AES256.yml

    # ...or with a new vault id (writes 1.2 headers carrying the id):
    ansible-vault rekey \\
        --vault-id test_vault_id@old.pw \\
        --new-vault-id my_new_id \\
        --ask-vault-pass \\
        --batch-dir /path/to/batch \\
        format_1_1_AES256.yml format_1_2_AES256.yml

    # While a batch is unfinished (process killed, or recovery pending),
    # viewing a batch member fails non-zero and never prints plaintext:
    ansible-vault view --vault-password-file old.pw /path/to/batch/format_1_1_AES256.yml
    # ERROR! Cannot view '...': the vault rekey batch in directory '...' is
    # incomplete. Run 'ansible-vault rekey-recover ...' before viewing ...

    # Recover an interrupted batch without any password:
    ansible-vault rekey-recover /path/to/batch
    # -> partial batch is rolled back to the verbatim old ciphertext, or a
    #    fully replaced batch is finalized as new ciphertext.

    # Without --batch-dir the classic per-file rekey behaviour is unchanged:
    ansible-vault rekey --vault-password-file old.pw \\
        --new-vault-password-file new.pw /path/to/file.yml
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ansible import errors
from ansible.parsing import vault
from ansible.parsing.vault import (
    AnsibleVaultError,
    VaultEditor,
    VaultLib,
    VaultSecret,
)
from ansible.cli.vault import VaultCLI
from ansible.utils import context_objects as co


REPO_ROOT = Path(__file__).resolve().parents[4]
VAULT_TARGET_DIR = REPO_ROOT / 'test' / 'integration' / 'targets' / 'ansible-vault'
FIXTURE_1_1 = VAULT_TARGET_DIR / 'format_1_1_AES256.yml'
FIXTURE_1_2 = VAULT_TARGET_DIR / 'format_1_2_AES256.yml'
VAULT_BIN = REPO_ROOT / 'bin' / 'ansible-vault'
LIB_DIR = REPO_ROOT / 'lib'

OLD_PASSWORD = b'test-vault-password'
OLD_PASSWORD_TEXT = 'test-vault-password'
NEW_PASSWORD = b'batch-new-password'
NEW_PASSWORD_TEXT = 'batch-new-password'
NEW_VAULT_ID = 'batch_new_id'
EXPECTED_PLAINTEXT = b'foobar\n'

pytestmark = pytest.mark.skipif(
    not vault.HAS_CRYPTOGRAPHY,
    reason='Skipping batch rekey tests because cryptography is not installed',
)


@pytest.fixture(autouse=True)
def reset_cli_global_args():
    co.GlobalCLIArgs._Singleton__instance = None
    yield
    co.GlobalCLIArgs._Singleton__instance = None


def old_editor():
    return VaultEditor(VaultLib([('default', VaultSecret(_bytes=OLD_PASSWORD))]))


def new_editor(vault_id=NEW_VAULT_ID, password=NEW_PASSWORD):
    return VaultEditor(VaultLib([(vault_id, VaultSecret(_bytes=password))]))


def copy_fixtures(batch_dir: Path, names=('format_1_1_AES256.yml', 'format_1_2_AES256.yml')):
    """Copy the repo 1.1/1.2 AES256 fixtures into batch_dir under ``names``."""
    batch_dir.mkdir(parents=True, exist_ok=True)
    sources = {
        'format_1_1_AES256.yml': FIXTURE_1_1,
        'format_1_2_AES256.yml': FIXTURE_1_2,
    }
    originals = {}
    for name in names:
        # Tests may rename the fixtures; map known names to the matching fixture.
        if name in sources:
            src = sources[name]
        elif name.endswith('_1_1.yml') or '1_1' in name:
            src = FIXTURE_1_1
        else:
            src = FIXTURE_1_2
        dest = batch_dir / name
        shutil.copyfile(src, dest)
        originals[name] = dest.read_bytes()
    return originals


def write_password_file(path: Path, password: str) -> Path:
    path.write_text(password + '\n', encoding='utf-8')
    return path


def create_interrupted_batch(batch_dir: Path, names, fail_after: str):
    """Run rekey_batch with a callback that raises after ``fail_after``."""
    editor = old_editor()

    class BatchInterrupted(Exception):
        pass

    def after_replace(name):
        if name == fail_after:
            raise BatchInterrupted('simulated process kill after replacing %s' % name)

    with pytest.raises(BatchInterrupted):
        editor.rekey_batch(
            str(batch_dir), list(names), VaultSecret(_bytes=NEW_PASSWORD),
            NEW_VAULT_ID, after_replace=after_replace,
        )
    return editor


def run_vault_cli(args, cwd=None):
    env = os.environ.copy()
    env['PYTHONPATH'] = str(LIB_DIR) + os.pathsep + env.get('PYTHONPATH', '')
    return subprocess.run(
        [sys.executable, str(VAULT_BIN), *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        env=env,
        timeout=120,
    )


# ---------------------------------------------------------------------------
# Fixture anchoring
# ---------------------------------------------------------------------------

def test_repo_fixtures_are_aes256_format_1_1_and_1_2():
    assert FIXTURE_1_1.is_file(), FIXTURE_1_1
    assert FIXTURE_1_2.is_file(), FIXTURE_1_2
    assert FIXTURE_1_1.read_bytes().splitlines()[0] == b'$ANSIBLE_VAULT;1.1;AES256'
    assert FIXTURE_1_2.read_bytes().splitlines()[0] == b'$ANSIBLE_VAULT;1.2;AES256;test_vault_id'

    editor = old_editor()
    assert editor.plaintext(str(FIXTURE_1_1)) == EXPECTED_PLAINTEXT
    assert editor.plaintext(str(FIXTURE_1_2)) == EXPECTED_PLAINTEXT


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_rekey_batch_1_1_and_1_2_fixtures_success(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml', 'format_1_2_AES256.yml']
    originals = copy_fixtures(batch_dir, names)

    for name in names:
        os.chmod(batch_dir / name, 0o640)

    editor = old_editor()
    result = editor.rekey_batch(
        str(batch_dir), names, VaultSecret(_bytes=NEW_PASSWORD), NEW_VAULT_ID
    )
    assert result is None

    # Work directory is fully cleaned up on success.
    assert not (batch_dir / vault.BATCH_WORK_DIRNAME).exists()
    assert sorted(p.name for p in batch_dir.iterdir()) == sorted(names)

    # Both files are now 1.2 AES256 carrying the new vault id and preserve mode.
    for name in names:
        path = batch_dir / name
        header = path.read_bytes().splitlines()[0]
        assert header == b'$ANSIBLE_VAULT;1.2;AES256;' + NEW_VAULT_ID.encode()
        assert (path.stat().st_mode & 0o777) == 0o640
        assert path.read_bytes() != originals[name]

    # The new password + vault id recover the original plaintext of each file.
    new_ve = new_editor()
    for name in names:
        assert new_ve.plaintext(str(batch_dir / name)) == EXPECTED_PLAINTEXT


def test_rekey_batch_without_new_vault_id_writes_format_1_1(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml', 'format_1_2_AES256.yml']
    copy_fixtures(batch_dir, names)

    editor = old_editor()
    assert editor.rekey_batch(
        str(batch_dir), names, VaultSecret(_bytes=NEW_PASSWORD), None
    ) is None

    new_ve = VaultEditor(VaultLib([('default', VaultSecret(_bytes=NEW_PASSWORD))]))
    for name in names:
        path = batch_dir / name
        assert path.read_bytes().splitlines()[0] == b'$ANSIBLE_VAULT;1.1;AES256'
        assert new_ve.plaintext(str(path)) == EXPECTED_PLAINTEXT


def test_rekey_batch_accepts_pathlike_directory(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml']
    copy_fixtures(batch_dir, names)
    editor = old_editor()
    assert editor.rekey_batch(batch_dir, names, VaultSecret(_bytes=NEW_PASSWORD)) is None
    assert VaultEditor(VaultLib([('default', VaultSecret(_bytes=NEW_PASSWORD))])) \
        .plaintext(str(batch_dir / names[0])) == EXPECTED_PLAINTEXT


def test_after_replace_called_in_order_after_each_swap(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['a_1_1.yml', 'b_1_2.yml', 'c_1_1.yml']
    originals = copy_fixtures(batch_dir, names)

    events = []

    def after_replace(name):
        index = names.index(name)
        events.append(name)
        # While the callback for name[i] runs, every later member must still be
        # the complete original ciphertext (the next file is not touched yet).
        for later in names[index + 1:]:
            assert (batch_dir / later).read_bytes() == originals[later], \
                'later file %s changed before its turn' % later
        # The replaced file is already complete new ciphertext.
        assert vault.is_encrypted((batch_dir / name).read_bytes())

    editor = old_editor()
    editor.rekey_batch(
        str(batch_dir), names, VaultSecret(_bytes=NEW_PASSWORD),
        NEW_VAULT_ID, after_replace=after_replace,
    )
    assert events == names

    new_ve = new_editor()
    for name in names:
        assert new_ve.plaintext(str(batch_dir / name)) == EXPECTED_PLAINTEXT


# ---------------------------------------------------------------------------
# Validation and whole-batch rejection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('directory_factory, expected', [
    (lambda p: p / 'does-not-exist', 'does not exist or is not a directory'),
])
def test_rekey_batch_missing_directory(tmp_path, directory_factory, expected):
    editor = old_editor()
    with pytest.raises(AnsibleVaultError, match=expected):
        editor.rekey_batch(str(directory_factory(tmp_path)), ['a.yml'],
                           VaultSecret(_bytes=NEW_PASSWORD))


def test_rekey_batch_directory_must_be_directory(tmp_path):
    not_a_dir = tmp_path / 'a-file'
    not_a_dir.write_text('not a directory')
    editor = old_editor()
    with pytest.raises(AnsibleVaultError, match='not a directory'):
        editor.rekey_batch(str(not_a_dir), ['a.yml'], VaultSecret(_bytes=NEW_PASSWORD))
    with pytest.raises(AnsibleVaultError, match='not a directory'):
        editor.recover_rekey(str(not_a_dir))


@pytest.mark.parametrize('bad_names, match', [
    ([], 'non-empty'),
    ('format_1_1_AES256.yml', 'list of file name'),
    ([b'format_1_1_AES256.yml'], 'strings'),
    ([''], 'must not be empty'),
    (['format_1_1_AES256.yml', 'format_1_1_AES256.yml'], 'Duplicate'),
    (['subdir/format_1_1_AES256.yml'], 'path separators'),
    (['-'], 'valid batch file name'),
    (['.'], 'valid batch file name'),
    (['..'], 'valid batch file name'),
    ([123], 'strings'),
    (['format_1_1_AES256.yml', None], 'strings'),
])
def test_rekey_batch_rejects_invalid_names(tmp_path, bad_names, match):
    batch_dir = tmp_path / 'batch'
    copy_fixtures(batch_dir)
    editor = old_editor()
    with pytest.raises(AnsibleVaultError, match=match):
        editor.rekey_batch(str(batch_dir), bad_names, VaultSecret(_bytes=NEW_PASSWORD))


def test_rekey_batch_rejects_missing_and_non_regular_entries(tmp_path):
    batch_dir = tmp_path / 'batch'
    copy_fixtures(batch_dir)
    (batch_dir / 'a-subdir').mkdir()
    editor = old_editor()

    with pytest.raises(AnsibleVaultError, match='does not exist'):
        editor.rekey_batch(
            str(batch_dir), ['missing.yml'], VaultSecret(_bytes=NEW_PASSWORD)
        )
    with pytest.raises(AnsibleVaultError, match='not an ordinary regular file'):
        editor.rekey_batch(
            str(batch_dir), ['a-subdir'], VaultSecret(_bytes=NEW_PASSWORD)
        )


def test_rekey_batch_rejects_symlinks(tmp_path):
    batch_dir = tmp_path / 'batch'
    copy_fixtures(batch_dir, ['real_1_1.yml'])
    os.symlink(batch_dir / 'real_1_1.yml', batch_dir / 'link.yml')

    editor = old_editor()
    with pytest.raises(AnsibleVaultError, match='symbolic link'):
        editor.rekey_batch(str(batch_dir), ['link.yml'],
                           VaultSecret(_bytes=NEW_PASSWORD))
    # The symlink target must be untouched.
    assert (batch_dir / 'real_1_1.yml').read_bytes() == FIXTURE_1_1.read_bytes()


def test_rekey_batch_rejects_hardlinks(tmp_path):
    batch_dir = tmp_path / 'batch'
    copy_fixtures(batch_dir, ['orig_1_1.yml'])
    os.link(str(batch_dir / 'orig_1_1.yml'), str(batch_dir / 'hard.yml'))
    assert os.lstat(batch_dir / 'hard.yml').st_nlink > 1

    editor = old_editor()
    with pytest.raises(AnsibleVaultError, match='hard link'):
        editor.rekey_batch(str(batch_dir), ['hard.yml'],
                           VaultSecret(_bytes=NEW_PASSWORD))
    assert (batch_dir / 'orig_1_1.yml').read_bytes() == FIXTURE_1_1.read_bytes()


def test_rekey_batch_rejects_bad_old_password_without_touching_files(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml', 'format_1_2_AES256.yml']
    originals = copy_fixtures(batch_dir, names)

    wrong_editor = VaultEditor(VaultLib([('default', VaultSecret(_bytes=b'not-the-password'))]))
    with pytest.raises(AnsibleVaultError, match='could not be decrypted'):
        wrong_editor.rekey_batch(str(batch_dir), names,
                                 VaultSecret(_bytes=NEW_PASSWORD))

    for name in names:
        assert (batch_dir / name).read_bytes() == originals[name]
    # No work state is created for a whole-batch preflight failure.
    assert not (batch_dir / vault.BATCH_WORK_DIRNAME).exists()


def test_rekey_batch_rejects_empty_new_secret(tmp_path):
    batch_dir = tmp_path / 'batch'
    copy_fixtures(batch_dir)
    editor = old_editor()
    with pytest.raises(AnsibleVaultError):
        editor.rekey_batch(str(batch_dir), ['format_1_1_AES256.yml'],
                           VaultSecret(_bytes=b''))
    assert (batch_dir / 'format_1_1_AES256.yml').read_bytes() == FIXTURE_1_1.read_bytes()


def test_rekey_batch_rejects_non_callable_callback(tmp_path):
    batch_dir = tmp_path / 'batch'
    copy_fixtures(batch_dir)
    editor = old_editor()
    with pytest.raises(AnsibleVaultError, match='after_replace must be callable'):
        editor.rekey_batch(str(batch_dir), ['format_1_1_AES256.yml'],
                           VaultSecret(_bytes=NEW_PASSWORD), after_replace='not-callable')


# ---------------------------------------------------------------------------
# Pending batch / locking / view guard
# ---------------------------------------------------------------------------

def test_pending_batch_rejects_new_batch_and_blocks_view(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml', 'format_1_2_AES256.yml']
    copy_fixtures(batch_dir, names)

    create_interrupted_batch(batch_dir, names, fail_after=names[0])
    work_dir = batch_dir / vault.BATCH_WORK_DIRNAME
    assert (work_dir / vault.BATCH_STATE_FILENAME).is_file()

    editor = old_editor()
    with pytest.raises(AnsibleVaultError, match='unfinished'):
        editor.rekey_batch(str(batch_dir), names, VaultSecret(_bytes=NEW_PASSWORD))

    with pytest.raises(AnsibleVaultError, match='incomplete'):
        editor.plaintext(str(batch_dir / names[0]))

    # A non-member file in the same directory is not blocked.
    other = batch_dir / 'other.yml'
    shutil.copyfile(FIXTURE_1_1, other)
    assert editor.plaintext(str(other)) == EXPECTED_PLAINTEXT


def test_batch_lock_excludes_concurrent_batch_and_recovery(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml']
    copy_fixtures(batch_dir, names)
    work_dir = batch_dir / vault.BATCH_WORK_DIRNAME
    work_dir.mkdir()
    lock_path = work_dir / vault.BATCH_LOCK_FILENAME
    lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        editor = old_editor()
        with pytest.raises(AnsibleVaultError, match='already running'):
            editor.rekey_batch(str(batch_dir), names, VaultSecret(_bytes=NEW_PASSWORD))
        with pytest.raises(AnsibleVaultError, match='already running'):
            editor.recover_rekey(str(batch_dir))
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # With the lock released, recovery of the stale empty workspace is a no-op
    # success and leaves the target file untouched.
    editor = old_editor()
    assert editor.recover_rekey(str(batch_dir)) is None
    assert (batch_dir / names[0]).read_bytes() == FIXTURE_1_1.read_bytes()
    assert not work_dir.exists()


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------

def test_recover_without_pending_batch_is_success_and_untouched(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml', 'format_1_2_AES256.yml']
    originals = copy_fixtures(batch_dir, names)

    editor = old_editor()
    assert editor.recover_rekey(str(batch_dir)) is None
    assert editor.recover_rekey(str(batch_dir)) is None
    for name in names:
        assert (batch_dir / name).read_bytes() == originals[name]
    assert not (batch_dir / vault.BATCH_WORK_DIRNAME).exists()


def test_recover_rolls_back_partial_batch_verbatim(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['a_1_1.yml', 'b_1_2.yml', 'c_1_1.yml']
    originals = copy_fixtures(batch_dir, names)

    editor = create_interrupted_batch(batch_dir, names, fail_after=names[0])
    work_dir = batch_dir / vault.BATCH_WORK_DIRNAME

    # Work files contain only ciphertext/metadata: no plaintext or passwords.
    for root, _dirs, files in os.walk(work_dir):
        for filename in files:
            data = (Path(root) / filename).read_bytes()
            assert b'foobar' not in data, 'plaintext written to work file %s' % filename
            assert NEW_PASSWORD not in data, 'password written to work file %s' % filename
            assert OLD_PASSWORD not in data, 'old password written to work file %s' % filename

    assert editor.recover_rekey(str(batch_dir)) is None

    # The whole batch is back to the exact original old ciphertext, byte for byte.
    for name in names:
        current = (batch_dir / name).read_bytes()
        assert current == originals[name], '%s was not restored verbatim' % name
        assert current.splitlines()[0] == originals[name].splitlines()[0]
        assert (batch_dir / name).stat().st_mode & 0o777 == 0o644

    assert not work_dir.exists()

    # Old password + vault id read the original plaintext of every member.
    for name in names:
        assert editor.plaintext(str(batch_dir / name)) == EXPECTED_PLAINTEXT

    # Recovery is idempotent once the batch is gone.
    assert editor.recover_rekey(str(batch_dir)) is None


def test_recover_commits_fully_replaced_batch(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml', 'format_1_2_AES256.yml']
    copy_fixtures(batch_dir, names)

    # Interrupt the callback after the LAST file: every target is already the
    # complete new ciphertext, but the batch journal/work dir remains.
    create_interrupted_batch(batch_dir, names, fail_after=names[-1])
    work_dir = batch_dir / vault.BATCH_WORK_DIRNAME
    assert work_dir.is_dir()

    editor = old_editor()
    assert editor.recover_rekey(str(batch_dir)) is None
    assert not work_dir.exists()

    # Recovery finalized the new state: new password + vault id read plaintext.
    new_ve = new_editor()
    for name in names:
        path = batch_dir / name
        assert path.read_bytes().splitlines()[0] == \
            b'$ANSIBLE_VAULT;1.2;AES256;' + NEW_VAULT_ID.encode()
        assert new_ve.plaintext(str(path)) == EXPECTED_PLAINTEXT


def test_recover_resumes_same_direction_after_kill_during_recovery(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['a_1_1.yml', 'b_1_2.yml', 'c_1_1.yml']
    originals = copy_fixtures(batch_dir, names)

    editor = create_interrupted_batch(batch_dir, names, fail_after=names[0])
    work_dir = batch_dir / vault.BATCH_WORK_DIRNAME

    real_write_state = VaultEditor._batch_write_state
    call_count = {'n': 0}

    class KillDuringRecovery(Exception):
        pass

    def flaky_write_state(self, work, state):
        call_count['n'] += 1
        # Kill while journaling progress for the second member of rollback.
        if call_count['n'] == 3:
            raise KillDuringRecovery('simulated kill after recovery wrote targets')
        return real_write_state(self, work, state)

    with patch.object(VaultEditor, '_batch_write_state', flaky_write_state):
        with pytest.raises(KillDuringRecovery):
            editor.recover_rekey(str(batch_dir))

    # The direction decision was persisted before any target write.
    state = json.loads((work_dir / vault.BATCH_STATE_FILENAME).read_text())
    assert state['recovery_direction'] == 'rollback'
    # The first replaced target was already restored to the verbatim old bytes.
    assert (batch_dir / names[0]).read_bytes() == originals[names[0]]
    assert work_dir.exists()

    # Retry must complete the same rollback direction.
    assert editor.recover_rekey(str(batch_dir)) is None
    for name in names:
        assert (batch_dir / name).read_bytes() == originals[name]
    assert not work_dir.exists()
    assert editor.plaintext(str(batch_dir / names[0])) == EXPECTED_PLAINTEXT


def test_recover_rejects_missing_directory(tmp_path):
    editor = old_editor()
    with pytest.raises(AnsibleVaultError, match='does not exist or is not a directory'):
        editor.recover_rekey(str(tmp_path / 'nope'))


# ---------------------------------------------------------------------------
# In-process CLI wiring
# ---------------------------------------------------------------------------

def test_cli_rekey_batch_dispatches_to_rekey_batch(tmp_path):
    batch_dir = tmp_path / 'batch'
    batch_dir.mkdir()
    write_password_file(batch_dir / 'new.pw', NEW_PASSWORD_TEXT)

    secret = VaultSecret(_bytes=OLD_PASSWORD)
    with patch.object(
        VaultCLI, 'setup_vault_secrets', return_value=[('default', secret)]
    ), patch('ansible.cli.vault.VaultEditor') as mock_editor_cls:
        cli = VaultCLI([
            'ansible-vault', 'rekey',
            '--batch-dir', str(batch_dir),
            '--vault-password-file', str(batch_dir / 'old.pw'),
            '--new-vault-password-file', str(batch_dir / 'new.pw'),
            'a.yml', 'b.yml',
        ])
        cli.run()

    mock_editor_cls.return_value.rekey_batch.assert_called_once()
    args, kwargs = mock_editor_cls.return_value.rekey_batch.call_args
    assert args[0] == str(batch_dir)
    # context.CLIARGS freezes parsed lists into tuples.
    assert list(args[1]) == ['a.yml', 'b.yml']
    assert args[2] is secret
    assert 'after_replace' not in kwargs


def test_cli_rekey_batch_requires_at_least_one_name(tmp_path):
    batch_dir = tmp_path / 'batch'
    batch_dir.mkdir()
    write_password_file(batch_dir / 'new.pw', NEW_PASSWORD_TEXT)
    cli = VaultCLI([
        'ansible-vault', 'rekey',
        '--batch-dir', str(batch_dir),
        '--vault-password-file', str(batch_dir / 'old.pw'),
        '--new-vault-password-file', str(batch_dir / 'new.pw'),
    ])
    with pytest.raises(errors.AnsibleOptionsError, match='at least one file name'):
        cli.run()


def test_cli_rekey_recover_dispatches_without_secrets(tmp_path):
    batch_dir = tmp_path / 'batch'
    batch_dir.mkdir()
    with patch('ansible.cli.vault.VaultEditor') as mock_editor_cls:
        cli = VaultCLI(['ansible-vault', 'rekey-recover', str(batch_dir)])
        cli.run()
    mock_editor_cls.return_value.recover_rekey.assert_called_once_with(str(batch_dir))


def test_cli_view_blocked_in_process_raises_and_prints_no_plaintext(tmp_path, capsys):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml', 'format_1_2_AES256.yml']
    copy_fixtures(batch_dir, names)
    create_interrupted_batch(batch_dir, names, fail_after=names[0])
    write_password_file(batch_dir / 'old.pw', OLD_PASSWORD_TEXT)

    cli = VaultCLI([
        'ansible-vault', 'view', str(batch_dir / names[0]),
        '--vault-password-file', str(batch_dir / 'old.pw'),
    ])
    with patch.object(
        VaultCLI, 'setup_vault_secrets',
        return_value=[('default', VaultSecret(_bytes=OLD_PASSWORD))],
    ):
        with pytest.raises(AnsibleVaultError, match='incomplete'):
            cli.run()

    captured = capsys.readouterr()
    assert EXPECTED_PLAINTEXT.decode().strip() not in captured.out
    assert EXPECTED_PLAINTEXT.decode().strip() not in captured.err


# ---------------------------------------------------------------------------
# Real CLI subprocess (exit codes + stream contents)
# ---------------------------------------------------------------------------

def test_subprocess_cli_batch_rekey_then_view_with_new_password(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml', 'format_1_2_AES256.yml']
    copy_fixtures(batch_dir, names)
    old_pw = write_password_file(tmp_path / 'old.pw', OLD_PASSWORD_TEXT)
    new_pw = write_password_file(tmp_path / 'new.pw', NEW_PASSWORD_TEXT)

    result = run_vault_cli([
        'rekey', '--batch-dir', str(batch_dir),
        '--vault-password-file', str(old_pw),
        '--new-vault-password-file', str(new_pw),
        *names,
    ])
    assert result.returncode == 0, result.stderr.decode()
    assert b'Batch rekey successful' in result.stderr

    for name in names:
        assert (batch_dir / name).read_bytes().splitlines()[0] == \
            b'$ANSIBLE_VAULT;1.1;AES256'

    view = run_vault_cli([
        'view', '--vault-password-file', str(new_pw), str(batch_dir / names[0]),
    ])
    assert view.returncode == 0, view.stderr.decode()
    assert b'foobar' in view.stdout

    view2 = run_vault_cli([
        'view', '--vault-password-file', str(new_pw), str(batch_dir / names[1]),
    ])
    assert view2.returncode == 0, view2.stderr.decode()
    assert b'foobar' in view2.stdout

    # Old password no longer decrypts the rekeyed files.
    old_view = run_vault_cli([
        'view', '--vault-password-file', str(old_pw), str(batch_dir / names[0]),
    ])
    assert old_view.returncode != 0
    assert b'foobar' not in old_view.stdout


def test_subprocess_cli_view_block_then_recover_restores_verbatim(tmp_path):
    batch_dir = tmp_path / 'batch'
    names = ['format_1_1_AES256.yml', 'format_1_2_AES256.yml']
    originals = copy_fixtures(batch_dir, names)
    create_interrupted_batch(batch_dir, names, fail_after=names[0])
    old_pw = write_password_file(tmp_path / 'old.pw', OLD_PASSWORD_TEXT)

    view = run_vault_cli([
        'view', '--vault-password-file', str(old_pw), str(batch_dir / names[0]),
    ])
    assert view.returncode != 0
    assert b'foobar' not in view.stdout
    assert b'foobar' not in view.stderr
    assert b'incomplete' in view.stderr
    assert b'rekey-recover' in view.stderr

    recover = run_vault_cli(['rekey-recover', str(batch_dir)])
    assert recover.returncode == 0, recover.stderr.decode()

    for name in names:
        assert (batch_dir / name).read_bytes() == originals[name]
    assert not (batch_dir / vault.BATCH_WORK_DIRNAME).exists()

    view_after = run_vault_cli([
        'view', '--vault-password-file', str(old_pw), str(batch_dir / names[0]),
    ])
    assert view_after.returncode == 0, view_after.stderr.decode()
    assert b'foobar' in view_after.stdout

    # Recovery with nothing pending is successful and idempotent.
    again = run_vault_cli(['rekey-recover', str(batch_dir)])
    assert again.returncode == 0, again.stderr.decode()
    for name in names:
        assert (batch_dir / name).read_bytes() == originals[name]


def test_subprocess_cli_rekey_batch_without_names_fails(tmp_path):
    batch_dir = tmp_path / 'batch'
    batch_dir.mkdir()
    new_pw = write_password_file(tmp_path / 'new.pw', NEW_PASSWORD_TEXT)
    old_pw = write_password_file(tmp_path / 'old.pw', OLD_PASSWORD_TEXT)

    result = run_vault_cli([
        'rekey', '--batch-dir', str(batch_dir),
        '--vault-password-file', str(old_pw),
        '--new-vault-password-file', str(new_pw),
    ])
    assert result.returncode != 0
    assert b'at least one file name' in result.stderr


def test_subprocess_cli_rekey_recover_missing_directory_fails(tmp_path):
    result = run_vault_cli(['rekey-recover', str(tmp_path / 'missing')])
    assert result.returncode != 0
    assert b'does not exist or is not a directory' in result.stderr


def test_subprocess_cli_plain_rekey_without_batch_dir_unchanged(tmp_path):
    source = tmp_path / 'plain.yml'
    shutil.copyfile(FIXTURE_1_1, source)
    old_pw = write_password_file(tmp_path / 'old.pw', OLD_PASSWORD_TEXT)
    new_pw = write_password_file(tmp_path / 'new.pw', NEW_PASSWORD_TEXT)

    rekey = run_vault_cli([
        'rekey', '--vault-password-file', str(old_pw),
        '--new-vault-password-file', str(new_pw), str(source),
    ])
    assert rekey.returncode == 0, rekey.stderr.decode()

    view = run_vault_cli([
        'view', '--vault-password-file', str(new_pw), str(source),
    ])
    assert view.returncode == 0, view.stderr.decode()
    assert b'foobar' in view.stdout
