"""引っ越し・復旧用 ZIP からの復元

手順:
    1. 新しい PC の有効な設定（環境変数が .env に優先）から正本の場所を確定し、アプリの停止と Excel のロックを確認
    2. ZIP を一時フォルダで検証・展開し、正本を openpyxl の read-only で検証（ExcelRepository.load は使わない）
    3. 既存の正本があれば --overwrite の指定を求める
    4. 復元直前の正本・世代バックアップ・書き換える .env を <正本のフォルダ>/pre_restore_YYYYMMDD_HHMMSS/ に退避
    5. 世代バックアップを既存の世代を消さずに追加し、.env を取り込み、もう一度停止とロックを確認してから
       正本を os.replace で置き換える。途中で失敗したら追加したファイルを消し、.env と正本を元に戻す

.env は未作成または .env.example と同じ未編集の雛形のときだけ、.env.example に許可リストのキーを書き込んで作る。
編集済みの .env は変更しない。どちらの場合も設定値は表示しない
"""

from __future__ import annotations

import io
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from dotenv import dotenv_values

from ..config import PROJECT_ROOT
from ..constants import ARCHIVE_BACKUP_DIR, ARCHIVE_ENV, ARCHIVE_EXCEL, ENV_RESTORE_KEYS
from .backup import backup_destination
from .runtime_guard import excel_lock_problem
from .zip_archive import (
    ArchiveError,
    ArchiveResult,
    Manifest,
    app_states,
    collect_backups,
    ensure_free_space,
    extract_archive,
    file_sha256,
    git_state,
    ledger_summary,
    leftover_work_note,
    load_config_isolated,
    remove_quietly,
    validate_ledger,
    watched_ports,
)

logger = logging.getLogger(__name__)


class OverwriteRequired(ArchiveError):
    """既存の正本があり、上書きの明示的な指定が必要"""


def parse_env(text: str, pattern: str = r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') -> dict[str, str]:
    """.env の有効な KEY=VALUE 行を読む（コメント行・空行は読まず、同じキーは最後の値を使う）

    Args:
        text: .env の内容
        pattern: 有効な行のパターン

    Returns:
        キー → 値（= の後ろの文字列の前後の空白を除いたもの。引用符は付いたまま）
    """
    values: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(pattern, line)
        if match:
            values[match[1]] = match[2].strip()

    return values


def merge_env(template: str, values: dict[str, str], keys: tuple[str, ...] = ENV_RESTORE_KEYS) -> str:
    """雛形の .env.example に、許可したキーの値を書き込む

    許可したキーの有効な `KEY=` 行とコメントアウトされた `# KEY=` 行を `KEY=値` に置き換え、雛形に無いキーは末尾に足す。
    値はそのまま写す（引用符の付け直しやエスケープはしない）

    Args:
        template: .env.example の内容
        values: ZIP 内の .env の値（parse_env の結果）
        keys: 取り込みを許可するキー
    """
    lines = template.splitlines()
    for key in keys:
        if key not in values:
            continue

        line_pattern = re.compile(rf'^\s*#?\s*{key}\s*=')
        hits = [index for index, line in enumerate(lines) if line_pattern.match(line)]
        for index in hits:
            lines[index] = f'{key}={values[key]}'

        if not hits:
            lines.append(f'{key}={values[key]}')

    return '\n'.join(lines) + '\n'


def plan_env(env_file: Path, example_file: Path, archived: str) -> tuple[str | None, bool, list[str]]:
    """ZIP 内の .env をどう扱うかを決める（ファイルは書き換えない）

    Args:
        env_file: 新しい PC の .env
        example_file: 新しい PC の .env.example
        archived: ZIP 内の .env の内容

    Returns:
        (書き込む .env の内容（変更しなければ None）, ZIP 内の .env を .env.restored に退避するか, 案内)
    """
    if not example_file.is_file():
        raise ArchiveError('.env.example がありません。GitHub から取得したアプリのフォルダで実行してください。')

    # 有効なキーはアプリと同じ python-dotenv の解釈で決める（複数行の値の途中の行をキーと読み違えない）
    parsed = dotenv_values(stream=io.StringIO(archived))
    archived_values = {key: value for key, value in parse_env(archived).items() if key in parsed}
    # 引用符で囲んだ複数行の値は 1 行ずつ写すと壊れるので取り込まず、.env.restored から手で移してもらう
    multiline = sorted(key for key, value in parsed.items() if key in archived_values and '\n' in (value or ''))
    template = example_file.read_bytes()
    current = env_file.read_bytes() if env_file.is_file() else None
    notes: list[str] = []
    if archived_values.get('DROPBOX_SMART_LEDGER_PATH'):
        notes.append(
            '旧 PC の DROPBOX_SMART_LEDGER_PATH は引き継いでいません。'
            'Dropbox へのコピーを使う場合は、新しい PC の .env で設定し直してください。'
        )

    if current is not None and current != template:
        current_values = parse_env(current.decode('utf-8-sig', errors='replace'))
        differing = sorted(
            key
            for key in current_values.keys() | archived_values.keys()
            if current_values.get(key) != archived_values.get(key)
        )
        notes.append(
            f'.env は編集済みのため変更していません。値が異なるキー: {", ".join(differing) or "なし"}'
            '(必要な設定は手で反映してください)'
        )
        return None, True, notes

    template_text = template.decode('utf-8-sig')
    template_values = parse_env(template_text)
    importable = {key: value for key, value in archived_values.items() if key not in multiline}
    imported = sorted(key for key in importable if key in ENV_RESTORE_KEYS)
    # 雛形と同じ値（FLASK_DEBUG=0 や空の DROPBOX_SMART_LEDGER_PATH など）は失われる設定が無いので数えない
    skipped = sorted(
        key
        for key, value in archived_values.items()
        if key not in ENV_RESTORE_KEYS and value != template_values.get(key, '')
    )
    notes.append(f'.env.example をもとに .env へ取り込んだキー: {", ".join(imported) or "なし"}')
    if skipped:
        notes.append(
            f'取り込まなかったキー: {", ".join(skipped)}'
            '(PC 固有・開発用・送信先の設定と未知のキーは、新しい PC の設定を使います)'
        )

    if multiline:
        notes.append(
            f'値が複数行のため取り込まなかったキー: {", ".join(multiline)}(.env.restored から手で移してください)'
        )

    merged = merge_env(template_text, importable)
    changed = current is None or merged != template_text
    return (merged if changed else None), bool(skipped or multiline), notes


def ensure_ready(ports: list[int], excel_path: Path) -> None:
    """アプリが停止していて、正本が Excel で開かれていないことを確かめる（確認できない場合も中断する）

    Args:
        ports: 確かめるポート（復元前の設定から watched_ports で決めたもの）
        excel_path: 正本
    """
    for port, state in app_states(ports).items():
        if state == 'running':
            raise ArchiveError(
                f'Smart Ledger が起動中です(ポート {port})。アプリのウィンドウを閉じてから実行してください。'
            )

        if state == 'unknown':
            raise ArchiveError(
                f'ポート {port} を使っているプログラムが Smart Ledger か確認できません。'
                'Smart Ledger のウィンドウが残っていれば閉じてから実行してください。'
            )

    problem = excel_lock_problem(excel_path)
    if problem:
        raise ArchiveError(problem)


def unique_file(path: Path) -> Path:
    """path が使われていれば <stem>_01<suffix> のように連番を付けた未使用のパスを返す

    Args:
        path: 希望するパス
    """
    candidate = path
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f'{path.stem}_{counter:02d}{path.suffix}')
        counter += 1

    return candidate


def unique_restored_env(project_root: Path) -> Path:
    """.env.restored、使われていれば .env.restored.1 のように未使用のパスを返す（どれも .gitignore の .env.* に一致する）

    Args:
        project_root: アプリのフォルダ
    """
    candidate = project_root / '.env.restored'
    counter = 1
    while candidate.exists():
        candidate = project_root / f'.env.restored.{counter}'
        counter += 1

    return candidate


def replace_file(source: Path, dest: Path) -> None:
    """source を dest と同じフォルダの一時ファイルにコピーしてから os.replace で置き換える

    Args:
        source: 置き換える内容
        dest: 置き換え先
    """
    tmp = dest.with_name(f'{dest.name}.restore-tmp{dest.suffix}')  # .env.* と *.xlsx の .gitignore に一致させる
    try:
        shutil.copyfile(source, tmp)
        os.replace(tmp, dest)
    except OSError:
        remove_quietly(tmp)
        raise


def retreat(target: Path, backups: list[Path], env_file: Path | None, now: datetime) -> Path | None:
    """復元直前の正本・世代バックアップ・書き換える .env を pre_restore_YYYYMMDD_HHMMSS/ にコピーする

    正本と同じフォルダに置くので Git 管理外のままで、backup/ ではないため世代の自動削除の対象にならない

    Args:
        target: 正本
        backups: backup/ の世代バックアップ
        env_file: 書き換える .env（書き換えない、または存在しなければ None）
        now: フォルダ名に使う時刻

    Returns:
        退避先（退避するものが無ければ None）
    """
    sources = {target.name: target} if target.is_file() else {}
    sources.update({f'{ARCHIVE_BACKUP_DIR}/{path.name}': path for path in backups})
    if env_file is not None:
        sources[ARCHIVE_ENV] = env_file

    if not sources:
        return None

    folder = backup_destination(Path('pre_restore'), target.parent, now)
    for name, source in sources.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, folder / name)

    return folder


def import_generations(
    archive_dir: Path, manifest: Manifest, backup_dir: Path, target: Path, created: list[Path]
) -> tuple[int, int]:
    """ZIP 内の世代バックアップを backup/ に追加する（既存の世代は削除・上書きしない。世代の自動削除もしない）

    旧 PC の正本名の世代（<旧 stem>_YYYYMMDD_HHMMSS[_ffffff][_NN].xlsx）は新しい正本名に合わせて名前を変え、
    同名で同じ内容なら重複として飛ばし、内容が違えば連番を付ける。命名規則に合わないファイルは名前を変えずに追加する

    Args:
        archive_dir: ZIP を展開したフォルダ
        manifest: 検証済みの manifest
        backup_dir: 新しい PC の世代バックアップのフォルダ
        target: 新しい PC の正本
        created: 追加したファイルを記録するリスト（失敗時の片付けに使う）

    Returns:
        (追加した件数, 重複として飛ばした件数)
    """
    generation = re.compile(rf'{re.escape(manifest.excel_stem)}(_\d{{8}}_\d{{6}}(?:_\d{{6}})?(?:_\d{{2,}})?\.xlsx)')
    added = duplicates = 0
    prefix = f'{ARCHIVE_BACKUP_DIR}/'
    for logical, (_, digest) in sorted(manifest.files.items()):
        if not logical.startswith(prefix):
            continue

        name = logical.removeprefix(prefix)
        match = generation.fullmatch(name)
        dest = backup_dir / (f'{target.stem}{match[1]}' if match else name)
        if dest.exists() and file_sha256(dest) == digest:
            duplicates += 1
            continue

        dest = unique_file(dest)
        backup_dir.mkdir(exist_ok=True)
        created.append(dest)
        shutil.copy2(archive_dir / logical, dest)
        added += 1

    return added, duplicates


def put_back(path: Path, saved: Path | None) -> bool:
    """失敗時に path を退避先のコピーで元に戻す（退避が無ければ復元で作ったものなので消す）

    Args:
        path: 元に戻すファイル
        saved: 退避したコピー

    Returns:
        元に戻せたら True
    """
    if saved is None:
        return remove_quietly(path)

    try:
        replace_file(saved, path)
    except OSError as exc:
        logger.warning('restore rollback failed: file=%s error=%s', path.name, type(exc).__name__)
        return False

    return True


def commit_note(archived: str | None, current: str | None) -> str | None:
    """バックアップ時と現在のコミット SHA を比べた案内を返す（復元は止めない）

    Args:
        archived: manifest のコミット SHA
        current: 現在のコミット SHA

    Returns:
        案内（一致すれば None）
    """
    if archived is None or current is None:
        return '注意: バックアップ時または現在のコードのバージョン(コミット)を確認できませんでした。復元は続けます。'

    if archived != current:
        return (
            f'注意: バックアップ時({archived[:7]})と現在({current[:7]})でコードのバージョンが異なります。'
            'データ形式を確認して復元を続けます。'
        )

    return None


def restore_archive(
    zip_path: Path, project_root: Path = PROJECT_ROOT, overwrite: bool = False, now: datetime | None = None
) -> ArchiveResult:
    """バックアップ ZIP を新しい PC の有効な正本の場所へ復元する

    Args:
        zip_path: backup で作成した ZIP
        project_root: GitHub から取得したアプリのフォルダ（.env・.env.example・.env.restored の場所。正本の既定の場所と
            相対パスの起点は load_config と同じく config.PROJECT_ROOT で、project_root では変わらない）
        overwrite: 既存の正本を置き換えるか（False で既存の正本があれば OverwriteRequired）
        now: 退避先の名前に使う時刻（None なら現在時刻）

    Returns:
        復元した正本のパスと案内
    """
    now = now or datetime.now()
    env_file = project_root / '.env'
    config = load_config_isolated(env_file)
    target = config.excel_path
    ports = watched_ports(config, env_file)  # .env を書き換える前のポートで 2 回とも確かめる
    ensure_ready(ports, target)
    with tempfile.TemporaryDirectory(prefix='smart-ledger-restore-', ignore_cleanup_errors=True) as work_name:
        archive_dir = Path(work_name) / 'archive'
        manifest = extract_archive(zip_path, archive_dir)
        data = validate_ledger(archive_dir / ARCHIVE_EXCEL)
        notes: list[str] = []
        version_note = commit_note(manifest.git_commit, git_state(project_root)[0])
        if version_note:
            notes.append(version_note)

        if not target.parent.is_dir():
            raise ArchiveError(
                f'正本の保存先フォルダがありません: {target.parent}'
                '(setup.cmd を実行するか、SMART_LEDGER_EXCEL_PATH を新しい PC のパスにしてください)'
            )

        if target.exists() and not overwrite:
            raise OverwriteRequired(
                f'既存の正本があります: {target}'
                '(置き換える場合は --overwrite、restore.cmd では -Overwrite を指定してください。'
                '現在の正本と世代バックアップは pre_restore_YYYYMMDD_HHMMSS フォルダに退避します)'
            )

        env_text: str | None = None
        keep_restored_env = False
        if ARCHIVE_ENV in manifest.files:
            archived_env = (archive_dir / ARCHIVE_ENV).read_text(encoding='utf-8-sig', errors='replace')
            env_text, keep_restored_env, env_notes = plan_env(env_file, project_root / '.env.example', archived_env)
            notes.extend(env_notes)
        else:
            notes.append(
                'ZIP に .env は含まれていません。新しい PC の .env をそのまま使います(API キーなどは .env で設定してください)。'
            )

        backups, _ = collect_backups(config.backup_dir)
        existing = [path for path in (target, *backups) if path.is_file()]
        ensure_free_space(
            target.parent, sum(size for size, _ in manifest.files.values()) + sum(p.stat().st_size for p in existing)
        )
        env_saved_from = env_file if env_text is not None and env_file.is_file() else None
        folder = retreat(target, backups, env_saved_from, now)
        saved_target = folder / target.name if folder and target.is_file() else None
        saved_env = folder / ARCHIVE_ENV if folder and env_saved_from else None
        created: list[Path] = []
        env_changed = replaced = False
        try:
            added, duplicates = import_generations(archive_dir, manifest, config.backup_dir, target, created)
            if keep_restored_env:
                restored_env = unique_restored_env(project_root)
                created.append(restored_env)
                shutil.copyfile(archive_dir / ARCHIVE_ENV, restored_env)
                notes.append(
                    f'ZIP 内の .env を {restored_env.name} として保存しました。必要な設定は手で .env に移してください。'
                )

            if env_text is not None:
                candidate = Path(work_name) / 'env'
                candidate.write_text(env_text, encoding='utf-8')
                env_changed = True
                replace_file(candidate, env_file)

            if load_config_isolated(env_file).excel_path != target:
                raise ArchiveError('復元後の設定で正本の場所が変わるため中断しました。.env を確認してください。')

            ensure_ready(ports, target)
            replaced = True
            replace_file(archive_dir / ARCHIVE_EXCEL, target)
            if file_sha256(target) != manifest.files[ARCHIVE_EXCEL][1]:
                raise ArchiveError('復元した正本が ZIP の内容と一致しません')
        except BaseException as exc:  # 中断(Ctrl+C)でも元に戻す
            leftovers = [path for path in reversed(created) if not remove_quietly(path)]  # 復元で作ったもの
            unrestored: list[Path] = []  # 退避先のコピーで戻せなかった既存のファイル
            for path, saved, changed in ((env_file, saved_env, env_changed), (target, saved_target, replaced)):
                if changed and not put_back(path, saved):
                    (unrestored if saved else leftovers).append(path)

            details = []
            if leftovers:
                details.append(
                    f'復元で作ったファイルを削除できませんでした(手で削除してください): {", ".join(map(str, leftovers))}'
                )

            if unrestored:
                details.append(
                    f'次のファイルを元に戻せませんでした: {", ".join(map(str, unrestored))}'
                    f'(復元前のデータは {folder} にあります。手でコピーして戻してください)'
                )

            if details:
                raise ArchiveError(f'{str(exc) or type(exc).__name__}。' + '。'.join(details)) from exc

            raise

    logger.info('archive restored: generations added=%d duplicates=%d env=%s', added, duplicates, env_text is not None)
    notes[:0] = [f'正本を復元しました: {target}', f'正本の内容: {ledger_summary(data)}']
    notes.append(f'世代バックアップ: 追加 {added} 件、同じ内容のため省略 {duplicates} 件')
    if folder:
        notes.append(f'復元前のデータを退避しました: {folder}')

    notes.append(
        'BACKUP_GENERATIONS を超えた古い世代は、次に正本を保存したときに削除されます'
        '(旧 PC の世代をすべて残したい場合は、一時的に BACKUP_GENERATIONS を増やしてください)。'
    )
    notes.append(
        'SMART_LEDGER_EXCEL_PATH・SMART_LEDGER_LAN_ADDRESS・DROPBOX_SMART_LEDGER_PATH は新しい PC の設定を使います。'
        'LAN の IP アドレスなど PC 固有の設定は .env で確認してください。'
    )
    leftover = leftover_work_note(Path(work_name))
    if leftover:
        notes.append(leftover)

    return ArchiveResult(path=target, notes=notes)
