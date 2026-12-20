"""Excel リポジトリのテスト"""

from __future__ import annotations

import os
import threading
import time
from datetime import date, datetime
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from smart_ledger.constants import DEFAULT_CATEGORIES
from smart_ledger.models import Allocation, Category, ImportRecord, LedgerData, MerchantRule, Transaction
from smart_ledger.services.backup import DropboxBackup, backup_destination
from smart_ledger.services.excel_repository import ExcelLockedError, ExcelRepository, ExcelSaveError, sheet_columns


def test_load_creates_workbook_with_all_sheets_and_categories(repo: ExcelRepository) -> None:
    """正本が無ければ 5 シートと初期カテゴリ入りのファイルを作る

    Args:
        repo: 一時ディレクトリのリポジトリ
    """
    data = repo.load()
    assert repo.excel_path.exists()

    wb = load_workbook(repo.excel_path)
    assert set(sheet_columns()) <= set(wb.sheetnames)
    assert [c.category for c in sorted(data.categories, key=lambda c: c.sort_order)] == list(DEFAULT_CATEGORIES)
    assert [c.value for c in wb['transactions'][1]] == list(Transaction.COLUMNS)
    assert [c.value for c in wb['allocations'][1]] == list(Allocation.COLUMNS)


def test_roundtrip_write_read(repo: ExcelRepository) -> None:
    """全シートの書き込みと読み込みで値が保たれる

    Args:
        repo: 一時ディレクトリのリポジトリ
    """
    data = repo.load()
    data.transactions.append(
        Transaction(
            id='tx_1',
            usage_date=date(2026, 8, 15),
            merchant_raw='ＫＹＡＳＨ',
            merchant_normalized='KYASH',
            amount=10000,
            category='その他',
            confidence=0.55,
            classification_source='jev',
            card='テストカード',
            import_id='imp_1',
            imported_at='2026-09-20 10:00:00',
            row_key='abc',
            memo='メモ',
        )
    )
    data.merchant_rules.append(MerchantRule('KYASH', 'その他', '2026-09-20 10:00:00'))
    data.imports.append(ImportRecord('imp_1', 'a.csv', 'hash', '2026-09-20 10:00:00', 'テストカード', 1))
    data.allocations.append(Allocation('tx_1', '食費', 10000, '内訳'))
    data.categories[0].description = 'スーパーでの買い物'
    repo.save(data)

    loaded = repo.load()
    tx = loaded.transactions[0]
    assert tx.id == 'tx_1' and tx.usage_date == date(2026, 8, 15) and tx.amount == 10000
    assert tx.merchant_raw == 'ＫＹＡＳＨ' and tx.merchant_normalized == 'KYASH'
    assert tx.confidence == 0.55 and tx.classification_source == 'jev' and tx.memo == 'メモ'
    assert loaded.merchant_rules[0].merchant_pattern == 'KYASH'
    assert loaded.imports[0].file_hash == 'hash'
    assert loaded.allocations[0].amount == 10000
    assert loaded.categories[0].description == 'スーパーでの買い物'


def test_save_creates_generation_backup_and_no_temp_left(repo: ExcelRepository) -> None:
    """2 回目以降の保存で世代バックアップが作られ、一時ファイルは残らない

    Args:
        repo: 一時ディレクトリのリポジトリ
    """
    data = repo.load()
    repo.save(data)
    repo.save(data)
    assert len(list(repo.backup_dir.glob('household_*.xlsx'))) == 2
    assert not list(repo.excel_path.parent.glob('~*.tmp.xlsx'))
    assert not list(repo.backup_dir.glob('*.tmp'))


def test_backup_pruning(tmp_path: Path) -> None:
    """backup_generations を超えた世代は削除される

    Args:
        tmp_path: pytest の一時ディレクトリ
    """
    repo = ExcelRepository(tmp_path / 'h.xlsx', backup_dir=tmp_path / 'b', backup_generations=2)
    data = repo.load()
    for _ in range(5):
        repo.save(data)

    assert len(list((tmp_path / 'b').glob('h_*.xlsx'))) == 2


def test_dropbox_disabled_is_noop(repo: ExcelRepository) -> None:
    """Dropbox パス未設定ならコピーせず正常終了する

    Args:
        repo: 一時ディレクトリのリポジトリ
    """
    repo.save(repo.load())
    assert repo.last_dropbox_result is None
    assert DropboxBackup(None).copy(repo.excel_path) is None


def test_dropbox_enabled_copies_latest_and_backup(tmp_path: Path) -> None:
    """Dropbox パス設定時は latest と backup にコピーされる

    Args:
        tmp_path: pytest の一時ディレクトリ
    """
    dropbox = tmp_path / 'Dropbox' / 'SmartLedger'
    repo = ExcelRepository(tmp_path / 'household.xlsx', backup_dir=tmp_path / 'backup', dropbox=DropboxBackup(dropbox))
    repo.save(repo.load())  # load() の新規作成と save() で 2 回保存される
    assert (dropbox / 'latest' / 'household.xlsx').exists()
    assert len(list((dropbox / 'backup').glob('household_*.xlsx'))) == 2
    assert repo.last_dropbox_result is not None


def test_load_tolerates_missing_columns(tmp_path: Path) -> None:
    """列が少ない旧形式の household.xlsx も読める

    Args:
        tmp_path: pytest の一時ディレクトリ
    """
    path = tmp_path / 'old.xlsx'
    wb = Workbook()
    wb.remove(wb.worksheets[0])
    ws = wb.create_sheet('transactions')
    ws.append(['id', 'usage_date', 'merchant_raw', 'merchant_normalized', 'amount', 'category'])
    ws.append(['tx_old', '2026-07-01', 'A', 'A', 100, '食費'])
    for name, columns in sheet_columns().items():
        if name == 'categories':
            ws_cat = wb.create_sheet(name)
            ws_cat.append(['category', 'sort_order'])  # description 列が無い旧形式
            ws_cat.append(['食費', 1])
        elif name != 'transactions':
            wb.create_sheet(name).append(list(columns))

    wb.save(path)
    old_repo = ExcelRepository(path, backup_dir=tmp_path / 'b')
    data = old_repo.load()
    assert data.transactions[0].id == 'tx_old'
    assert data.transactions[0].row_key == '' and data.transactions[0].memo == ''
    assert data.transactions[0].kind == 'expense' and not data.transactions[0].is_income  # kind 列が無ければ支出
    assert data.categories[0].category == '食費' and data.categories[0].description == ''

    old_repo.save(data)  # 保存すると現行の列が揃い、kind は expense として書かれる
    saved = load_workbook(path, read_only=True)
    header = [c.value for c in next(saved['transactions'].iter_rows())]
    saved.close()
    assert header == list(Transaction.COLUMNS) and header[-1] == 'kind'
    assert old_repo.load().transactions[0].kind == 'expense'


def test_formula_like_text_is_saved_as_string(repo: ExcelRepository) -> None:
    """'=' 始まりの値は数式ではなく文字列として保存され、そのまま読み戻せる

    Args:
        repo: 一時ディレクトリのリポジトリ
    """
    pattern = "=cmd|' /C calc'!A0"
    data = repo.load()
    data.merchant_rules.append(MerchantRule(pattern, 'その他', '2026-09-20 10:00:00'))
    repo.save(data)
    cell = load_workbook(repo.excel_path)['merchant_rules']['A2']
    assert cell.data_type == 's' and cell.value == pattern
    assert repo.load().merchant_rules[0].merchant_pattern == pattern


def test_locked_excel_keeps_original_and_no_tmp(repo: ExcelRepository, monkeypatch: pytest.MonkeyPatch) -> None:
    """置換に失敗（Excel で開かれてロック）しても正本は変わらず一時ファイルも残らない

    Args:
        repo: 一時ディレクトリのリポジトリ
        monkeypatch: os.replace を PermissionError にする
    """
    data = repo.load()
    before = repo.excel_path.read_bytes()
    data.merchant_rules.append(MerchantRule('X', 'その他', '2026-09-20 10:00:00'))
    monkeypatch.setattr(os, 'replace', lambda *a, **k: (_ for _ in ()).throw(PermissionError('locked')))
    with pytest.raises(ExcelLockedError):
        repo.save(data)

    assert repo.excel_path.read_bytes() == before
    assert not list(repo.excel_path.parent.glob('~*.tmp.xlsx'))


def test_verify_failure_keeps_original_and_no_tmp(repo: ExcelRepository, monkeypatch: pytest.MonkeyPatch) -> None:
    """一時ファイルの検証失敗時は正本を変更せず、一時ファイルを残さない

    Args:
        repo: 一時ディレクトリのリポジトリ
        monkeypatch: verify を失敗させる
    """
    data = repo.load()
    before = repo.excel_path.read_bytes()

    def fail_verify(path: Path) -> None:
        raise ValueError(f'broken: {path.name}')

    monkeypatch.setattr(repo, 'verify', fail_verify)
    with pytest.raises(ExcelSaveError, match='一時保存'):
        repo.save(data)

    assert repo.excel_path.read_bytes() == before
    assert not list(repo.excel_path.parent.glob('~*.tmp.xlsx'))


def test_backup_failure_keeps_original_and_no_tmp(repo: ExcelRepository, monkeypatch: pytest.MonkeyPatch) -> None:
    """世代バックアップを作れないときは正本を保ち、一時ファイルを片付ける

    Args:
        repo: 一時ディレクトリのリポジトリ
        monkeypatch: バックアップの作成を失敗させる
    """
    data = repo.load()
    before = repo.excel_path.read_bytes()
    data.merchant_rules.append(MerchantRule('X', 'その他'))
    monkeypatch.setattr(
        'smart_ledger.services.excel_repository.create_generation_backup',
        lambda *args: (_ for _ in ()).throw(OSError('backup unavailable')),
    )

    with pytest.raises(ExcelSaveError, match='バックアップ'):
        repo.save(data)

    assert repo.excel_path.read_bytes() == before
    assert not list(repo.excel_path.parent.glob('~*.tmp.xlsx'))


def test_replace_os_error_keeps_original_and_no_tmp(repo: ExcelRepository, monkeypatch: pytest.MonkeyPatch) -> None:
    """PermissionError 以外の正本置換失敗も ExcelSaveError にし、正本を保全して一時ファイルを片付ける

    Args:
        repo: 一時ディレクトリのリポジトリ
        monkeypatch: os.replace を OSError にする
    """
    data = repo.load()
    before = repo.excel_path.read_bytes()
    monkeypatch.setattr(os, 'replace', lambda *a, **k: (_ for _ in ()).throw(OSError('disk error')))
    with pytest.raises(ExcelSaveError, match='正本置換'):
        repo.save(data)

    assert repo.excel_path.read_bytes() == before
    assert not list(repo.excel_path.parent.glob('~*.tmp.xlsx'))


def test_writable_probe_os_error_removes_tmp(repo: ExcelRepository, monkeypatch: pytest.MonkeyPatch) -> None:
    """正本の書き込み確認が一般の OSError で失敗したときも一時ファイルを片付ける

    Args:
        repo: 一時ディレクトリのリポジトリ
        monkeypatch: 正本を開く操作を OSError にする
    """
    repo.load()
    tmp_path = repo.excel_path.parent / '~probe.tmp.xlsx'
    tmp_path.write_bytes(b'temporary')
    monkeypatch.setattr('builtins.open', lambda *a, **k: (_ for _ in ()).throw(OSError('I/O error')))
    with pytest.raises(ExcelSaveError, match='書き込み確認'):
        repo.ensure_writable(tmp_path)

    assert not tmp_path.exists()


def test_incomplete_row_is_skipped(repo: ExcelRepository) -> None:
    """id が空の不完全な行（手入力の残骸など）は読み飛ばし、他の行は読める

    Args:
        repo: 一時ディレクトリのリポジトリ
    """
    repo.load()
    wb = load_workbook(repo.excel_path)
    wb['transactions'].append([None, None, None, None, None, None, None, None, None, None, None, None, 'メモだけ'])
    wb['merchant_rules'].append(['KYASH', 'その他', '2026-09-20 10:00:00'])
    wb.save(repo.excel_path)
    data = repo.load()
    assert data.transactions == [] and len(data.merchant_rules) == 1


def test_dropbox_backup_is_pruned(tmp_path: Path) -> None:
    """Dropbox 側の backup/ も keep 世代だけ残す

    Args:
        tmp_path: pytest の一時ディレクトリ
    """
    dropbox = tmp_path / 'Dropbox'
    old = dropbox / 'backup' / 'household_20000101_000000.xlsx'
    old.parent.mkdir(parents=True)
    old.write_bytes(b'old')
    repo = ExcelRepository(
        tmp_path / 'household.xlsx', backup_dir=tmp_path / 'b', dropbox=DropboxBackup(dropbox, keep=1)
    )
    repo.save(repo.load())
    remaining = list((dropbox / 'backup').glob('household_*.xlsx'))
    assert len(remaining) == 1 and remaining[0] != old


def test_concurrent_updates_are_serialized(repo: ExcelRepository) -> None:
    """並行する update でも先に保存した側の変更が後の保存で消えない

    Args:
        repo: 一時ディレクトリ上のリポジトリ
    """
    repo.load()

    def worker(name: str, delay: float) -> None:
        def mutate(data: LedgerData) -> None:
            time.sleep(delay)  # Jev 呼び出し待ちを模擬
            data.categories.append(Category(category=name, sort_order=99))

        repo.update(mutate)

    threads = [threading.Thread(target=worker, args=('A', 0.3)), threading.Thread(target=worker, args=('B', 0.1))]
    for t in threads:
        t.start()

    for t in threads:
        t.join()

    names = {c.category for c in repo.load().categories}
    assert {'A', 'B'} <= names


def test_dropbox_backup_names_do_not_collide_within_same_second(tmp_path: Path) -> None:
    """連続して 2 回コピーしても Dropbox の backup が 2 世代残り、内容も上書きされない（同一秒内でも同様）

    Args:
        tmp_path: pytest の一時ディレクトリ
    """
    dropbox = tmp_path / 'Dropbox' / 'SmartLedger'
    backup = DropboxBackup(dropbox)
    source = tmp_path / 'household.xlsx'
    source.write_bytes(b'v1')
    first = backup.copy(source)
    source.write_bytes(b'v2')
    second = backup.copy(source)
    assert first is not None and second is not None
    assert first['backup'] != second['backup']
    assert first['backup'].read_bytes() == b'v1'
    assert second['backup'].read_bytes() == b'v2'
    assert len(list((dropbox / 'backup').glob('household_*.xlsx'))) == 2


def test_backup_destination_probes_until_unused(tmp_path: Path) -> None:
    """同じ時刻値で繰り返し呼んでも、マイクロ秒・連番を付けて未使用のパスを返す

    Args:
        tmp_path: pytest の一時ディレクトリ
    """
    source = tmp_path / 'household.xlsx'
    backup_dir = tmp_path / 'backup'
    backup_dir.mkdir()
    now = datetime(2026, 9, 20, 12, 0, 0, 123456)
    names = []
    for _ in range(4):
        dest = backup_destination(source, backup_dir, now)
        dest.write_bytes(b'x')
        names.append(dest.name)

    assert names == [
        'household_20260920_120000.xlsx',
        'household_20260920_120000_123456.xlsx',
        'household_20260920_120000_123456_01.xlsx',
        'household_20260920_120000_123456_02.xlsx',
    ]
    assert sorted(names) == names  # prune_backups は名前順に古いものから消すので、生成順と一致する必要がある
