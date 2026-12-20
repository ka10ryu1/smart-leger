# Smart Ledger の引っ越し・復旧用 ZIP バックアップ(root の backup.cmd から呼び出す内部スクリプト)
#   処理本体は python -m smart_ledger.archive_cli backup。引数を省略するとダイアログで出力先と .env の同梱を選ぶ
#   例: .\backup.cmd -Output D:\SmartLedgerBackup [-IncludeEnv] [-NoPause]
param([string]$Output, [switch]$IncludeEnv, [switch]$NoPause)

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

    if (-not $Output) {
        # ダブルクリック時: Windows 標準のダイアログで出力先と .env の同梱を選ぶ
        Add-Type -AssemblyName System.Windows.Forms
        $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
        $dialog.Description = "バックアップ ZIP の保存先フォルダを選んでください(PC 内、USB メモリ、NAS の共有フォルダなど。アプリのフォルダの外)"
        if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { Cancel "保存先が選ばれなかったため中止しました。" }
        $Output = $dialog.SelectedPath

        if ((Test-Path ".env") -and -not $IncludeEnv) {
            $message = ".env(API キーなどの設定)も ZIP に含めますか？`n`n" +
                "ZIP は暗号化されません。含めた ZIP は API キーを含むため、取り扱いに注意してください。`n" +
                "含めない場合は、新しい PC で .env を設定し直します。"
            $answer = [System.Windows.Forms.MessageBox]::Show($message, "Smart Ledger バックアップ",
                [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Warning,
                [System.Windows.Forms.MessageBoxDefaultButton]::Button2)
            $IncludeEnv = $answer -eq [System.Windows.Forms.DialogResult]::Yes
        }
    }

    $arguments = @("-m", "smart_ledger.archive_cli", "backup", "--output", $Output)
    if ($IncludeEnv) { $arguments += "--include-env" }
    Write-Host "Smart Ledger のバックアップを作成しています..." -ForegroundColor Cyan
    $env:PYTHONUTF8 = "1"
    $ErrorActionPreference = "Continue"
    & $venvPython @arguments
    $exitCode = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($exitCode -ne 0) { Fail "バックアップを作成できませんでした。上のメッセージを確認してください。" }
    Finish 0
} catch {
    Fail "予期しないエラー: $($_.Exception.Message)"
}
