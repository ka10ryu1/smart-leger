# Smart Ledger の引っ越し・復旧用 ZIP からの復元(root の restore.cmd から呼び出す内部スクリプト)
#   処理本体は python -m smart_ledger.archive_cli restore。引数を省略するとダイアログで ZIP を選び、既存の正本があれば確認する
#   例: .\restore.cmd -Zip D:\SmartLedgerBackup\smart-ledger-backup_YYYYMMDD_HHMMSS.zip [-Overwrite] [-NoPause]
param([string]$Zip, [switch]$Overwrite, [switch]$NoPause)

$ErrorActionPreference = "Stop"
# Resolve-Path は UNC パス (\\wsl.localhost\...) に "Microsoft.PowerShell.Core\FileSystem::" を付け ".." も残すため GetFullPath で正規化する
$projectRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\.."))
# \\wsl.localhost\... など UNC 上のフォルダは WSL 側の .venv(Linux 用)と共有されるため、Windows 用の環境は別名にする
$venvName = if ($projectRoot -like "\\*") { ".venv-windows" } else { ".venv" }
Set-Location -LiteralPath $projectRoot

function Finish([int]$code) {
    if (-not $NoPause) {
        Write-Host ""
        Read-Host "Enter キーを押すとこのウィンドウを閉じます" | Out-Null
    }
    exit $code
}

function Fail([string]$message) {
    Write-Host ""
    Write-Host "エラー: $message" -ForegroundColor Red
    Finish 1
}

# ダイアログのキャンセルや確認で「いいえ」を選んだときはエラーにせず、終了コード 3(何も変更していない)で終える
function Cancel([string]$message) {
    Write-Host ""
    Write-Host $message -ForegroundColor Yellow
    Finish 3
}

try {
    $venvPython = Join-Path $projectRoot "$venvName\Scripts\python.exe"
    if (-not (Test-Path $venvPython)) {
        Fail "仮想環境が見つかりません。先に setup.cmd を実行してください。"
    }

    # ダブルクリック時(-Zip なし)は Windows 標準のダイアログで ZIP を選び、既存の正本の置き換えを確認する
    $interactive = -not $Zip
    if ($interactive) {
        Add-Type -AssemblyName System.Windows.Forms
        $dialog = New-Object System.Windows.Forms.OpenFileDialog
        $dialog.Title = "復元する Smart Ledger のバックアップ ZIP を選んでください"
        $dialog.Filter = "Smart Ledger バックアップ (*.zip)|*.zip"
        if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { Cancel "ZIP が選ばれなかったため中止しました。" }
        $Zip = $dialog.FileName
    }

    Write-Host "Smart Ledger と Excel を終了してから実行してください。ZIP を確認しています..." -ForegroundColor Cyan
    $arguments = @("-m", "smart_ledger.archive_cli", "restore", $Zip)
    if ($Overwrite) { $arguments += "--overwrite" }
    $env:PYTHONUTF8 = "1"
    # 終了コード 3 は既存の正本があり --overwrite が必要(何も変更していない)。ダブルクリック時はダイアログで確認してから付けて再実行し、
    # 引数で実行したときはエラーにせず中止(終了コード 3)で終える(上書きする場合は -Overwrite を付けて実行し直す)
    $ErrorActionPreference = "Continue"
    & $venvPython @arguments
    $exitCode = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($exitCode -eq 3 -and -not $interactive) { Cancel "復元を中止しました。データは変更していません。" }
    if ($exitCode -eq 3) {
        $message = "この PC には既存の正本があります。`n`n" +
            "現在の正本と世代バックアップを pre_restore_YYYYMMDD_HHMMSS フォルダに退避してから、ZIP の内容で置き換えます。続けますか？"
        $answer = [System.Windows.Forms.MessageBox]::Show($message, "Smart Ledger 復元",
            [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Warning,
            [System.Windows.Forms.MessageBoxDefaultButton]::Button2)
        if ($answer -ne [System.Windows.Forms.DialogResult]::Yes) { Cancel "復元を中止しました。データは変更していません。" }
        $ErrorActionPreference = "Continue"
        & $venvPython @arguments --overwrite
        $exitCode = $LASTEXITCODE
        $ErrorActionPreference = "Stop"
    }
    if ($exitCode -ne 0) { Fail "復元できませんでした。上のメッセージを確認してください。" }
    Finish 0
} catch {
    Fail "予期しないエラー: $($_.Exception.Message)"
}
