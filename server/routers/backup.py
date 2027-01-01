"""对应前端 SettingsPage 的"备份与迁移"区块:导出/导入 anime_hub.db 里的**业务数据**。

备份只负责**数据**(观看记录 / RSS 订阅 / 媒体库条目与家族归并 / 封面选择 等),
**不含设置**(库目录 / 下载暂存 / qB 连接 / 端口 / 代理等——这些属于具体后端所在的环境,
换个后端/主机本就要重配)。为此:
- 导出:复制数据库后抹掉 app_setting(设置表)再给出,备份文件不含 qB 账密等环境配置。
- 导入:覆盖数据库前先快照本后端当前的 app_setting,覆盖后原样写回——这样即便导入的是旧的
  "全量"备份,本后端的库目录/下载目录/qB 连接也始终保持不变,不会被备份里的环境配置顶替
  (多后端/跨系统场景下尤为重要)。

业务表里存的是相对路径(相对 library_root)或与库根无关的记录,所以跨库/跨系统导入数据本身
没有路径问题;新环境下的实例身份(library_id,在锁文件里)与鉴权(API_KEY,环境变量)都不在
数据库内,不受备份还原影响。

版本门禁:导出时把"创建该备份的程序版本"编码进 SQLite 文件头的 PRAGMA user_version;导入时
若发现备份版本高于当前程序版本,直接拒绝——高版本可能带了低版本读不了的新表/新列或改过的
数据语义,倒着灌会坏库。旧备份(没盖过版本,user_version 默认 0)一律当"最老"放行。
"""
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from database import DB_PATH, engine

router = APIRouter(prefix="/backup", tags=["备份与迁移"])


def _validate_backup_file(path: Path) -> None:
    """拦截"传错文件"的情况:必须是合法SQLite文件,且带有anime-hub的关键表。"""
    with open(path, "rb") as f:
        header = f.read(16)
    if not header.startswith(b"SQLite format 3\x00"):
        raise ValueError("不是合法的SQLite数据库文件")

    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='app_setting'"
        ).fetchone()
        if row is None:
            raise ValueError("这不像是anime-hub的备份文件(缺少app_setting表)")
    finally:
        conn.close()


def _current_app_version() -> str:
    """当前运行的程序版本,跟 /settings/identity 同源(构建时注入的 HAMSTASH_VERSION)。"""
    return os.getenv("HAMSTASH_VERSION", "unknown")


def _encode_version(v: str) -> int:
    """把 'a.b.c' 编码成单调递增的整数,塞进 PRAGMA user_version 做比较。
    解析不出(含 'unknown'、空串、旧备份的默认 0)一律当 0,即"最老、永远可恢复"。
    约束:minor/patch < 1000。"""
    try:
        parts = (v or "").strip().lstrip("vV").split(".")
        major = int(parts[0]) if len(parts) > 0 and parts[0] else 0
        minor = int(parts[1]) if len(parts) > 1 and parts[1] else 0
        patch = int(parts[2]) if len(parts) > 2 and parts[2] else 0
        return major * 1_000_000 + minor * 1_000 + patch
    except (ValueError, IndexError):
        return 0


def _decode_version(code: int) -> str:
    if code <= 0:
        return "未知"
    major, rest = divmod(code, 1_000_000)
    minor, patch = divmod(rest, 1_000)
    return f"{major}.{minor}.{patch}"


def _read_user_version(path: Path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _write_user_version(path: Path, code: int) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(f"PRAGMA user_version = {int(code)}")
        conn.commit()
    finally:
        conn.close()


def _has_app_setting_table(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='app_setting'"
    ).fetchone() is not None


def read_app_settings(path: Path) -> dict:
    """读出某个数据库文件里的 app_setting 键值对。文件/表不存在时返回空 dict。"""
    if not path.exists():
        return {}
    conn = sqlite3.connect(str(path))
    try:
        if not _has_app_setting_table(conn):
            return {}
        return {k: v for k, v in conn.execute("SELECT key, value FROM app_setting")}
    finally:
        conn.close()


def restore_app_settings(path: Path, settings: dict) -> None:
    """用给定键值对整段替换某个数据库文件的 app_setting(先清空再写入)。
    settings 为空则只清空——让 get_setting 回退到 DEFAULTS(全新环境的预期行为)。"""
    conn = sqlite3.connect(str(path))
    try:
        if not _has_app_setting_table(conn):
            return
        conn.execute("DELETE FROM app_setting")
        if settings:
            conn.executemany(
                "INSERT OR REPLACE INTO app_setting(key, value) VALUES(?, ?)",
                list(settings.items()),
            )
        conn.commit()
    finally:
        conn.close()


@router.get("/export")
def export_backup():
    """导出当前数据库的**业务数据**副本(抹掉设置表后下载),文件名带时间戳。"""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    tmp.close()
    tmp_path = Path(tmp.name)
    try:
        shutil.copy2(DB_PATH, tmp_path)
        restore_app_settings(tmp_path, {})  # 抹掉设置,只保留业务数据
        _write_user_version(tmp_path, _encode_version(_current_app_version()))  # 盖上创建它的程序版本
    except OSError as e:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"导出失败: {e}")
    return FileResponse(
        tmp_path,
        filename=f"hamstash_backup_{timestamp}.db",
        media_type="application/octet-stream",
        background=BackgroundTask(lambda: tmp_path.unlink(missing_ok=True)),
    )


@router.post("/import")
async def import_backup(file: UploadFile):
    """上传一份之前导出的备份,校验通过后用它的**业务数据**覆盖当前数据库,
    但保留本后端自己的设置(库目录/下载目录/qB 连接/端口等不变)。
    不做运行时热替换——SQLAlchemy engine/连接池已绑定旧文件,覆盖后需重启应用才能生效。
    """
    with tempfile.NamedTemporaryFile(delete=False, suffix=".db") as tmp:
        tmp_path = Path(tmp.name)
        shutil.copyfileobj(file.file, tmp)

    try:
        try:
            _validate_backup_file(tmp_path)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # 版本门禁:禁止把"更高版本程序导出的备份"恢复进"更低版本的程序"。旧备份没盖版本
        # (user_version=0)一律放行;本程序版本取不到(dev,HAMSTASH_VERSION 未设 -> 0)时也放行。
        backup_code = _read_user_version(tmp_path)
        current_version = _current_app_version()
        current_code = _encode_version(current_version)
        if current_code > 0 and backup_code > current_code:
            raise HTTPException(status_code=409, detail={
                "code": "backup_from_newer_version",
                "backup_version": _decode_version(backup_code),
                "current_version": current_version,
                "message": (
                    f"该备份由更高版本 v{_decode_version(backup_code)} 导出,"
                    f"不能恢复到当前较低版本 v{current_version}。"
                    f"请先把本程序升级到不低于 v{_decode_version(backup_code)} 再导入。"
                ),
            })

        # 释放当前进程持有的连接池,尽量避免Windows下文件被占用导致覆盖失败。
        engine.dispose()

        # 覆盖前快照本后端当前设置,覆盖后原样写回——备份只还业务数据,设置始终用本机的。
        preserved = read_app_settings(Path(DB_PATH))

        try:
            shutil.move(str(tmp_path), DB_PATH)
        except OSError as e:
            raise HTTPException(
                status_code=500,
                detail=f"导入失败,数据库文件可能正被占用,请重启应用后重试: {e}",
            )

        restore_app_settings(Path(DB_PATH), preserved)
    finally:
        tmp_path.unlink(missing_ok=True)

    return {
        "status": "success",
        "message": "导入成功,请重启应用使其生效(仅恢复观看记录/订阅等数据,本机设置保持不变)",
    }
