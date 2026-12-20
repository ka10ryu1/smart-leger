"""引っ越し・復旧用 ZIP の検証と復元のテスト（架空データのみ）"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import warnings
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable

import pytest
from openpyxl import Workbook

from smart_ledger.archive_cli import main
from smart_ledger.config import PROJECT_ROOT
from smart_ledger.models import Transaction
from smart_ledger.services import runtime_guard, zip_archive, zip_restore
from smart_ledger.services.zip_archive import (
    ArchiveError,
    create_backup,
    extract_archive,
    file_sha256,
    leftover_work_note,
    load_config_isolated,
    remove_quietly,
    validate_ledger,
)
from smart_ledger.services.zip_restore import OverwriteRequired, plan_env, restore_archive
from tests.conftest import ArchivePc

pytestmark = pytest.mark.usefixtures('no_repo_ledger')  # 実データの正本を置き換えない

NOW = datetime(2026, 12, 21, 9, 0, 0)
SECRETS = ('dummy-secret-key', 'dummy-session-key', 'C:\\Users\\olduser')
ARCHIVED_ENV = '\n'.join(
    [
        '# TYPESAFE_MODEL=commented-out',
        'TYPESAFE_API_KEY=dummy-secret-key',
        'TYPESAFE_MODEL=first-model',
        'TYPESAFE_MODEL=last-model',
        'FLASK_SECRET_KEY=dummy-session-key',
        'SMART_LEDGER_PORT=5123',
        'SMART_LEDGER_EXCEL_PATH=C:\\Users\\olduser\\kakeibo\\household.xlsx',
        'SMART_LEDGER_LAN_ADDRESS=192.168.0.99',
        'DROPBOX_SMART_LEDGER_PATH=C:\\Users\\olduser\\Dropbox\\SmartLedger',
        'FLASK_DEBUG=1',
        'TYPESAFE_BASE_URL=https://example.invalid',
        'UNKNOWN_SETTING=1',
    ]
)


def fake_generation(label: str) -> bytes:
    """世代バックアップの代わりに置く、ZIP 形式として完結した小さなファイルの中身を返す（Excel としては読まない）

    Args:
        label: 中身を区別するための文字列
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as zf:
        zf.writestr('label.txt', label)

    return buffer.getvalue()


def build_zip(path: Path, entries: list[tuple[str | zipfile.ZipInfo, bytes]], manifest: dict | None = None) -> Path:
    """エントリと（省略時は自動で作る）manifest を持つ ZIP を作る

    Args:
        path: 作成する ZIP
        entries: (エントリ名または ZipInfo, 内容) の一覧（重複名も書ける）
        manifest: manifest.json の内容（None ならエントリから作る）
    """
    if manifest is None:
        files = [
            {
                'path': name.filename if isinstance(name, zipfile.ZipInfo) else name,
                'size': len(data),
                'sha256': hashlib.sha256(data).hexdigest(),
            }
            for name, data in entries
        ]
        manifest = {
            'app': 'smart-ledger',
            'format_version': 1,
            'git_commit': None,
            'excel_stem': 'household',
            'files': files,
        }

    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)  # 重複名の警告
        with zipfile.ZipFile(path, 'w') as zf:
            zf.writestr('manifest.json', json.dumps(manifest))
            for name, data in entries:
                zf.writestr(name, data)

    return path


def backup_of(pc: ArchivePc, output: Path, env_text: str | None = None) -> Path:
    """pc のバックアップ ZIP を作る（env_text を渡すと .env を含める）

    Args:
        pc: バックアップする PC
        output: 出力先フォルダ
        env_text: 旧 PC の .env の内容
    """
    if env_text is not None:
        (pc.root / '.env').write_text(env_text, encoding='utf-8')

    output.mkdir(exist_ok=True)
    config = load_config_isolated(pc.root / '.env')
    return create_backup(config, output, pc.root, include_env=env_text is not None, now=NOW).path


@pytest.fixture
def ledger_bytes(make_pc: Callable[..., ArchivePc]) -> bytes:
    """検証を通る正本の内容

    Args:
        make_pc: 一時 PC を作る関数
    """
    return make_pc('source').excel_path.read_bytes()


def snapshot(root: Path) -> dict[str, str]:
    """root 以下の全ファイルの相対パス → SHA-256

    Args:
        root: 対象フォルダ
    """
    return {path.relative_to(root).as_posix(): file_sha256(path) for path in sorted(root.rglob('*')) if path.is_file()}


# ------------------------------------------------------------------ ZIP の検証
@pytest.mark.parametrize(
    'bad_name',
    [
        '../household.xlsx',
        '/household.xlsx',
        'C:/household.xlsx',
        '//server/share/household.xlsx',
        pytest.param(
            'backup\\a.xlsx', marks=pytest.mark.skipif(os.name == 'nt', reason='Windows の zipfile は \\ を / に変える')
        ),
        'household.xlsx:stream',
        'backup/CON.xlsx',
        'backup/lpt1.xlsx',
        'backup/a.xlsx ',
        'backup/a.xlsx.',
        'backup/sub/a.xlsx',
        'backup/a.txt',
        'notes.txt',
    ],
)
def test_extract_rejects_unsafe_or_unexpected_names(tmp_path: Path, ledger_bytes: bytes, bad_name: str) -> None:
    """絶対パス・親ディレクトリ参照・ドライブ名・UNC・ADS・予約名・末尾空白/ドット・想定外のエントリを拒否する

    Args:
        tmp_path: ZIP と展開先の一時ディレクトリ
        ledger_bytes: 正本の内容
        bad_name: 拒否されるエントリ名
    """
    archive = build_zip(tmp_path / 'bad.zip', [('household.xlsx', ledger_bytes), (bad_name, b'x')])
    with pytest.raises(ArchiveError, match='使えないエントリ'):
        extract_archive(archive, tmp_path / 'out')

    assert not (tmp_path / 'out').exists()


def entry_info(name: str, mode: int) -> zipfile.ZipInfo:
    """Unix の種別付きの ZipInfo を作る

    Args:
        name: エントリ名
        mode: st_mode（種別とパーミッション）
    """
    info = zipfile.ZipInfo(name)
    info.external_attr = mode << 16
    return info


@pytest.mark.parametrize(
    ('extra', 'message'),
    [
        ([(entry_info('backup/link.xlsx', stat.S_IFLNK | 0o777), b'/etc/passwd')], 'シンボリックリンク'),
        ([(entry_info('backup/', stat.S_IFDIR | 0o755), b'')], '使えないエントリ'),
        ([('backup/a.xlsx', b'1'), ('backup/a.xlsx', b'2')], '重複'),
        ([('backup/a.xlsx', b'1'), ('backup/A.xlsx', b'2')], '重複'),
    ],
)
def test_extract_rejects_links_directories_and_duplicates(
    tmp_path: Path, ledger_bytes: bytes, extra: list[tuple[str | zipfile.ZipInfo, bytes]], message: str
) -> None:
    """許可リストの名前でもリンクやディレクトリのエントリは拒否し、重複名・大文字小文字だけ違う名前も拒否する

    Args:
        tmp_path: ZIP と展開先の一時ディレクトリ
        ledger_bytes: 正本の内容
        extra: 追加するエントリ
        message: 期待するエラー文言
    """
    archive = build_zip(tmp_path / 'bad.zip', [('household.xlsx', ledger_bytes), *extra])
    with pytest.raises(ArchiveError, match=message):
        extract_archive(archive, tmp_path / 'out')


def test_extract_enforces_file_count_and_size_limits(tmp_path: Path, ledger_bytes: bytes) -> None:
    """ファイル数と展開後の合計サイズの上限を超える ZIP を展開前に拒否する

    Args:
        tmp_path: ZIP と展開先の一時ディレクトリ
        ledger_bytes: 正本の内容
    """
    archive = build_zip(tmp_path / 'big.zip', [('household.xlsx', ledger_bytes), ('backup/a.xlsx', b'x' * 100)])
    with pytest.raises(ArchiveError, match='ファイル数が上限'):
        extract_archive(archive, tmp_path / 'out1', max_files=1)

    with pytest.raises(ArchiveError, match='合計サイズが上限'):
        extract_archive(archive, tmp_path / 'out2', max_total_bytes=len(ledger_bytes) + 99)

    assert not (tmp_path / 'out1').exists() and not (tmp_path / 'out2').exists()


def test_extract_rejects_hash_mismatch_and_corruption(tmp_path: Path, ledger_bytes: bytes) -> None:
    """manifest のハッシュと一致しないファイルや、途中が壊れた ZIP を拒否する

    Args:
        tmp_path: ZIP と展開先の一時ディレクトリ
        ledger_bytes: 正本の内容
    """
    files = [{'path': 'household.xlsx', 'size': len(ledger_bytes), 'sha256': '0' * 64}]
    manifest = {
        'app': 'smart-ledger',
        'format_version': 1,
        'git_commit': None,
        'excel_stem': 'household',
        'files': files,
    }
    tampered = build_zip(tmp_path / 'tampered.zip', [('household.xlsx', ledger_bytes)], manifest)
    with pytest.raises(ArchiveError, match='ハッシュと一致しません'):
        extract_archive(tampered, tmp_path / 'out1')

    good = build_zip(tmp_path / 'good.zip', [('household.xlsx', ledger_bytes)])
    raw = bytearray(good.read_bytes())
    raw[200:400] = bytes(200)  # 正本のデータ部分を壊す
    broken = tmp_path / 'broken.zip'
    broken.write_bytes(bytes(raw))
    with pytest.raises(ArchiveError):
        extract_archive(broken, tmp_path / 'out2')

    not_zip = tmp_path / 'not.zip'
    not_zip.write_bytes(b'plain text')
    with pytest.raises(ArchiveError, match='ZIP を開けません'):
        extract_archive(not_zip, tmp_path / 'out3')


@pytest.mark.parametrize(
    ('changes', 'message'),
    [
        ({'app': 'other-app'}, 'アプリ識別子'),
        ({'format_version': 99}, '対応していない形式'),
        ({'files': []}, '正本\\(household.xlsx\\)が含まれていません'),
    ],
)
def test_extract_rejects_other_app_format_and_missing_ledger(
    tmp_path: Path, ledger_bytes: bytes, changes: dict, message: str
) -> None:
    """別アプリの ZIP・未対応の形式・正本を含まない ZIP を拒否する

    Args:
        tmp_path: ZIP と展開先の一時ディレクトリ
        ledger_bytes: 正本の内容
        changes: manifest に上書きする値
        message: 期待するエラー文言
    """
    files = [{'path': 'household.xlsx', 'size': len(ledger_bytes), 'sha256': hashlib.sha256(ledger_bytes).hexdigest()}]
    manifest = {
        'app': 'smart-ledger',
        'format_version': 1,
        'git_commit': None,
        'excel_stem': 'household',
        'files': files,
    }
    manifest.update(changes)
    entries = [('household.xlsx', ledger_bytes)] if changes.get('files') is None else []
    archive = build_zip(tmp_path / 'other.zip', entries, manifest)
    with pytest.raises(ArchiveError, match=message):
        extract_archive(archive, tmp_path / 'out')


def test_extract_rejects_negative_size_in_manifest(tmp_path: Path, ledger_bytes: bytes) -> None:
    """manifest のサイズが負数なら（合計サイズの上限を迂回させないよう）展開前に拒否する

    Args:
        tmp_path: ZIP と展開先の一時ディレクトリ
        ledger_bytes: 正本の内容
    """
    files = [
        {'path': 'household.xlsx', 'size': len(ledger_bytes), 'sha256': hashlib.sha256(ledger_bytes).hexdigest()},
        {'path': 'backup/a.xlsx', 'size': -len(ledger_bytes), 'sha256': hashlib.sha256(b'x').hexdigest()},
    ]
    manifest = {
        'app': 'smart-ledger',
        'format_version': 1,
        'git_commit': None,
        'excel_stem': 'household',
        'files': files,
    }
    archive = build_zip(
        tmp_path / 'negative.zip', [('household.xlsx', ledger_bytes), ('backup/a.xlsx', b'x')], manifest
    )
    with pytest.raises(ArchiveError, match='ファイル一覧が不正'):
        extract_archive(archive, tmp_path / 'out', max_total_bytes=len(ledger_bytes))

    assert not (tmp_path / 'out').exists()


def workbook_bytes(path: Path, sheets: tuple[str, ...]) -> bytes:
    """見出し行だけのシートを持つ xlsx を作って内容を返す

    Args:
        path: 作成先
        sheets: シート名（transactions には明細の列名の見出しを入れる）
    """
    wb = Workbook()
    wb.remove(wb.worksheets[0])
    for name in sheets:
        ws = wb.create_sheet(name)
        ws.append(list(Transaction.COLUMNS) if name == 'transactions' else ['x'])

    wb.save(path)
    return path.read_bytes()


def test_validate_ledger_accepts_missing_optional_sheets_like_loader(tmp_path: Path) -> None:
    """明細シートがあれば、他のシートが無くても ExcelRepository.read_sheets と同じく空として受け付ける

    Args:
        tmp_path: xlsx を置く一時ディレクトリ
    """
    path = tmp_path / 'old.xlsx'
    workbook_bytes(path, ('transactions',))
    data = validate_ledger(path)
    assert data.transactions == [] and data.categories == []


@pytest.mark.parametrize(
    ('content', 'message'), [('not-excel', '開けません'), ('no-transactions', 'シートが不足しています: transactions')]
)
def test_restore_rejects_invalid_ledger_and_changes_nothing(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, content: str, message: str
) -> None:
    """ZIP 内の正本が Excel でない・明細シートが無い場合は中断し、新しい PC のファイルを変えない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: ZIP の一時ディレクトリ
        content: 正本の壊れ方
        message: 期待するエラー文言
    """
    new = make_pc('new', memo='新 PC')
    ledger = b'not excel' if content == 'not-excel' else workbook_bytes(tmp_path / 'sheet.xlsx', ('Sheet1',))
    archive = build_zip(tmp_path / 'invalid.zip', [('household.xlsx', ledger)])
    before = snapshot(new.root)
    with pytest.raises(ArchiveError, match=message):
        restore_archive(archive, new.root, overwrite=True, now=NOW)

    assert snapshot(new.root) == before


# ------------------------------------------------------------------ 復元
def test_restore_requires_overwrite_and_keeps_existing_data(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """既存の正本があれば上書きの指定まで何も変えず、指定すると退避してから置き換え、既存の世代を残す

    同名で同じ内容の世代は重複として飛ばし、内容が違えば連番を付ける

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
    """
    old = make_pc('old', memo='旧 PC')
    old_generation = next(old.backup_dir.iterdir())
    old_pc_generation = fake_generation('old pc generation')
    (old.backup_dir / 'household_20250101_000000.xlsx').write_bytes(old_pc_generation)
    archive = backup_of(old, tmp_path / 'usb')  # 環境変数で有効な正本が旧 PC のうちに作る
    new = make_pc('new', memo='新 PC')
    shutil.copy2(old_generation, new.backup_dir / old_generation.name)  # 同名・同じ内容
    clash = new.backup_dir / 'household_20250101_000000.xlsx'
    clash.write_bytes(b'new pc generation')  # 同名・別内容
    before = snapshot(new.root)

    with pytest.raises(OverwriteRequired):
        restore_archive(archive, new.root, now=NOW)

    assert snapshot(new.root) == before

    result = restore_archive(archive, new.root, overwrite=True, now=NOW)
    retreat = new.excel_path.parent / 'pre_restore_20261221_090000'
    assert file_sha256(new.excel_path) == file_sha256(old.excel_path)
    assert file_sha256(retreat / 'household.xlsx') == before['data/household.xlsx']
    previous = {name: digest for name, digest in before.items() if name.startswith('data/backup/')}
    assert {f'data/backup/{path.name}': file_sha256(path) for path in (retreat / 'backup').iterdir()} == previous
    assert clash.read_bytes() == b'new pc generation'
    assert (new.backup_dir / 'household_20250101_000000_01.xlsx').read_bytes() == old_pc_generation
    assert any('同じ内容のため省略 1 件' in note for note in result.notes)
    for name, digest in previous.items():  # 新しい PC にあった世代は消えず内容も変わらない
        assert file_sha256(new.root / name) == digest


def test_restore_renames_generations_to_custom_ledger_name(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """新しい PC の正本名に合わせて命名規則に合う世代だけ名前を変え、合わないファイルはそのまま追加する

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
    """
    old = make_pc('old')
    (old.backup_dir / 'household_20260101_000000_123456_02.xlsx').write_bytes(fake_generation('gen'))
    (old.backup_dir / 'memo.xlsx').write_bytes(fake_generation('memo'))
    archive = backup_of(old, tmp_path / 'usb')
    new = make_pc('new', excel_name='kakeibo.xlsx', memo=None)

    result = restore_archive(archive, new.root, now=NOW)

    assert result.path == new.excel_path
    names = sorted(path.name for path in new.backup_dir.iterdir())
    assert 'kakeibo_20260101_000000_123456_02.xlsx' in names
    assert 'memo.xlsx' in names
    assert not [name for name in names if name.startswith('household_')]
    assert not (new.root / 'data' / 'household.xlsx').exists()


def test_restore_without_target_folder_creates_nothing(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """有効な正本の保存先フォルダが無ければ中断し、空の正本やフォルダを作らない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        monkeypatch: 正本の場所を差し替える
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb')
    new = make_pc('new', memo=None)
    missing = tmp_path / 'old-pc-only' / 'household.xlsx'
    monkeypatch.setenv('SMART_LEDGER_EXCEL_PATH', str(missing))
    with pytest.raises(ArchiveError, match='保存先フォルダがありません'):
        restore_archive(archive, new.root, now=NOW)

    assert not missing.parent.exists()
    assert not new.excel_path.exists()


def test_restore_rejects_zip_without_ledger_and_creates_nothing(
    make_pc: Callable[..., ArchivePc], tmp_path: Path
) -> None:
    """正本を含まない ZIP は中断し、新しい PC に空の正本を作らない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: ZIP の一時ディレクトリ
    """
    new = make_pc('new', memo=None)
    files = [{'path': 'backup/a.xlsx', 'size': 1, 'sha256': hashlib.sha256(b'1').hexdigest()}]
    manifest = {
        'app': 'smart-ledger',
        'format_version': 1,
        'git_commit': None,
        'excel_stem': 'household',
        'files': files,
    }
    archive = build_zip(tmp_path / 'noledger.zip', [('backup/a.xlsx', b'1')], manifest)
    with pytest.raises(ArchiveError, match='含まれていません'):
        restore_archive(archive, new.root, now=NOW)

    assert snapshot(new.root) == {'.env.example': file_sha256(new.root / '.env.example')}


# ------------------------------------------------------------------ .env
@pytest.mark.parametrize('initial', ['absent', 'template'])
def test_restore_imports_only_allowed_env_keys(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, capsys: pytest.CaptureFixture[str], initial: str
) -> None:
    """.env が未作成・未編集の雛形なら許可したキーだけを .env.example に書き込み、他は .env.restored に退避する

    コメント行は読まず、同じキーは最後の値を使い、コメントアウトされた行は値を入れて有効にする。
    PC 固有のキーは新しい PC の設定（環境変数）を使い、表示はキー名だけで値は出さない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        capsys: CLI の表示を確かめる
        initial: 新しい PC の .env の状態
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb', ARCHIVED_ENV)
    new = make_pc('new', memo=None)
    if initial == 'template':
        shutil.copyfile(new.root / '.env.example', new.root / '.env')

    assert main(['restore', str(archive)], new.root) == 0

    env = (new.root / '.env').read_text(encoding='utf-8').splitlines()
    for line in (
        'TYPESAFE_API_KEY=dummy-secret-key',
        'TYPESAFE_MODEL=last-model',
        'FLASK_SECRET_KEY=dummy-session-key',
        'SMART_LEDGER_PORT=5123',
        'FLASK_DEBUG=0',
        'DROPBOX_SMART_LEDGER_PATH=',
        '# SMART_LEDGER_EXCEL_PATH=data/household.xlsx',
        '# SMART_LEDGER_LAN_ADDRESS=192.168.1.10',
        '# TYPESAFE_BASE_URL=https://api.typesafe.ai',
    ):
        assert line in env

    assert not [line for line in env if 'first-model' in line or 'commented-out' in line or 'UNKNOWN' in line]
    assert '# FLASK_SECRET_KEY=' not in env  # コメントアウトされた行をその場で有効にする
    assert (new.root / '.env.restored').read_text(encoding='utf-8') == ARCHIVED_ENV
    config = load_config_isolated(new.root / '.env')
    assert config.excel_path == new.excel_path  # 環境変数(新しい PC)の正本の場所が有効なまま
    assert config.port == 5123
    assert config.dropbox_path is None
    output = capsys.readouterr().out
    for key in ('SMART_LEDGER_EXCEL_PATH', 'SMART_LEDGER_LAN_ADDRESS', 'DROPBOX_SMART_LEDGER_PATH', 'FLASK_DEBUG'):
        assert key in output

    assert 'TYPESAFE_BASE_URL, UNKNOWN_SETTING' in output
    for secret in SECRETS:
        assert secret not in output


def test_restore_keeps_edited_env_and_reports_key_names(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """編集済みの .env は変えず、ZIP 内の .env を既存の .env.restored と重ならない名前で退避し、異なるキー名だけを表示する

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        capsys: CLI の表示を確かめる
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb', 'TYPESAFE_API_KEY=dummy-secret-key\nTYPESAFE_MODEL=same\n')
    new = make_pc('new', memo=None)
    edited = 'TYPESAFE_API_KEY=new-pc-key\nTYPESAFE_MODEL=same\nDROPBOX_SMART_LEDGER_PATH=D:\\Dropbox\n'
    (new.root / '.env').write_text(edited, encoding='utf-8')
    (new.root / '.env.restored').write_text('earlier', encoding='utf-8')

    assert main(['restore', str(archive)], new.root) == 0

    assert (new.root / '.env').read_text(encoding='utf-8') == edited
    assert (new.root / '.env.restored').read_text(encoding='utf-8') == 'earlier'
    assert 'dummy-secret-key' in (new.root / '.env.restored.1').read_text(encoding='utf-8')
    output = capsys.readouterr().out
    assert '値が異なるキー: DROPBOX_SMART_LEDGER_PATH, TYPESAFE_API_KEY(' in output
    assert '.env.restored.1' in output
    for secret in ('dummy-secret-key', 'new-pc-key', 'D:\\Dropbox'):
        assert secret not in output


def test_plan_env_ignores_blocked_keys_with_template_values(tmp_path: Path) -> None:
    """取り込まないキーでも雛形と同じ値（FLASK_DEBUG=0 や空の DROPBOX_SMART_LEDGER_PATH）なら失う設定が無いので退避しない

    Args:
        tmp_path: .env.example を置く一時ディレクトリ
    """
    example = tmp_path / '.env.example'
    shutil.copyfile(PROJECT_ROOT / '.env.example', example)
    archived = example.read_text(encoding='utf-8').replace('TYPESAFE_API_KEY=', 'TYPESAFE_API_KEY=dummy-secret-key')

    env_text, keep_restored, notes = plan_env(tmp_path / '.env', example, archived)

    assert env_text is not None and 'TYPESAFE_API_KEY=dummy-secret-key' in env_text.splitlines()
    assert keep_restored is False
    assert not [note for note in notes if '取り込まなかったキー' in note or 'dummy-secret-key' in note]


@pytest.mark.parametrize('initial', ['absent', 'edited'])
def test_restore_without_env_in_zip_keeps_new_pc_settings(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, initial: str
) -> None:
    """ZIP に .env が無ければ新しい PC の .env を作らず・変えない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        initial: 新しい PC の .env の状態
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb')
    new = make_pc('new', memo=None)
    if initial == 'edited':
        (new.root / '.env').write_text('TYPESAFE_API_KEY=new-pc-key\n', encoding='utf-8')

    result = restore_archive(archive, new.root, now=NOW)

    assert (new.root / '.env').exists() is (initial == 'edited')
    assert not list(new.root.glob('.env.restored*'))
    assert any('ZIP に .env は含まれていません' in note for note in result.notes)


# ------------------------------------------------------------------ 停止・ロック・失敗時
@pytest.mark.parametrize(('state', 'message'), [('running', '起動中です'), ('unknown', '確認できません')])
def test_restore_aborts_while_app_running_or_unknown(
    make_pc: Callable[..., ArchivePc],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    message: str,
) -> None:
    """アプリが起動中、または起動していないと確認できなければ何も変えずに中断する

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        monkeypatch: 起動判定を差し替える
        state: app_state の結果
        message: 期待するエラー文言
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb')
    new = make_pc('new', memo='新 PC')
    before = snapshot(new.root)
    monkeypatch.setattr(zip_archive, 'app_state', lambda port: state)
    with pytest.raises(ArchiveError, match=message):
        restore_archive(archive, new.root, overwrite=True, now=NOW)

    assert snapshot(new.root) == before


@pytest.mark.parametrize('running_on', ['environment', 'env_file'])
def test_restore_checks_both_environment_and_env_file_ports(
    make_pc: Callable[..., ArchivePc],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    health_server: int,
    running_on: str,
) -> None:
    """環境変数と .env で異なるポートを指定していても、どちらかで起動中の Smart Ledger を見逃さない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        monkeypatch: 環境変数と起動判定を差し替える
        health_server: Smart Ledger として応答するポート
        running_on: 起動中のポートを指定する場所
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb')
    new = make_pc('new', memo=None)
    monkeypatch.setattr(zip_archive, 'app_state', runtime_guard.app_state)
    with HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler) as idle:
        idle_port = idle.server_address[1]  # 閉じた後は空きポートとして使う

    env_port, file_port = (health_server, idle_port) if running_on == 'environment' else (idle_port, health_server)
    monkeypatch.setenv('SMART_LEDGER_PORT', str(env_port))
    (new.root / '.env').write_text(f'SMART_LEDGER_PORT={file_port}\n', encoding='utf-8')
    with pytest.raises(ArchiveError, match=f'起動中です\\(ポート {health_server}\\)'):
        restore_archive(archive, new.root, now=NOW)

    assert not new.excel_path.exists()


@pytest.mark.skipif(os.name == 'nt' or os.geteuid() == 0, reason='POSIX の権限で Excel のロックを再現する')
def test_restore_aborts_when_excel_is_locked(make_pc: Callable[..., ArchivePc], tmp_path: Path) -> None:
    """正本を書き込みモードで開けない(Excel で開いている)なら何も変えずに中断する

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb')
    new = make_pc('new', memo='新 PC')
    new.excel_path.chmod(0o444)
    before = snapshot(new.root)
    with pytest.raises(ArchiveError, match='Excel などで開かれています'):
        restore_archive(archive, new.root, overwrite=True, now=NOW)

    assert snapshot(new.root) == before


@pytest.mark.parametrize('initial', ['absent', 'template'])
def test_restore_failure_before_replace_restores_original_state(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: str
) -> None:
    """正本を置き換える直前の確認で失敗したら、追加した世代・.env.restored・.env を元に戻し正本も変えない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        monkeypatch: 2 回目の確認を失敗させる
        initial: 新しい PC の .env の状態
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb', ARCHIVED_ENV)
    new = make_pc('new', memo='新 PC')
    if initial == 'template':
        shutil.copyfile(new.root / '.env.example', new.root / '.env')

    before = snapshot(new.root)
    calls: list[int] = []
    original = zip_restore.ensure_ready

    def second_check_fails(ports: list[int], excel_path: Path) -> None:
        """2 回目（置き換える直前）の確認だけ起動中として失敗させる

        Args:
            ports: 確かめるポート
            excel_path: 正本
        """
        calls.append(1)
        if len(calls) == 2:
            raise ArchiveError('Smart Ledger が起動中です(テスト)')

        original(ports, excel_path)

    monkeypatch.setattr(zip_restore, 'ensure_ready', second_check_fails)
    with pytest.raises(ArchiveError, match='テスト'):
        restore_archive(archive, new.root, overwrite=True, now=NOW)

    after = snapshot(new.root)
    retreat = [name for name in after if name.startswith('data/pre_restore_')]
    assert {name: digest for name, digest in after.items() if name not in retreat} == before
    assert retreat  # 退避先は残す（元の正本のコピー）


@pytest.mark.parametrize('had_ledger', [True, False])
def test_restore_failure_after_replace_puts_back_ledger(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, had_ledger: bool
) -> None:
    """正本を置き換えた後の照合で失敗したら、退避した元の正本に戻す（元が無ければ置いた正本を消す）

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        monkeypatch: 置き換え後の照合を失敗させる
        had_ledger: 新しい PC に正本があったか
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb')
    new = make_pc('new', memo='新 PC' if had_ledger else None)
    before = snapshot(new.root)
    original = zip_restore.file_sha256
    monkeypatch.setattr(
        zip_restore, 'file_sha256', lambda path: 'mismatch' if path == new.excel_path else original(path)
    )
    with pytest.raises(ArchiveError, match='ZIP の内容と一致しません'):
        restore_archive(archive, new.root, overwrite=True, now=NOW)

    after = snapshot(new.root)
    assert {name: digest for name, digest in after.items() if not name.startswith('data/pre_restore_')} == before


def test_restore_reports_files_it_could_not_put_back(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """巻き戻しで正本を戻せなかったら、元のエラーに戻せなかったファイルと退避先を添えて知らせる

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        monkeypatch: 置き換え後の照合と巻き戻しを失敗させる
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb')
    new = make_pc('new', memo='新 PC')
    original_sha = zip_restore.file_sha256
    original_replace = zip_restore.replace_file
    monkeypatch.setattr(
        zip_restore, 'file_sha256', lambda path: 'mismatch' if path == new.excel_path else original_sha(path)
    )

    def replace_once(source: Path, dest: Path) -> None:
        """正本への 1 回目（復元）だけ成功させ、2 回目（巻き戻し）は Excel が開いたとして失敗させる

        Args:
            source: 置き換える内容
            dest: 置き換え先
        """
        if dest == new.excel_path and 'pre_restore_' in str(source):
            raise PermissionError('locked')

        original_replace(source, dest)

    monkeypatch.setattr(zip_restore, 'replace_file', replace_once)
    with pytest.raises(ArchiveError) as caught:
        restore_archive(archive, new.root, overwrite=True, now=NOW)

    message = str(caught.value)
    assert message.startswith('復元した正本が ZIP の内容と一致しません。')
    assert f'元に戻せませんでした: {new.excel_path}' in message
    assert str(new.excel_path.parent / 'pre_restore_20261221_090000') in message


def test_restore_reports_leftover_files_to_delete_without_retreat(
    make_pc: Callable[..., ArchivePc], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """退避するものが無い PC で、復元で置いた正本を消せなかったら、削除を案内し退避先には触れない

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        monkeypatch: 置き換え後の照合と後片付けを失敗させる
    """
    archive = backup_of(make_pc('old'), tmp_path / 'usb')
    new = make_pc('new', memo=None)
    original_sha = zip_restore.file_sha256
    original_remove = zip_restore.remove_quietly
    monkeypatch.setattr(
        zip_restore, 'file_sha256', lambda path: 'mismatch' if path == new.excel_path else original_sha(path)
    )
    monkeypatch.setattr(
        zip_restore, 'remove_quietly', lambda path: False if path == new.excel_path else original_remove(path)
    )
    with pytest.raises(ArchiveError) as caught:
        restore_archive(archive, new.root, now=NOW)

    message = str(caught.value)
    assert f'削除できませんでした(手で削除してください): {new.excel_path}' in message
    assert 'pre_restore' not in message and 'コピー' not in message
    assert not list(new.excel_path.parent.glob('pre_restore_*'))


def test_remove_quietly_reports_whether_file_is_gone(tmp_path: Path) -> None:
    """消せた・元から無いなら True、消せなければ（ここではフォルダを渡して）ログに残して False を返す

    Args:
        tmp_path: 対象を置く一時ディレクトリ
    """
    target = tmp_path / 'added.xlsx'
    target.write_bytes(b'x')
    assert remove_quietly(target) is True
    assert remove_quietly(target) is True
    assert remove_quietly(tmp_path) is False


def test_leftover_work_note_warns_only_when_folder_remains(tmp_path: Path) -> None:
    """一時フォルダが消えずに残ったときだけ、手で削除するよう案内する

    Args:
        tmp_path: 一時フォルダの代わり
    """
    assert leftover_work_note(tmp_path / 'removed') is None

    note = leftover_work_note(tmp_path)
    assert note is not None and str(tmp_path) in note


def test_repo_ledger_guard_stops_default_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SMART_LEDGER_EXCEL_PATH を指定し忘れて既定の正本(作業ツリーの data/)を指したら、処理の前にテストを止める

    Args:
        tmp_path: 存在しない .env の置き場所
        monkeypatch: 環境変数を消す
    """
    monkeypatch.delenv('SMART_LEDGER_EXCEL_PATH', raising=False)
    with pytest.raises(pytest.fail.Exception, match='作業ツリーの正本'):
        load_config_isolated(tmp_path / '.env')


@pytest.mark.parametrize(
    ('current', 'message'), [('b' * 40, 'コードのバージョンが異なります'), (None, '確認できませんでした')]
)
def test_restore_warns_but_continues_on_commit_mismatch(
    make_pc: Callable[..., ArchivePc],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    current: str | None,
    message: str,
) -> None:
    """コミット SHA が異なる・不明でも警告だけで復元する

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        monkeypatch: Git の状態を差し替える
        current: 新しい PC のコミット SHA
        message: 期待する案内
    """
    monkeypatch.setattr(zip_archive, 'git_state', lambda root: ('a' * 40, True))
    archive = backup_of(make_pc('old'), tmp_path / 'usb')
    new = make_pc('new', memo=None)
    monkeypatch.setattr(zip_restore, 'git_state', lambda root: (current, None))

    result = restore_archive(archive, new.root, now=NOW)

    assert new.excel_path.is_file()
    assert any(message in note for note in result.notes)


def test_cli_exit_codes(make_pc: Callable[..., ArchivePc], tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI は成功で 0、既存の正本があり --overwrite が無ければ 3、失敗で 1 を返す

    Args:
        make_pc: 一時 PC を作る関数
        tmp_path: 出力先の一時ディレクトリ
        capsys: 表示を確かめる
    """
    old = make_pc('old')
    output = tmp_path / 'usb'
    output.mkdir()
    assert main(['backup', '--output', str(output)], old.root) == 0
    archive = next(output.glob('*.zip'))
    new = make_pc('new', memo='新 PC')

    assert main(['restore', str(archive)], new.root) == 3
    assert main(['restore', str(archive), '--overwrite'], new.root) == 0
    assert main(['restore', str(tmp_path / 'missing.zip')], new.root) == 1
    assert 'エラー: ZIP を開けません' in capsys.readouterr().out


def test_plan_env_does_not_import_multiline_values(tmp_path: Path) -> None:
    """引用符で囲んだ複数行の値は取り込まず .env.restored に残し、途中の行をキーと読み違えない

    Args:
        tmp_path: .env.example を置く一時ディレクトリ
    """
    example = tmp_path / '.env.example'
    shutil.copyfile(PROJECT_ROOT / '.env.example', example)
    archived = '\n'.join(
        [
            'TYPESAFE_API_KEY=dummy-secret-key',
            'FLASK_SECRET_KEY="dummy-session-',
            'SMART_LEDGER_PORT=6000"',
        ]
    )

    env_text, keep_restored, notes = plan_env(tmp_path / '.env', example, archived)

    assert env_text is not None
    lines = env_text.splitlines()
    assert 'TYPESAFE_API_KEY=dummy-secret-key' in lines
    assert not [line for line in lines if line.startswith(('FLASK_SECRET_KEY=', 'SMART_LEDGER_PORT=6000'))]
    assert keep_restored is True
    assert any('値が複数行のため取り込まなかったキー: FLASK_SECRET_KEY(' in note for note in notes)
    assert not [note for note in notes if 'dummy-' in note or 'SMART_LEDGER_PORT' in note]
