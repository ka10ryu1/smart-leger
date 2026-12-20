"""引っ越し・復旧用 ZIP のバックアップ／復元コマンド（backup.cmd / restore.cmd が呼び出す。対話はしない）

python -m smart_ledger.archive_cli backup --output D:\\SmartLedgerBackup [--include-env]
python -m smart_ledger.archive_cli restore D:\\SmartLedgerBackup\\smart-ledger-backup_YYYYMMDD_HHMMSS.zip [--overwrite]

終了コード: 0 成功 / 1 失敗 / 3 既存の正本があり --overwrite の指定が必要（restore.cmd はこのときだけ確認ダイアログを出す）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import PROJECT_ROOT
from .services.zip_archive import ArchiveError, create_backup, load_config_isolated
from .services.zip_restore import OverwriteRequired, restore_archive


def main(argv: list[str] | None = None, project_root: Path = PROJECT_ROOT, overwrite_exit_code: int = 3) -> int:
    """引数を解釈してバックアップまたは復元を行い、結果と案内を表示する

    Args:
        argv: コマンドライン引数（None なら sys.argv）
        project_root: アプリのフォルダ（.env・.env.example の場所）
        overwrite_exit_code: 既存の正本があり上書きの指定が必要なときの終了コード

    Returns:
        終了コード
    """
    parser = argparse.ArgumentParser(
        prog='python -m smart_ledger.archive_cli', description='Smart Ledger の ZIP バックアップ／復元'
    )
    commands = parser.add_subparsers(dest='command', required=True)
    backup = commands.add_parser('backup', help='正本と世代バックアップを日付付きの ZIP にまとめる')
    backup.add_argument('--output', type=Path, required=True, help='ZIP の出力先フォルダ(アプリのフォルダの外)')
    backup.add_argument('--include-env', action='store_true', help='.env(API キーなど)も含める')
    restore = commands.add_parser('restore', help='ZIP から正本と世代バックアップを復元する')
    restore.add_argument('zip', type=Path, help='backup で作成した ZIP')
    restore.add_argument('--overwrite', action='store_true', help='既存の正本を置き換える(退避してから置き換える)')
    args = parser.parse_args(argv)
    try:
        if args.command == 'backup':
            config = load_config_isolated(project_root / '.env')
            result = create_backup(config, args.output, project_root, include_env=args.include_env)
            done = f'バックアップを作成しました: {result.path}'
        else:
            result = restore_archive(args.zip, project_root, overwrite=args.overwrite)
            done = '復元が完了しました。start.cmd で起動して内容を確認してください。'
    except OverwriteRequired as exc:
        print(exc)
        return overwrite_exit_code
    except ArchiveError as exc:
        print(f'エラー: {exc}')
        return 1
    except OSError as exc:
        print(f'エラー: ファイルの読み書きに失敗しました: {exc}')
        return 1

    for note in result.notes:
        print(note)

    print(done)
    return 0


if __name__ == '__main__':
    sys.exit(main())
