"""起動中の確認に使う .env のポートの読み取りと Excel のロック判定のテスト"""

from __future__ import annotations

import os
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from smart_ledger.services.runtime_guard import app_state, env_file_port, excel_lock_problem


def test_app_state_distinguishes_stopped_and_other_program() -> None:
    """誰も待ち受けていないポートは stopped、Smart Ledger 以外が応答するポートは unknown"""
    server = HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)  # GET に 501 を返す別のプログラム
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert app_state(port) == 'unknown'
    finally:
        server.shutdown()
        server.server_close()

    assert app_state(port) == 'stopped'


def test_app_state_ignores_proxy_settings(health_server: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP_PROXY が設定されていても、起動中の確認は 127.0.0.1 へ直接問い合わせる（プロキシの応答で停止中と誤判定しない）

    Args:
        health_server: Smart Ledger として応答するポート
        monkeypatch: プロキシの環境変数を設定する
    """
    with HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler) as closed:
        closed_port = closed.server_address[1]  # 閉じた後は接続を拒否するプロキシとして使う

    for name in ('HTTP_PROXY', 'http_proxy'):
        monkeypatch.setenv(name, f'http://127.0.0.1:{closed_port}')

    for name in ('NO_PROXY', 'no_proxy'):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setattr(urllib.request, '_opener', None)  # urlopen が先のテストで作ったプロキシ設定を使い回さないように

    assert app_state(health_server) == 'running'


def test_env_file_port_follows_start_ps1_rules(tmp_path: Path) -> None:
    """.env が無ければ 5000、大文字小文字を区別せず最後に一致した行を使い、コメント行は読まない

    Args:
        tmp_path: .env を置く一時ディレクトリ
    """
    env_file = tmp_path / '.env'
    assert env_file_port(env_file) == 5000

    env_file.write_text(
        'SMART_LEDGER_PORT=5001\n# SMART_LEDGER_PORT=5002\nsmart_ledger_port = 5003\n', encoding='utf-8'
    )
    assert env_file_port(env_file) == 5003

    env_file.write_text('SMART_LEDGER_PORT=\n', encoding='utf-8')
    assert env_file_port(env_file) == 5000


@pytest.mark.skipif(os.name == 'nt' or os.geteuid() == 0, reason='POSIX の権限で Excel のロックを再現する')
def test_excel_lock_problem_uses_write_open_and_owner_file_hint(tmp_path: Path) -> None:
    """正本が無い・開ける場合は None、書き込みで開けなければ ~$ ファイルの手がかりを添えて中断理由を返す

    Args:
        tmp_path: 正本を置く一時ディレクトリ
    """
    excel = tmp_path / 'household.xlsx'
    assert excel_lock_problem(excel) is None

    excel.write_bytes(b'x')
    (tmp_path / '~$household.xlsx').write_bytes(b'')
    assert excel_lock_problem(excel) is None  # ~$ ファイルだけでは中断しない

    excel.chmod(0o444)
    problem = excel_lock_problem(excel)
    assert problem is not None
    assert 'Excel などで開かれています' in problem
    assert '~$household.xlsx' in problem
