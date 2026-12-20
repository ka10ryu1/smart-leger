"""pytest 共通フィクスチャ"""

from __future__ import annotations

import json
import shutil
import threading
from dataclasses import dataclass
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable, Iterator

import pytest

from smart_ledger.config import PROJECT_ROOT, Config
from smart_ledger.constants import CATEGORY_DESCRIPTIONS, DEFAULT_CATEGORIES
from smart_ledger.models import Transaction
from smart_ledger.services import zip_archive
from smart_ledger.services.backup import DropboxBackup
from smart_ledger.services.excel_repository import ExcelRepository, default_ledger


@pytest.fixture
def fixtures_dir() -> Path:
    """tests/fixtures のパス"""
    return Path(__file__).parent / 'fixtures'


@pytest.fixture
def fixture_csv_bytes(fixtures_dir: Path) -> bytes:
    """架空データの CP932 明細 CSV

    Args:
        fixtures_dir: tests/fixtures のパス
    """
    return (fixtures_dir / 'sample_statement_cp932.csv').read_bytes()


@pytest.fixture
def fixture_bank_csv_bytes(fixtures_dir: Path) -> bytes:
    """架空データの CP932 銀行口座明細 CSV（住宅ローン 3 行・売電 2 行と、対象外の 4 行）

    Args:
        fixtures_dir: tests/fixtures のパス
    """
    return (fixtures_dir / 'sample_bank_cp932.csv').read_bytes()


@pytest.fixture
def categories() -> list[str]:
    """初期カテゴリ（constants.DEFAULT_CATEGORIES）"""
    return list(DEFAULT_CATEGORIES)


@pytest.fixture
def criteria() -> dict[str, str]:
    """初期カテゴリの 名前 → 既定説明（Jev の criteria）"""
    return dict(CATEGORY_DESCRIPTIONS)


@pytest.fixture
def repo(tmp_path: Path) -> ExcelRepository:
    """一時ディレクトリ上の Excel リポジトリ（Dropbox 無効）

    Args:
        tmp_path: pytest の一時ディレクトリ
    """
    return ExcelRepository(tmp_path / 'household.xlsx', backup_dir=tmp_path / 'backup', dropbox=DropboxBackup(None))


@pytest.fixture
def test_config(tmp_path: Path) -> Config:
    """一時ディレクトリを使うテスト用 Config（API キー・Dropbox 無し）

    Args:
        tmp_path: pytest の一時ディレクトリ
    """
    data_dir = tmp_path / 'data'
    return Config(
        data_dir=data_dir,
        excel_path=data_dir / 'household.xlsx',
        backup_dir=data_dir / 'backup',
        staging_dir=data_dir / 'staging',
        log_dir=tmp_path / 'logs',
        dropbox_path=None,
        typesafe_api_key=None,
        confidence_threshold=0.85,
        secret_key='test',
    )


@dataclass(frozen=True)
class ArchivePc:
    """ZIP のバックアップ／復元テスト用の PC（アプリのフォルダと正本）"""

    root: Path
    excel_path: Path

    @property
    def backup_dir(self) -> Path:
        """世代バックアップのフォルダ"""
        return self.excel_path.parent / 'backup'


@pytest.fixture
def no_repo_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """ZIP のバックアップ／復元が作業ツリーの正本（実データ）を指したらテストを止める

    load_config は既定の正本と相対パスの起点を config.PROJECT_ROOT にするため、環境変数で一時ディレクトリを
    指定し忘れたテストが data/household.xlsx を置き換えないようにする（zip_archive.load_config_isolated を経由する全処理が対象）

    Args:
        monkeypatch: zip_archive の load_config を差し替える
    """
    real_load_config = zip_archive.load_config

    def load_config_outside_repo(env_file: Path | None = None) -> Config:
        """作業ツリーの正本（既定の data/household.xlsx など）を指す設定なら、復元・バックアップの前にテストを止める

        Args:
            env_file: 読み込む .env
        """
        config = real_load_config(env_file)
        if config.excel_path.resolve().is_relative_to(PROJECT_ROOT.resolve()):
            pytest.fail(f'テストが作業ツリーの正本を指しています: {config.excel_path}')

        return config

    monkeypatch.setattr(zip_archive, 'load_config', load_config_outside_repo)


@pytest.fixture
def make_pc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_repo_ledger: None,
    env_names: tuple[str, ...] = (
        'SMART_LEDGER_EXCEL_PATH',
        'DROPBOX_SMART_LEDGER_PATH',
        'TYPESAFE_API_KEY',
        'TYPESAFE_MODEL',
        'TYPESAFE_BASE_URL',
        'CLASSIFICATION_CONFIDENCE_THRESHOLD',
        'BACKUP_GENERATIONS',
        'FLASK_SECRET_KEY',
        'SMART_LEDGER_PORT',
        'FLASK_DEBUG',
        'SMART_LEDGER_LAN',
        'SMART_LEDGER_LAN_ADDRESS',
    ),
) -> Callable[..., ArchivePc]:
    """一時ディレクトリに PC を作る関数を返す（作った PC の正本を環境変数 SMART_LEDGER_EXCEL_PATH で有効にする）

    実データに触れないよう設定の環境変数を消し、アプリは停止中として扱う（起動判定はテスト側で差し替える）

    Args:
        tmp_path: pytest の一時ディレクトリ
        monkeypatch: 環境変数と起動判定を差し替える
        no_repo_ledger: 作業ツリーの正本を指したら止める
        env_names: テスト前に消す設定の環境変数
    """
    for name in env_names:
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setattr(zip_archive, 'app_state', lambda port: 'stopped')

    def make(name: str, excel_name: str = 'household.xlsx', memo: str | None = '旧 PC') -> ArchivePc:
        """PC を作る

        Args:
            name: PC のフォルダ名
            excel_name: 正本のファイル名
            memo: 正本の明細に入れるメモ（None なら正本を作らない）
        """
        root = tmp_path / name
        excel_path = root / 'data' / excel_name
        (excel_path.parent / 'backup').mkdir(parents=True)
        shutil.copyfile(PROJECT_ROOT / '.env.example', root / '.env.example')
        monkeypatch.setenv('SMART_LEDGER_EXCEL_PATH', str(excel_path))
        if memo is not None:
            data = default_ledger()
            data.transactions.append(
                Transaction(
                    id='t1',
                    usage_date=date(2026, 1, 5),
                    merchant_raw='テスト商店',
                    merchant_normalized='テスト商店',
                    amount=1200,
                    category='食費',
                    memo=memo,
                )
            )
            repo = ExcelRepository(excel_path, backup_generations=0)
            repo.save(data)
            repo.save(data)  # 2 回目の保存で世代バックアップを 1 つ作る

        return ArchivePc(root=root, excel_path=excel_path)

    return make


@pytest.fixture
def health_server() -> Iterator[int]:
    """/health に Smart Ledger として応答するローカル HTTP サーバーのポート"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # メソッド名は http.server の規約
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'status': 'ok', 'app': 'smart-ledger'}).encode('utf-8'))

        def log_message(self, *args: object) -> None:
            return

    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()
