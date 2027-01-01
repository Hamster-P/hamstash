"""媒体库目录的身份与占用锁。

设计约束(见项目讨论):一个物理目录 = 一个库 = 一个后端 = 一份 DB = 一个锁文件。
"换库"只能靠换后端,不能靠改某个后端的文件夹。锁文件放在库根目录里:

    <library_root>/.hamstash_lock.json
    {
      "library_id": "lib-<uuid>",        # 文件夹作为「库」的稳定身份,首次初始化生成,永不变
      "owner": {
        "instance_id": "srv-<uuid>",     # 当前占用的后端实例;部署时生成,存后端自己的 data 目录
        "host": "...", "version": "...",
        "heartbeat_ts": 1766620000       # 每 HEARTBEAT_INTERVAL_SECONDS 续一次
      }
    }

判定只看 owner 的心跳新鲜度,不看文件存不存在——只看存在的话,崩溃残留会把库永久锁死。
锁文件是**唯一真相**:两个容器哪怕把同一 NAS 目录挂成不同容器内路径,写进去的也是同一个
物理文件,互相看得见 → 正确判为同一个库。所以判据是"看不看得到彼此的锁",不是比路径字符串。

占用冲突时采用 fail-closed:当前后端降级为**只读模式**(不碰 DB、不起写者循环),并把占用者
信息经 /identity 暴露给客户端提示。锁写不进去(只读挂载/无权限)同样 fail-closed 降级只读。
"""
import json
import os
import socket
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from paths import get_data_dir

LOCK_FILENAME = ".hamstash_lock.json"

# 占用者心跳续约间隔(秒)。
HEARTBEAT_INTERVAL_SECONDS = 30
# 占用者心跳超过这个时长没更新,判定已死,可被接管。必须明显大于心跳间隔,
# 给网络共享/调度抖动留足余量,否则两个后端会心跳互抢。
OWNER_TTL_SECONDS = 180

MODE_NORMAL = "normal"
MODE_READONLY = "readonly"

_cached_instance_id: Optional[str] = None


def _version() -> str:
    """仅供客户端显示占用者用,拿不到无所谓。"""
    return os.getenv("HAMSTASH_VERSION", "unknown")


def _instance_id_file() -> Path:
    return get_data_dir() / "instance_id"


def get_instance_id() -> str:
    """本后端实例的稳定身份。首次生成后持久化在后端自己的 data 目录(**不在库目录里**),
    重启后不变 → 认得出自己上次写的锁,不会把自己的锁误判成别人的。

    写不进磁盘时退回进程内缓存的同一个值(至少本进程内一致),不抛异常。"""
    global _cached_instance_id
    if _cached_instance_id:
        return _cached_instance_id
    f = _instance_id_file()
    try:
        if f.exists():
            v = f.read_text(encoding="utf-8").strip()
            if v:
                _cached_instance_id = v
                return v
    except OSError:
        pass
    v = f"srv-{uuid.uuid4()}"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(v, encoding="utf-8")
    except OSError:
        pass
    _cached_instance_id = v
    return v


def lock_path(library_root) -> Path:
    return Path(library_root) / LOCK_FILENAME


def read_lock(library_root) -> Optional[dict]:
    """读锁文件。文件不存在/读不了/不是合法 JSON 一律返回 None。"""
    try:
        text = lock_path(library_root).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except (ValueError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def write_lock(library_root, data: dict) -> bool:
    """原子写锁文件(先写临时文件再 os.replace)。写不进去返回 False(不抛),
    调用方据此 fail-closed 降级只读。"""
    p = lock_path(library_root)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.tmp{uuid.uuid4().hex[:6]}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return True
    except OSError:
        return False


def build_lock(library_id: str, instance_id: str, now: float) -> dict:
    return {
        "library_id": library_id,
        "owner": {
            "instance_id": instance_id,
            "host": socket.gethostname(),
            "version": _version(),
            "heartbeat_ts": int(now),
        },
    }


def _owner_is_live_other(existing: dict, my_instance_id: str, now: float) -> bool:
    """锁的 owner 是不是"另一个还活着的实例"。空 owner / 过期心跳 / 就是我自己 → False。"""
    owner = existing.get("owner") or {}
    owner_id = owner.get("instance_id")
    hb = owner.get("heartbeat_ts")
    if not owner_id or owner_id == my_instance_id:
        return False
    if not isinstance(hb, (int, float)):
        return False
    return (now - hb) <= OWNER_TTL_SECONDS


def is_occupied_by_other(library_root, my_instance_id: Optional[str] = None,
                         now: Optional[float] = None) -> bool:
    """该库目录当前是否被**另一个活着的实例**占用。给 DB 迁移/挂载前的同步预检用
    (纯文件读,不写)。读不到锁 = 没被占。"""
    existing = read_lock(library_root)
    if existing is None:
        return False
    return _owner_is_live_other(
        existing,
        my_instance_id or get_instance_id(),
        now if now is not None else time.time(),
    )


@dataclass
class LockDecision:
    """对一次 acquire 的纯判定结果(不含实际写盘)。"""
    mode: str                       # MODE_NORMAL / MODE_READONLY
    library_id: str
    should_claim: bool              # 是否应写锁宣告自己是 owner
    occupant: Optional[dict]        # 只读时:占用者的 owner 块(供显示)
    reason: str                     # occupied / stale / mine / fresh / new


def decide(existing: Optional[dict], my_instance_id: str, now: float) -> LockDecision:
    """纯函数:给定现有锁内容+本实例id+当前时间,判定该用什么模式。不做任何 I/O。"""
    if existing is None:
        return LockDecision(MODE_NORMAL, f"lib-{uuid.uuid4()}", True, None, "new")

    library_id = existing.get("library_id") or f"lib-{uuid.uuid4()}"
    owner = existing.get("owner") or {}
    owner_id = owner.get("instance_id")
    hb = owner.get("heartbeat_ts")

    if owner_id == my_instance_id:
        return LockDecision(MODE_NORMAL, library_id, True, None, "mine")

    live = bool(owner_id) and isinstance(hb, (int, float)) and (now - hb) <= OWNER_TTL_SECONDS
    if live:
        return LockDecision(MODE_READONLY, library_id, False, owner, "occupied")

    # 空 owner 或心跳过期 → 原占用者疑似已死,接管
    return LockDecision(MODE_NORMAL, library_id, True, None, "stale")


# ---------------------------------------------------------------------------
# 进程级状态:当前这个后端实例对"它正在监视的库"持有的占用结论。
# 启动时由 acquire() 填充,健康循环 heartbeat() 维护,/identity 和写者守卫读取。
# ---------------------------------------------------------------------------
@dataclass
class LibraryState:
    # 未 acquire 前默认按正常(写者):真实运行里 lifespan 启动时必先 acquire(在接受请求、
    # 起写者循环之前完成占用判定),只读只会由 acquire/heartbeat 探到占用时主动切入。
    # 默认只影响不经启动流程、直接调用端点/循环的单元测试与 import 窗口。
    mode: str = MODE_NORMAL
    library_id: Optional[str] = None
    library_root: Optional[str] = None
    occupant: Optional[dict] = None      # 只读(被占用)时:占用者信息
    reason: str = "init"                 # init/new/mine/stale/occupied/unreachable/unwritable


_state = LibraryState()


def current_state() -> LibraryState:
    return _state


def is_readonly() -> bool:
    return _state.mode != MODE_NORMAL


def acquire(library_root) -> LibraryState:
    """启动(或库目录变得可达后)调用一次:判定模式并在正常模式下写锁宣告占用。

    - 目录不可达 → 不下结论,保持 pending(≈只读),交健康循环之后重试。
    - 被别的活实例占用 → 只读 + 记录占用者(fail-closed)。
    - 该占用但锁写不进去(只读挂载/无权限) → 只读(fail-closed)。
    - 其余 → 正常模式(写者可启动)。
    """
    global _state
    root = str(library_root)
    my = get_instance_id()

    if not os.path.isdir(root):
        _state = LibraryState(MODE_READONLY, None, root, None, "unreachable")
        return _state

    now = time.time()
    d = decide(read_lock(root), my, now)
    if not d.should_claim:
        _state = LibraryState(MODE_READONLY, d.library_id, root, d.occupant, d.reason)
        return _state

    if write_lock(root, build_lock(d.library_id, my, now)):
        _state = LibraryState(MODE_NORMAL, d.library_id, root, None, d.reason)
    else:
        _state = LibraryState(MODE_READONLY, d.library_id, root, None, "unwritable")
    return _state


def heartbeat(library_root) -> LibraryState:
    """健康循环周期调用:只有正常模式(我是 owner)才续约心跳。

    续约前重读锁确认还是我:被别人抢走(有新鲜的其他 owner) → 转只读告警,不再写。
    之前是 pending/只读、现在目录可达且空闲了 → 顺势补一次 acquire 升级为正常。
    """
    global _state
    root = str(library_root)

    # 库根目录被换过了(改文件夹后重启才生效,但保险起见)→ 重新 acquire。
    if _state.library_root != root:
        return acquire(root)

    if _state.mode != MODE_NORMAL:
        # 只读/pending:如果现在空闲了就尝试升级占用,否则维持。
        return acquire(root)

    if not os.path.isdir(root):
        _state = LibraryState(MODE_READONLY, _state.library_id, root, None, "unreachable")
        return _state

    my = get_instance_id()
    now = time.time()
    existing = read_lock(root)
    if existing is not None and _owner_is_live_other(existing, my, now):
        # 被别的活实例抢走了(TTL 窗口内换了 owner)。
        _state = LibraryState(MODE_READONLY, existing.get("library_id"), root,
                              existing.get("owner"), "occupied")
        return _state

    lib_id = _state.library_id or (existing or {}).get("library_id") or f"lib-{uuid.uuid4()}"
    if write_lock(root, build_lock(lib_id, my, now)):
        _state = LibraryState(MODE_NORMAL, lib_id, root, None, "mine")
    else:
        _state = LibraryState(MODE_READONLY, lib_id, root, None, "unwritable")
    return _state


def release(library_root) -> None:
    """优雅退出时尽力清掉 owner(保留 library_id),让下一个能立刻接管;
    崩溃没跑到这里就交给 TTL 兜底。只在确认 owner 还是自己时清。"""
    root = str(library_root)
    existing = read_lock(root)
    if not existing:
        return
    owner = existing.get("owner") or {}
    if owner.get("instance_id") != get_instance_id():
        return
    existing["owner"] = None
    write_lock(root, existing)
