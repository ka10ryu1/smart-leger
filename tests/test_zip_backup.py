"""引っ越し・復旧用 ZIP バックアップの作成テスト（架空データのみ）"""

from __future__ import annotations

import json
import os
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable

import pytest

from smart_ledger.services import zip_archive
from smart_ledger.services.zip_archive import ArchiveError, create_backup, file_sha256, load_config_isolated
from smart_ledger.services.zip_restore import restore_archive
from tests.conftest import ArchivePc

pytestmark = pytest.mark.usefixtures('no_repo_ledger')  # 実データの正本を置き換えない

NOW = datetime(2026, 12, 20, 10, 30, 0)


def backup(pc: ArchivePc, output: Path, include_env: bool = False) -> zip_archive.ArchiveResult:
    """pc の有効な設定でバックアップを作る

    Args:
        pc: バックアップする PC
        output: 出力先フォルダ
        include_env: .env を含めるか
    """
    config = load_config_isolated(pc.root / '.env')
    return create_backup(config, output, pc.root, include_env=include_env, now=NOW)


def test_backup_and_restore_round_trip_keeps_content_and_hashes(
    make_pc: Callable[..., ArchivePc], tmp_path: Path
) -> None:
    """ZIP の manifest に論理パスとハッシュだけを記録し、別の PC に復元すると正本と世代が同じ内容になる

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
    """
    old = make_pc('old')
    (old.root / '.env').write_text('TYPESAFE_API_KEY=dummy-secret-key\n', encoding='utf-8')
    output = tmp_path / 'usb'
    output.mkdir()
    result = backup(old, output)

    assert result.path == output / 'smart-ledger-backup_20261220_103000.zip'
    assert sorted(path.name for path in output.iterdir()) == [result.path.name]  # .partial は残らない
    generations = sorted(old.backup_dir.iterdir())
    with zipfile.ZipFile(result.path) as zf:
        manifest_text = zf.read('manifest.json').decode('utf-8')
        names = sorted(zf.namelist())

    manifest = json.loads(manifest_text)
    assert names == sorted(['manifest.json', 'household.xlsx', *(f'backup/{path.name}' for path in generations)])
    assert manifest['app'] == 'smart-ledger'
    assert manifest['format_version'] == 1
    assert manifest['excel_stem'] == 'household'
    hashes = {item['path']: item['sha256'] for item in manifest['files']}
    assert hashes['household.xlsx'] == file_sha256(old.excel_path)
    assert str(tmp_path) not in manifest_text  # 旧 PC の絶対パス(ユーザー名を含む)を残さない
    assert 'dummy-secret-key' not in ' '.join(result.notes)

    new = make_pc('new', memo=None)
    restored = restore_archive(result.path, new.root, now=NOW)

    assert restored.path == new.excel_path
    assert file_sha256(new.excel_path) == file_sha256(old.excel_path)
    assert [file_sha256(path) for path in sorted(new.backup_dir.iterdir())] == [file_sha256(p) for p in generations]
    assert [path.name for path in sorted(new.backup_dir.iterdir())] == [path.name for path in generations]


@pytest.mark.parametrize('include_env', [False, True])
def test_backup_includes_env_only_when_requested(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, include_env: bool
) -> None:
    """.env は明示したときだけ含め、どちらでも ZIP が暗号化されないことを案内する

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
        include_env: .env を含めるか
    """
    pc = make_pc('old')
    (pc.root / '.env').write_text('TYPESAFE_API_KEY=dummy-secret-key\n', encoding='utf-8')
    result = backup(pc, tmp_path, include_env=include_env)
    with zipfile.ZipFile(result.path) as zf:
        assert ('.env' in zf.namelist()) is include_env

    notes = '\n'.join(result.notes)
    assert 'ZIP は暗号化されていません' in notes
    assert ('設定し直してください' in notes) is not include_env
    assert 'dummy-secret-key' not in notes


def test_backup_without_ledger_fails_and_creates_nothing(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """正本が無ければ中断し、空の正本も ZIP も作らない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
    """
    pc = make_pc('old', memo=None)
    output = tmp_path / 'usb'
    output.mkdir()
    with pytest.raises(ArchiveError, match='正本が見つかりません'):
        backup(pc, output)

    assert not pc.excel_path.exists()
    assert list(output.iterdir()) == []


def test_backup_with_broken_ledger_fails_and_writes_nothing(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """正本が Excel として読めなければ中断し、出力先に何も残さない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
    """
    pc = make_pc('old')
    pc.excel_path.write_bytes(b'broken')
    output = tmp_path / 'usb'
    output.mkdir()
    with pytest.raises(ArchiveError, match='正本の Excel を開けません'):
        backup(pc, output)

    assert list(output.iterdir()) == []


def test_backup_rejects_missing_output_and_app_folder(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """出力先が無い、またはアプリのフォルダの中なら中断する

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
    """
    pc = make_pc('old')
    with pytest.raises(ArchiveError, match='出力先のフォルダがありません'):
        backup(pc, tmp_path / 'missing')

    with pytest.raises(ArchiveError, match='アプリのフォルダの中'):
        backup(pc, pc.root / 'data')


@pytest.mark.skipif(os.name == 'nt' or os.geteuid() == 0, reason='POSIX の権限で書き込み不可を再現する')
def test_backup_fails_when_output_is_not_writable(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """出力先に書き込めなければ中断し、書きかけのファイルを残さない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
    """
    pc = make_pc('old')
    output = tmp_path / 'readonly'
    output.mkdir()
    output.chmod(0o555)
    try:
        with pytest.raises(ArchiveError, match='出力先に書き込めません'):
            backup(pc, output)

        assert list(output.iterdir()) == []
    finally:
        output.chmod(0o755)


@pytest.mark.parametrize('state', ['running', 'unknown'])
def test_backup_warns_when_app_running(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """アプリが起動中(または確認できない)なら警告して作成を続ける

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
        monkeypatch: 起動判定を差し替える
        state: app_state の結果
    """
    pc = make_pc('old')
    monkeypatch.setattr(zip_archive, 'app_state', lambda port: state)
    result = backup(pc, tmp_path)
    assert result.path.is_file()
    assert any(note.startswith('警告: ポート 5000 で Smart Ledger が起動中') for note in result.notes)


@pytest.mark.skipif(os.name == 'nt' or os.geteuid() == 0, reason='POSIX の権限で Excel のロックを再現する')
def test_backup_aborts_when_excel_is_locked(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """正本を書き込みモードで開けない(Excel で開いている)なら中断する

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
    """
    pc = make_pc('old')
    output = tmp_path / 'usb'
    output.mkdir()
    pc.excel_path.chmod(0o444)
    (pc.excel_path.parent / f'~${pc.excel_path.name}').write_bytes(b'')
    with pytest.raises(ArchiveError, match='Excel などで開かれています'):
        backup(pc, output)

    assert list(output.iterdir()) == []


@pytest.mark.skipif(os.name == 'nt', reason='Windows ではシンボリックリンクの作成に権限が要る')
def test_backup_skips_symlinks_in_backup_folder(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """backup/ のシンボリックリンクはたどらずに飛ばし、警告する

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先とリンク先を作る一時ディレクトリ
    """
    pc = make_pc('old')
    outside = tmp_path / 'outside.xlsx'
    outside.write_bytes(b'not a ledger')
    (pc.backup_dir / 'link.xlsx').symlink_to(outside)
    output = tmp_path / 'usb'
    output.mkdir()
    result = backup(pc, output)
    with zipfile.ZipFile(result.path) as zf:
        assert 'backup/link.xlsx' not in zf.namelist()

    assert any('link.xlsx(リンク)' in note for note in result.notes)


def test_backup_skips_incomplete_generations(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """書きかけ（ZIP 形式として完結していない）の世代と .xlsx 以外のファイルは含めずに警告し、正常な世代は含める

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
    """
    pc = make_pc('old')
    good = sorted(pc.backup_dir.glob('*.xlsx'))
    assert good

    (pc.backup_dir / 'household_20990101_000000.xlsx').write_bytes(good[0].read_bytes()[:100])
    (pc.backup_dir / 'household_20990101_000001.xlsx.tmp').write_bytes(good[0].read_bytes())
    output = tmp_path / 'usb'
    output.mkdir()
    result = backup(pc, output)
    with zipfile.ZipFile(result.path) as zf:
        names = zf.namelist()

    assert 'backup/household_20990101_000000.xlsx' not in names
    assert 'backup/household_20990101_000001.xlsx.tmp' not in names
    assert all(f'backup/{path.name}' in names for path in good)
    assert any('household_20990101_000000.xlsx(壊れている)' in note for note in result.notes)
    assert any('household_20990101_000001.xlsx.tmp' in note for note in result.notes)
    assert any(f'世代バックアップ {len(good)} 件' in note for note in result.notes)


def test_backup_reports_uncommitted_changes(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未コミット・未送信の変更があればコミット SHA を記録したうえで注意を表示する（push はしない）

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先を作る一時ディレクトリ
        monkeypatch: Git の状態を差し替える
    """
    pc = make_pc('old')
    monkeypatch.setattr(zip_archive, 'git_state', lambda root: ('a' * 40, False))
    result = backup(pc, tmp_path)
    with zipfile.ZipFile(result.path) as zf:
        assert json.loads(zf.read('manifest.json'))['git_commit'] == 'a' * 40

    assert any('未コミットまたは未送信' in note for note in result.notes)
