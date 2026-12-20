"""Windows 用ランチャーの配置と参照先を検証するテスト"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ('launcher_name', 'script_name'),
    [
        ('setup.cmd', 'setup.ps1'),
        ('start.cmd', 'start.ps1'),
        ('backup.cmd', 'backup.ps1'),
        ('restore.cmd', 'restore.ps1'),
    ],
)
def test_windows_launcher_targets_internal_powershell(launcher_name: str, script_name: str) -> None:
    """ルートの cmd だけを入口にし、参照先の PowerShell 実装が存在する

    Args:
        launcher_name: 利用者が実行する cmd の名前
        script_name: cmd から呼び出す内部 PowerShell スクリプトの名前
    """
    launcher = (ROOT / launcher_name).read_text(encoding='ascii')
    script = ROOT / 'scripts' / 'windows' / script_name

    assert f'%~dp0scripts\\windows\\{script_name}' in launcher
    assert script.is_file()
    assert not (ROOT / script_name).exists()

    implementation = script.read_text(encoding='utf-8-sig')
    assert 'Join-Path $PSScriptRoot "..\\.."' in implementation
    assert 'Set-Location -LiteralPath $projectRoot' in implementation


def test_setup_uses_locked_uv_environment() -> None:
    """セットアップが uv.lock に従って Python と依存関係を同期する"""
    setup = (ROOT / 'scripts' / 'windows' / 'setup.ps1').read_text(encoding='utf-8-sig')

    assert 'Get-Command "uv"' in setup
    assert 'sync --locked --python 3.12' in setup
    assert 'Read-Host "uv が見つかりません。winget でインストールしますか？ [Y/n]"' in setup
    assert 'install --id=astral-sh.uv -e --accept-source-agreements --accept-package-agreements' in setup
    assert 'winget upgrade --id=astral-sh.uv -e' in setup
    assert 'uv self update' in setup
    assert 'pip install' not in setup


def test_start_uses_synced_venv_without_uv_overhead() -> None:
    """通常起動は同期済み仮想環境を直接使い uv の確認処理を挟まない"""
    start = (ROOT / 'scripts' / 'windows' / 'start.ps1').read_text(encoding='utf-8-sig')

    assert 'Join-Path $projectRoot "$venvName\\Scripts\\python.exe"' in start
    assert 'uv run' not in start


def test_unc_folder_uses_separate_windows_venv() -> None:
    """UNC 上では WSL の .venv と衝突しないよう setup と start が同じ Windows 用環境名を使う"""
    scripts = {
        name: (ROOT / 'scripts' / 'windows' / name).read_text(encoding='utf-8-sig')
        for name in ('setup.ps1', 'start.ps1')
    }
    decision = '$venvName = if ($projectRoot -like "\\\\*") { ".venv-windows" } else { ".venv" }'

    for script in scripts.values():
        assert decision in script

    assert '$env:UV_PROJECT_ENVIRONMENT = Join-Path $projectRoot $venvName' in scripts['setup.ps1']
    assert '.venv-windows/' in (ROOT / '.gitignore').read_text(encoding='utf-8').splitlines()


@pytest.mark.parametrize(
    ('script_name', 'parameters', 'command'),
    [
        (
            'backup.ps1',
            'param([string]$Output, [switch]$IncludeEnv, [switch]$NoPause)',
            '"backup", "--output", $Output',
        ),
        ('restore.ps1', 'param([string]$Zip, [switch]$Overwrite, [switch]$NoPause)', '"restore", $Zip'),
    ],
)
def test_archive_scripts_wrap_python_cli(script_name: str, parameters: str, command: str) -> None:
    """バックアップ／復元は同期済み仮想環境の Python で archive_cli を呼ぶ薄いラッパーで、引数を渡せば対話しない

    Args:
        script_name: 内部 PowerShell スクリプトの名前
        parameters: 非対話実行に使う引数の宣言
        command: archive_cli に渡すサブコマンドと引数
    """
    script = (ROOT / 'scripts' / 'windows' / script_name).read_text(encoding='utf-8-sig')

    assert parameters in script
    assert f'@("-m", "smart_ledger.archive_cli", {command})' in script


@pytest.mark.parametrize('name', ['backup', 'restore'])
def test_archive_launchers_wait_once_and_cancel_is_not_error(name: str) -> None:
    """待機は PowerShell 側だけで行い（cmd は終了コードを返すだけ）、ダイアログのキャンセルはエラーにしない

    Args:
        name: backup または restore
    """
    launcher = (ROOT / f'{name}.cmd').read_text(encoding='ascii')
    script = (ROOT / 'scripts' / 'windows' / f'{name}.ps1').read_text(encoding='utf-8-sig')

    assert 'pause' not in launcher
    assert 'exit /b %errorlevel%' in launcher
    assert 'function Cancel([string]$message)' in script
    assert 'Finish 3' in script
    assert not [line for line in script.splitlines() if 'Fail' in line and '中止' in line]
    assert 'Join-Path $projectRoot "$venvName\\Scripts\\python.exe"' in script
    assert 'System.Windows.Forms' in script
    assert 'uv run' not in script


def test_restore_without_overwrite_cancels_with_exit_code_3() -> None:
    """引数で実行して既存の正本があるとき（archive_cli の終了コード 3）は、エラーにせず中止として終了コード 3 で終える"""
    script = (ROOT / 'scripts' / 'windows' / 'restore.ps1').read_text(encoding='utf-8-sig')

    assert (
        'if ($exitCode -eq 3 -and -not $interactive) { Cancel "復元を中止しました。データは変更していません。" }'
        in script
    )
    assert script.index('-not $interactive) { Cancel') < script.index('if ($exitCode -ne 0) { Fail')


@pytest.mark.skipif(shutil.which('git') is None, reason='git が必要')
@pytest.mark.parametrize(
    ('path', 'ignored'),
    [
        ('.env', True),
        ('.env.restored', True),
        ('.env.restored.1', True),
        ('.env.restore-tmp', True),
        ('data/pre_restore_20260101_000000/.env', True),
        ('data/pre_restore_20260101_000000/household.xlsx', True),
        ('.env.example', False),
    ],
)
def test_restored_env_files_are_ignored_but_example_is_not(path: str, ignored: bool) -> None:
    """復元で作る .env.restored・その別名・退避ファイルは Git 管理外で、.env.example は管理対象のまま

    Args:
        path: リポジトリ内の相対パス
        ignored: 無視されるべきか
    """
    result = subprocess.run(
        ['git', '-C', str(ROOT), 'check-ignore', '--no-index', '-q', path], capture_output=True, check=False
    )
    if result.returncode not in (0, 1):  # UNC 上の safe.directory など、git がリポジトリとして扱えない環境
        pytest.skip(f'git check-ignore を実行できません: returncode={result.returncode}')

    assert (result.returncode == 0) is ignored
