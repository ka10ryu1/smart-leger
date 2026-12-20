"""引っ越し・復旧用の ZIP バックアップの作成と、ZIP の検証・展開（復元と作成直後の自己検証で共用する）

ZIP に入れるのは manifest.json・household.xlsx（正本。元の名前に関係なくこの論理名）・backup/<世代>.xlsx・
任意の .env だけで、ソースコードや仮想環境・ログ・staging は入れない。
作成は 正本と backup/ を一時ディレクトリへコピー → コピーを検証・ハッシュ計算 → ZIP にする → ZIP を展開して検証 →
出力先へ .partial の名前でコピー → ハッシュを照合して os.replace の順で行い、失敗や中断で完成品の名前を残さない。
manifest には旧 PC のユーザー名・絶対パス・設定値を書かない
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from ..config import PROJECT_ROOT, Config, load_config
from ..constants import (
    APP_ID,
    ARCHIVE_BACKUP_DIR,
    ARCHIVE_ENV,
    ARCHIVE_EXCEL,
    ARCHIVE_FORMAT_VERSION,
    ARCHIVE_MANIFEST,
)
from ..models import LedgerData
from .backup import backup_destination
from .excel_repository import ExcelRepository
from .runtime_guard import app_state, env_file_port, excel_lock_problem

logger = logging.getLogger(__name__)


class ArchiveError(Exception):
    """バックアップ／復元を中断する（メッセージは利用者向けの日本語）"""


@dataclass
class ArchiveResult:
    """バックアップ／復元の結果"""

    path: Path  # 作成した ZIP、または復元した正本
    notes: list[str] = field(default_factory=list)  # 利用者に表示する警告・案内（設定値は含めない）


@dataclass(frozen=True)
class Manifest:
    """検証済みの manifest の内容"""

    excel_stem: str  # 旧 PC の正本の stem（世代バックアップ名を新しい正本名に合わせるために使う）
    git_commit: str | None
    files: dict[str, tuple[int, str]]  # 論理パス → (サイズ, sha256)


def file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """ファイルの SHA-256 を 16 進文字列で返す

    Args:
        path: 対象ファイル
        chunk_size: 1 回に読むバイト数
    """
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)

    return digest.hexdigest()


def load_config_isolated(env_file: Path) -> Config:
    """プロセスの環境変数を変えずに .env を読んで Config を作る（load_dotenv が書き込んだ値を戻す）

    復元の前後で .env を読み直すため、先に読んだ .env の値が環境変数として残って優先されないようにする

    Args:
        env_file: 読み込む .env のパス
    """
    saved = dict(os.environ)
    try:
        return load_config(env_file)
    finally:
        os.environ.clear()
        os.environ.update(saved)


def validate_ledger(path: Path, required: tuple[str, ...] = ('transactions',)) -> LedgerData:
    """正本を openpyxl の read-only で開き、明細シートがあり全シートを読み込めることを確かめる（ファイルは作らない）

    明細シート以外は ExcelRepository.read_sheets と同じく無ければ空として扱う（シートを追加した後も古い正本を扱えるように）

    Args:
        path: 検証する Excel
        required: 正本と判断するのに必須のシート

    Returns:
        読み込んだデータ（件数の表示に使う）
    """
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # openpyxl は壊れ方によって様々な例外を投げる
        raise ArchiveError(f'正本の Excel を開けません(壊れているか Excel ではありません): {path.name}') from exc

    try:
        missing = [name for name in required if name not in wb.sheetnames]
        if missing:
            raise ArchiveError(f'正本にシートが不足しています: {", ".join(missing)}')

        try:
            return ExcelRepository(path).read_sheets(wb)
        except Exception as exc:  # 行の変換エラーなど
            raise ArchiveError(f'正本のデータを読み込めません: {path.name}') from exc
    finally:
        wb.close()


def ledger_summary(data: LedgerData) -> str:
    """正本の件数を利用者向けの 1 行にする

    Args:
        data: 読み込んだ正本
    """
    return (
        f'明細 {len(data.transactions)} 件、加盟店ルール {len(data.merchant_rules)} 件、'
        f'カテゴリ {len(data.categories)} 件、取込履歴 {len(data.imports)} 件、内訳 {len(data.allocations)} 件'
    )


def git_output(project_root: Path, args: list[str], timeout: float = 10.0) -> str | None:
    """git コマンドを読み取り専用で実行して標準出力を返す（Git が無い・失敗したら None）

    Args:
        project_root: リポジトリのフォルダ
        args: git に渡す引数
        timeout: タイムアウト秒
    """
    try:
        completed = subprocess.run(
            ['git', '-C', str(project_root), *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning('git command failed: command=%s error=%s', args[0], type(exc).__name__)
        return None

    if completed.returncode != 0:
        return None

    return completed.stdout.strip()


def git_state(project_root: Path) -> tuple[str | None, bool | None]:
    """HEAD のコミット SHA と、未コミット・未送信の変更が無いかを返す（push・checkout はしない）

    Args:
        project_root: リポジトリのフォルダ

    Returns:
        (コミット SHA（不明なら None）, 変更が無く送信済みなら True / 変更ありなら False / 確認できなければ None)
    """
    commit = git_output(project_root, ['rev-parse', 'HEAD'])
    if commit is None:
        return None, None

    status = git_output(project_root, ['status', '--porcelain'])
    ahead = git_output(project_root, ['rev-list', '--count', '@{u}..HEAD'])  # 上流ブランチが無ければ None
    if status is None or ahead is None:
        return commit, None

    return commit, status == '' and ahead == '0'


def watched_ports(config: Config, env_file: Path) -> list[int]:
    """起動確認するポート: load_config のポート（環境変数が優先）と start.ps1 と同じ規則で .env から読んだポート（重複は除く）

    Args:
        config: 有効な設定
        env_file: start.cmd が読む .env
    """
    return sorted({config.port, env_file_port(env_file)})


def app_states(ports: list[int]) -> dict[int, str]:
    """ポートごとの Smart Ledger の起動状態（runtime_guard.app_state）を返す

    Args:
        ports: 確かめるポート
    """
    return {port: app_state(port) for port in ports}


def ensure_free_space(directory: Path, needed: int) -> None:
    """directory のあるドライブに needed バイト以上の空きが無ければ中断する

    Args:
        directory: 書き込み先のフォルダ（存在すること）
        needed: 必要なバイト数
    """
    if shutil.disk_usage(directory).free < needed:
        raise ArchiveError(f'空き容量が足りません(必要: 約 {needed / 1024 / 1024:.0f} MB): {directory}')


def remove_quietly(path: Path) -> bool:
    """後片付けでファイルを消す（失敗しても処理は続け、ログに残す）

    Args:
        path: 削除するファイル

    Returns:
        消せた（または元から無い）なら True
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning('cleanup failed: file=%s error=%s', path.name, type(exc).__name__)
        return False

    return True


def leftover_work_note(work: Path) -> str | None:
    """一時フォルダを消せずに残った場合（Windows でウイルス対策ソフトが開いている等）の案内を返す

    tempfile.TemporaryDirectory(ignore_cleanup_errors=True) の後で呼び、処理自体は成功として扱う

    Args:
        work: 一時フォルダ

    Returns:
        案内（消えていれば None）
    """
    if not work.exists():
        return None

    logger.warning('temporary folder left: name=%s', work.name)
    return f'注意: 一時フォルダを削除できませんでした。家計簿のデータを含むため、手で削除してください: {work}'


# ------------------------------------------------------------------ 検証・展開
def entry_problem(name: str) -> str | None:
    """ZIP のエントリ名が安全で許可リストに一致するかを確かめる

    Args:
        name: ZIP のエントリ名

    Returns:
        拒否する理由（問題なければ None）
    """
    reserved = {'CON', 'PRN', 'AUX', 'NUL', *(f'{dev}{n}' for dev in ('COM', 'LPT') for n in range(1, 10))}
    if not name or name.startswith('/') or '\\' in name or ':' in name:
        return '絶対パス・ドライブ名・UNC・代替データストリーム'

    if any(ord(char) < 32 for char in name):
        return '制御文字'

    parts = name.split('/')
    for part in parts:
        if part in ('', '.', '..'):
            return '空の要素または親ディレクトリ参照'

        if part[-1] in ' .':
            return '末尾が空白またはドット'

        if part.split('.')[0].rstrip(' ').upper() in reserved:
            return 'Windows の予約名'

    if name in (ARCHIVE_MANIFEST, ARCHIVE_EXCEL, ARCHIVE_ENV):
        return None

    if len(parts) == 2 and parts[0] == ARCHIVE_BACKUP_DIR and parts[1].lower().endswith('.xlsx'):
        return None

    return '想定外のファイル'


def entry_type_problem(info: zipfile.ZipInfo) -> str | None:
    """通常ファイル以外（ディレクトリ・シンボリックリンク等）と暗号化されたエントリを拒否する

    Args:
        info: ZIP のエントリ

    Returns:
        拒否する理由（問題なければ None）
    """
    file_type = stat.S_IFMT(info.external_attr >> 16)  # Unix で作った ZIP だけが持つ種別（0 は種別なし）
    if info.is_dir() or info.external_attr & 0x10:  # 0x10 は MS-DOS のディレクトリ属性
        return 'ディレクトリのエントリ'

    if file_type not in (0, stat.S_IFREG):
        return 'シンボリックリンクなど通常ファイル以外'

    if info.flag_bits & 0x1:
        return '暗号化されたエントリ'

    return None


def check_entries(infos: list[zipfile.ZipInfo], max_files: int) -> dict[str, zipfile.ZipInfo]:
    """全エントリの名前・種別・重複（大文字小文字のみの違いを含む）・件数を確かめる

    Args:
        infos: ZIP のエントリ一覧
        max_files: manifest を除くファイル数の上限

    Returns:
        エントリ名 → ZipInfo
    """
    if len(infos) > max_files + 1:
        raise ArchiveError(f'ZIP のファイル数が上限({max_files} 件)を超えています')

    entries: dict[str, zipfile.ZipInfo] = {}
    folded: set[str] = set()
    for info in infos:
        name = info.filename
        problem = entry_problem(name) or entry_type_problem(info)
        if problem:
            raise ArchiveError(f'ZIP に使えないエントリがあります: {name!r}({problem})')

        if name.casefold() in folded:
            raise ArchiveError(f'ZIP に同じ名前(大文字小文字の違いを含む)のエントリが重複しています: {name!r}')

        entries[name] = info
        folded.add(name.casefold())

    return entries


def read_manifest(zf: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo], max_bytes: int) -> Manifest:
    """manifest.json を読み、アプリ識別子・形式・ファイル一覧を検証する

    Args:
        zf: 開いた ZIP
        entries: check_entries 済みのエントリ
        max_bytes: manifest.json のサイズ上限
    """
    info = entries.get(ARCHIVE_MANIFEST)
    if info is None:
        raise ArchiveError('manifest.json がありません(Smart Ledger のバックアップ ZIP ではありません)')

    if info.file_size > max_bytes:
        raise ArchiveError('manifest.json が大きすぎます')

    try:
        raw: Any = json.loads(zf.read(info).decode('utf-8'))
    except (ValueError, zipfile.BadZipFile, zlib.error) as exc:
        raise ArchiveError('manifest.json を読み込めません(ZIP が壊れている可能性があります)') from exc

    if not isinstance(raw, dict) or raw.get('app') != APP_ID:
        raise ArchiveError('Smart Ledger のバックアップ ZIP ではありません(アプリ識別子が違います)')

    if raw.get('format_version') != ARCHIVE_FORMAT_VERSION:
        raise ArchiveError(f'対応していない形式のバックアップです(形式: {raw.get("format_version")!r})')

    items = raw.get('files')
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ArchiveError('manifest.json のファイル一覧が不正です')

    files: dict[str, tuple[int, str]] = {}
    for item in items:
        path, size, digest = item.get('path'), item.get('size'), item.get('sha256')
        valid_size = (
            isinstance(size, int) and not isinstance(size, bool) and size >= 0
        )  # 負数で合計の上限を迂回させない
        if not isinstance(path, str) or not valid_size or not isinstance(digest, str) or path in files:
            raise ArchiveError('manifest.json のファイル一覧が不正です')

        files[path] = (size, digest)

    excel_stem = raw.get('excel_stem')
    git_commit = raw.get('git_commit')
    if not isinstance(excel_stem, str) or not excel_stem or not isinstance(git_commit, str | None):
        raise ArchiveError('manifest.json の内容が不正です')

    if ARCHIVE_EXCEL not in files:
        raise ArchiveError(f'正本({ARCHIVE_EXCEL})が含まれていません')

    if set(files) != set(entries) - {ARCHIVE_MANIFEST}:
        raise ArchiveError('ZIP の中身が manifest.json のファイル一覧と一致しません')

    return Manifest(excel_stem=excel_stem, git_commit=git_commit, files=files)


def copy_entry(zf: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path, size: int, digest: str) -> None:
    """エントリを展開し、manifest のサイズを超えたら止め、展開後のサイズと SHA-256 を照合する

    Args:
        zf: 開いた ZIP
        info: 展開するエントリ
        target: 展開先（存在しないこと）
        size: manifest のサイズ
        digest: manifest の SHA-256
    """
    hasher = hashlib.sha256()
    written = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zf.open(info) as source, open(target, 'xb') as output:
            while chunk := source.read(1024 * 1024):
                written += len(chunk)
                if written > size:
                    raise ArchiveError(f'{info.filename} が manifest のサイズを超えています')

                hasher.update(chunk)
                output.write(chunk)
    except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
        raise ArchiveError(f'{info.filename} が壊れています') from exc

    if written != size or hasher.hexdigest() != digest:
        raise ArchiveError(f'{info.filename} が manifest のハッシュと一致しません(ZIP が壊れている可能性があります)')


def extract_archive(
    zip_path: Path,
    dest: Path,
    max_files: int = 5000,
    max_total_bytes: int = 4 * 1024**3,
    max_manifest_bytes: int = 1024 * 1024,
) -> Manifest:
    """ZIP を検証して dest に展開する（名前・種別・manifest を確かめてから、上限を守りながら展開しハッシュを照合する）

    Args:
        zip_path: バックアップ ZIP
        dest: 展開先（空のフォルダ。存在しなければ作る）
        max_files: ファイル数の上限
        max_total_bytes: 展開後の合計サイズの上限
        max_manifest_bytes: manifest.json のサイズ上限
    """
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveError(f'ZIP を開けません(壊れているか ZIP ではありません): {zip_path.name}') from exc

    with zf:
        entries = check_entries(zf.infolist(), max_files)
        manifest = read_manifest(zf, entries, max_manifest_bytes)
        total = sum(size for size, _ in manifest.files.values())
        if total > max_total_bytes:
            raise ArchiveError(f'展開後の合計サイズが上限({max_total_bytes / 1024**3:.1f} GB)を超えています')

        dest.mkdir(parents=True, exist_ok=True)
        ensure_free_space(dest, total)
        for name, (size, digest) in manifest.files.items():
            if entries[name].file_size != size:
                raise ArchiveError(f'{name} のサイズが manifest と一致しません')

            copy_entry(zf, entries[name], dest / name, size, digest)

    return manifest


# ------------------------------------------------------------------ 作成
def collect_backups(backup_dir: Path) -> tuple[list[Path], list[str]]:
    """backup/ 直下の世代バックアップ（通常ファイルの .xlsx）を集める（リンク・ジャンクションはたどらない）

    Args:
        backup_dir: 世代バックアップのフォルダ

    Returns:
        (対象のファイル, 対象外にしたファイル名)
    """
    if not backup_dir.is_dir():
        return [], []

    files: list[Path] = []
    skipped: list[str] = []
    for entry in sorted(backup_dir.iterdir()):
        if entry.is_symlink() or entry.is_junction():
            skipped.append(f'{entry.name}(リンク)')
            continue

        name_ok = entry_problem(f'{ARCHIVE_BACKUP_DIR}/{entry.name}') is None and not entry.name.startswith('~')
        if not entry.is_file() or not name_ok or entry.suffix.lower() != '.xlsx':
            skipped.append(entry.name)
            continue

        files.append(entry)

    return files, skipped


def backup_notes(
    states: dict[int, str], skipped: list[str], clean: bool | None, include_env: bool, env_exists: bool
) -> list[str]:
    """バックアップ後に表示する警告・案内を組み立てる

    Args:
        states: ポート → 起動状態
        skipped: 対象外にした backup/ のファイル名
        clean: git_state の変更有無
        include_env: .env を含めたか
        env_exists: .env があるか
    """
    notes = [
        f'警告: ポート {port} で Smart Ledger が起動中か、確認できませんでした。'
        '最後に保存された正本をバックアップしましたが、完全な状態にするにはアプリを終了してから実行し直してください。'
        for port, state in states.items()
        if state != 'stopped'
    ]
    if skipped:
        notes.append(f'警告: backup フォルダの次のファイルは対象外のため含めていません: {", ".join(skipped)}')

    if clean is False:
        notes.append(
            '注意: 未コミットまたは未送信(push していない)の変更があります。新しい PC では GitHub から取得したコードを'
            '使うため、同じコードを再現するには先にコミット・push してください(このコマンドは push しません)。'
        )
    elif clean is None:
        notes.append('注意: Git の状態(コミット・送信済みか)を確認できませんでした。')

    if include_env:
        notes.append('.env(API キーなどの設定)を含めました。ZIP の取り扱いに注意してください。')
    elif env_exists:
        notes.append(
            '.env は含めていません。新しい PC では .env.example をもとに TYPESAFE_API_KEY などを設定し直してください。'
        )

    notes.append(
        'ZIP は暗号化されていません。家計簿のデータが含まれるため、USB メモリや NAS などで安全に保管し、'
        '不要になったら削除してください。'
    )
    return notes


def write_output(work_zip: Path, output_dir: Path, now: datetime) -> Path:
    """検証済みの ZIP を出力先へ .partial の名前でコピーし、ハッシュを照合してから完成品の名前にする

    Args:
        work_zip: 一時フォルダで作成・検証した ZIP
        output_dir: 出力先フォルダ
        now: ファイル名に使う時刻

    Returns:
        出力した ZIP のパス（同名があれば backup_destination の規則で別名にする）
    """
    dest = backup_destination(Path('smart-ledger-backup.zip'), output_dir, now)
    partial = dest.with_name(f'{dest.name}.partial')
    try:
        shutil.copyfile(work_zip, partial)
        if file_sha256(partial) != file_sha256(work_zip):
            raise ArchiveError('出力先にコピーした ZIP が元と一致しません')

        os.replace(partial, dest)
    except OSError as exc:
        remove_quietly(partial)
        raise ArchiveError(f'出力先に書き込めません: {exc}') from exc
    except BaseException:  # 照合の不一致や中断(Ctrl+C)でも書きかけを残さない
        remove_quietly(partial)
        raise

    return dest


def create_backup(
    config: Config,
    output_dir: Path,
    project_root: Path = PROJECT_ROOT,
    include_env: bool = False,
    now: datetime | None = None,
) -> ArchiveResult:
    """正本・世代バックアップ（・任意で .env）を日付付きの ZIP にまとめて output_dir に出力する

    アプリ起動中は警告して続け（正本は os.replace で置き換わるため書きかけを読まない）、Excel で開かれていれば中断する

    Args:
        config: 有効な設定（正本と世代バックアップの場所、ポート）
        output_dir: ZIP の出力先（ローカル・USB・SMB/UNC 共有。アプリのフォルダの外）
        project_root: アプリのフォルダ（.env と Git の確認に使う。正本の場所は config で決まる）
        include_env: .env を含めるか（既定は含めない）
        now: 作成日時（None なら現在時刻）
    """
    now = now or datetime.now()
    env_file = project_root / '.env'
    if not output_dir.is_dir():
        raise ArchiveError(f'出力先のフォルダがありません: {output_dir}')

    if output_dir.resolve().is_relative_to(project_root.resolve()):
        raise ArchiveError(
            '出力先がアプリのフォルダの中です。Git に混入しないよう、アプリのフォルダの外を選んでください。'
        )

    if not config.excel_path.is_file():
        raise ArchiveError(f'正本が見つかりません: {config.excel_path}(SMART_LEDGER_EXCEL_PATH を確認してください)')

    if include_env and not env_file.is_file():
        raise ArchiveError('.env がありません。.env を含めずに実行してください。')

    states = app_states(watched_ports(config, env_file))
    problem = excel_lock_problem(config.excel_path)
    if problem:
        raise ArchiveError(problem)

    backups, skipped = collect_backups(config.backup_dir)
    sources = {ARCHIVE_EXCEL: config.excel_path}
    sources.update({f'{ARCHIVE_BACKUP_DIR}/{path.name}': path for path in backups})
    if include_env:
        sources[ARCHIVE_ENV] = env_file

    commit, clean = git_state(project_root)
    with tempfile.TemporaryDirectory(prefix='smart-ledger-backup-', ignore_cleanup_errors=True) as work_name:
        work = Path(work_name)
        # 一時フォルダにはコピー・ZIP・検証用の展開の 3 つ分を置く
        ensure_free_space(work, 3 * sum(path.stat().st_size for path in sources.values()))
        files: list[dict[str, Any]] = []
        for name, source in sources.items():
            copy = work / 'files' / name
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, copy)
            # 世代は ZIP 形式として完結しているかだけを見る（以前の版が直接書いた書きかけの世代などを含めない）
            if name.startswith(f'{ARCHIVE_BACKUP_DIR}/') and not zipfile.is_zipfile(copy):
                copy.unlink()
                skipped.append(f'{source.name}(壊れている)')
                continue

            files.append({'path': name, 'size': copy.stat().st_size, 'sha256': file_sha256(copy)})

        data = validate_ledger(work / 'files' / ARCHIVE_EXCEL)
        generations = sum(item['path'].startswith(f'{ARCHIVE_BACKUP_DIR}/') for item in files)
        manifest = {
            'app': APP_ID,
            'format_version': ARCHIVE_FORMAT_VERSION,
            'created_at': now.astimezone().isoformat(timespec='seconds'),
            'git_commit': commit,
            'excel_stem': config.excel_path.stem,
            'files': files,
        }
        work_zip = work / 'backup.zip'
        with zipfile.ZipFile(work_zip, 'w', compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            zf.writestr(ARCHIVE_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
            for item in files:
                zf.write(work / 'files' / item['path'], item['path'])

        extract_archive(work_zip, work / 'verify')
        dest = write_output(work_zip, output_dir, now)

    logger.info('archive backup created: files=%d env=%s', len(files), include_env)
    notes = [f'正本の内容: {ledger_summary(data)}、世代バックアップ {generations} 件']
    notes.extend(backup_notes(states, skipped, clean, include_env, env_file.is_file()))
    leftover = leftover_work_note(Path(work_name))
    if leftover:
        notes.append(leftover)

    return ArchiveResult(path=dest, notes=notes)
