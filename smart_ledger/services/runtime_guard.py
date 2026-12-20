"""起動中の Smart Ledger と Excel のロックの確認（app.py の二重起動ガードと ZIP のバックアップ／復元で共用する）

起動中かどうかは 2 段階で判定する。まずソケットの bind でポートが空いているかを確かめ（空いていれば停止中）、
bind できないときだけ /health で Smart Ledger かどうかを問い合わせる。空きポートへの接続が「接続拒否」ではなく
タイムアウトになる Windows 環境があり、接続確認だけでは空きポートを使用中と誤判定するため
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Literal

from ..constants import APP_ID


def port_is_free(host: str, port: int) -> bool:
    """werkzeug のサーバーがそのアドレスに bind できるか（待ち受け中のサーバーが無いか）を確かめる

    接続を試す方法だと、環境によって空きポートへの接続が「接続拒否」ではなくタイムアウトになり
    使用中と誤判定するため、bind の成否で判断する。ソケットオプションは OS で分ける。
    Windows 以外では werkzeug と同じく SO_REUSEADDR を付ける（停止直後の TIME_WAIT が残っていても werkzeug は
    bind できるので空きと判定する。待ち受け中のソケットがあれば SO_REUSEADDR 付きでも失敗する）。
    Windows では werkzeug と違って付けない（付けると待ち受け中のサーバーがいても bind が成功して
    二重起動を検出できない。Windows は TIME_WAIT だけなら素の bind が成功するので付けなくても再起動できる）

    Args:
        host: bind するアドレス（Windows では 127.0.0.1 と 0.0.0.0 が別アドレス扱いで互いに衝突せず、
            ホストが違うと待ち受け中でも空きと判定されるため、呼び出し側は両方を確かめる）
        port: ポート番号

    Returns:
        True: 空いている / False: 何かが待ち受け中（または bind 権限が無い）
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name != 'nt':
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

            sock.bind((host, port))
    except OSError:
        return False

    return True


def running_instance(url: str, timeout: float = 2.0, app_id: str = APP_ID) -> bool | None:
    """そのポートで応答しているのが Smart Ledger かどうかを /health の app 識別子で確かめる

    Args:
        url: 'http://127.0.0.1:5000' のようなベース URL
        timeout: 接続タイムアウト秒
        app_id: /health が返す app の値（routes.common.health と同じ constants.APP_ID）

    Returns:
        True: Smart Ledger が応答した /
        False: 接続は拒否されないが Smart Ledger と確認できない（別のプログラムが応答した、または timeout 内に応答が無い）/
        None: 接続が拒否された（誰も待ち受けていない）。空きポートへの接続がタイムアウトになる環境では
        空きでも False になるので、空きかどうかの判定には port_is_free を先に使う
    """
    # HTTP_PROXY やレジストリのプロキシを経由すると、プロキシの応答(接続拒否など)をアプリの状態と取り違えるので直接つなぐ
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f'{url}/health', timeout=timeout) as response:
            body = response.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError:
        return False  # 応答はあるが /health が無い → 別のプログラム
    except http.client.HTTPException:
        return False  # HTTP として解釈できない応答 → 別のプログラム
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return None  # 接続拒否 → ポートは空き

        return False  # 接続段階のタイムアウトなど → 空きとは判断しない
    except ConnectionRefusedError:
        return None
    except OSError:
        return False  # 接続後の読み取りタイムアウトなど → 何かが待ち受けているので空きとは判断しない

    try:
        payload = json.loads(body)
    except ValueError:
        return False  # JSON でない応答 → 別のプログラム

    return isinstance(payload, dict) and payload.get('app') == app_id


def app_state(port: int) -> Literal['running', 'stopped', 'unknown']:
    """そのポートで Smart Ledger が起動中かを app.py の二重起動ガードと同じ方法（bind → /health）で判定する

    Args:
        port: 確かめるポート番号

    Returns:
        'running': Smart Ledger が応答した /
        'stopped': 0.0.0.0 と 127.0.0.1 の両方で bind できた、または 127.0.0.1 への接続が拒否された
        （Smart Ledger は 127.0.0.1 か 0.0.0.0 で待ち受けるので、拒否されれば起動していない）/
        'unknown': 何かが待ち受けているが Smart Ledger と確認できない
    """
    if all(port_is_free(host, port) for host in ('0.0.0.0', '127.0.0.1')):
        return 'stopped'

    answer = running_instance(f'http://127.0.0.1:{port}')
    if answer is None:
        return 'stopped'

    return 'running' if answer else 'unknown'


def env_file_port(env_file: Path, default: int = 5000, pattern: str = r'^\s*SMART_LEDGER_PORT\s*=\s*(\d+)') -> int:
    """start.ps1 と同じ規則で .env から SMART_LEDGER_PORT を読む（環境変数は見ない）

    start.ps1 は PowerShell の -match（大文字小文字を区別しない）で 1 行ずつ照合し、最後に一致した行の値を使う

    Args:
        env_file: .env のパス
        default: .env が無い、または一致する行が無いときのポート
        pattern: start.ps1 の照合パターン

    Returns:
        start.cmd が起動に使うポート番号
    """
    if not env_file.is_file():
        return default

    port = default
    for line in env_file.read_text(encoding='utf-8', errors='replace').splitlines():
        match = re.match(pattern, line, re.IGNORECASE)
        if match:
            port = int(match[1])

    return port


def excel_lock_problem(excel_path: Path) -> str | None:
    """正本が Excel などで開かれていないかを、書き込みモードで開けるかで確かめる（~$ ファイルは補助の手がかり）

    Windows の Excel は開いているブックを他のプロセスが書き込みで開けないようにロックする
    （ExcelRepository.ensure_writable と同じ判定）

    Args:
        excel_path: 正本 Excel のパス

    Returns:
        中断理由（開ける、または正本が無ければ None）
    """
    if not excel_path.exists():
        return None

    owner_file = excel_path.with_name(f'~${excel_path.name}')
    try:
        with open(excel_path, 'r+b'):
            pass
    except PermissionError:
        hint = f'(Excel の一時ファイル {owner_file.name} があります)' if owner_file.exists() else ''
        return f'{excel_path.name} が Excel などで開かれています{hint}。閉じてから再度実行してください。'
    except OSError as exc:
        return f'{excel_path.name} を開けるか確認できませんでした: {exc}'

    return None
