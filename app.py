"""Smart Ledger 起動スクリプト

python app.py                 # http://localhost:5000
python app.py --open-browser  # 起動後にブラウザを開く（start.cmd が使用）

.env の SMART_LEDGER_LAN=1 のときだけ 0.0.0.0 で待ち受け、自宅 LAN のスマホから PIN を入力して開けるようにする
（--open-browser では「スマホで開く」画面を開く。FLASK_DEBUG=1 との併用は起動を拒否する）。
LAN モードでないときは 127.0.0.1 だけで待ち受ける。

同じポートで既に Smart Ledger が動いている場合は 2 つ目を起動せず、既存のものをブラウザで開いて終了する
（Windows では同じポートに 2 つのサーバーが同居でき、古い方が応答し続ける事故が起きるため）。
判定は 2 段階で行う。まずソケットの bind でポートが空いているかを確かめ（空いていればそのまま起動）、
bind できないときだけ /health で Smart Ledger かどうかを問い合わせる。空きポートへの接続が「接続拒否」ではなく
タイムアウトになる Windows 環境があり、接続確認だけでは空きポートを使用中と誤判定するため。
bind できず Smart Ledger とも確認できない場合（別のプログラム、応答しないインスタンス、予約済みポート）は
メッセージを出して終了コード 1 で終わる
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser

from smart_ledger import create_app
from smart_ledger.config import load_config
from smart_ledger.services.runtime_guard import port_is_free, running_instance


def main(browser_delay_seconds: float = 1.2) -> int:
    """引数を解釈して Flask を起動する

    Args:
        browser_delay_seconds: --open-browser 指定時にブラウザを開くまでの待ち秒数

    Returns:
        終了コード（既に起動済みなら 0、ポートを bind できず Smart Ledger とも確認できない、
        または LAN モードでデバッグが有効なら 1）
    """
    parser = argparse.ArgumentParser(description='Smart Ledger')
    parser.add_argument('--open-browser', action='store_true', help='起動後にブラウザで開く')
    parser.add_argument('--port', type=int, default=None)
    args = parser.parse_args()

    config = load_config()
    port = args.port or config.port
    url = f'http://localhost:{port}'
    if config.lan and config.debug:
        # Werkzeug のデバッガーはブラウザからコードを実行できるため、LAN に公開しない
        print('SMART_LEDGER_LAN=1 と FLASK_DEBUG=1 は同時に使えません。.env の FLASK_DEBUG を 0 にしてください。')
        return 1

    host = '0.0.0.0' if config.lan else '127.0.0.1'
    open_url = f'{url}/lan' if config.lan else url  # LAN モードでは QR コードと PIN の「スマホで開く」画面を開く

    # debug リローダーの子プロセスは親が同じポートを確認済みなので飛ばす。
    # bind できれば空きポートなので接続確認はせず起動する（接続確認は環境によりタイムアウトで空きを使用中と誤判定するため）。
    # Windows では 0.0.0.0 と 127.0.0.1 が別アドレス扱いで互いに衝突しないため、LAN モードかどうかに関係なく両方確かめる
    # （LAN モードと通常の起動が同じ Excel を別々に保存しないようにする）
    reloader_child = os.environ.get('WERKZEUG_RUN_MAIN') == 'true'
    if not reloader_child and not all(port_is_free(bind_host, port) for bind_host in ('0.0.0.0', '127.0.0.1')):
        already = running_instance(f'http://127.0.0.1:{port}')  # 0.0.0.0 には接続できない
        if already is True:
            print(f'Smart Ledger は既に起動しています: {url}  (このウィンドウは閉じて構いません)')
            if config.lan:
                print(
                    '起動中の Smart Ledger が LAN モードでない場合は、そのウィンドウを閉じてから起動し直してください。'
                )

            if args.open_browser:
                webbrowser.open(open_url)

            return 0

        if already is None:
            # bind はできないのに接続は拒否される: OS や他のプログラムがポートを予約している、権限が無い、
            # または別のプログラムが 127.0.0.1 以外のアドレスでだけ待ち受けている
            print(
                f'ポート {port} を使用できません(予約済み、権限が無い、または別のプログラムが使用中)。.env の SMART_LEDGER_PORT を変更してください。'
            )
            return 1

        print(
            f'ポート {port} は使用中ですが Smart Ledger の応答を確認できませんでした'
            '(別のプログラム、または応答しない起動中のインスタンス)。'
            '起動中のウィンドウを閉じるか、.env の SMART_LEDGER_PORT を変更してください。'
        )
        return 1

    app = create_app(config)
    if args.open_browser and (not config.debug or reloader_child):
        threading.Timer(browser_delay_seconds, lambda: webbrowser.open(open_url)).start()

    print(f'Smart Ledger: {url}  (終了は Ctrl+C)')
    if config.lan:
        address = app.extensions['smart_ledger'].lan.address  # TRUSTED_HOSTS と QR コードに使う起動時の値
        if address:
            print(f'スマホから: http://{address}:{port}/  (PIN は PC の「スマホで開く」画面 {url}/lan に表示)')
        else:
            print('LAN の IP アドレスを取得できませんでした。Wi-Fi への接続を確認してください。')

    app.run(host=host, port=port, debug=config.debug, use_reloader=config.debug)
    return 0


if __name__ == '__main__':
    sys.exit(main())
