"""数据目录/配置文件该放哪的判断。

PyInstaller冻结成exe运行时(比如注册成Windows服务的部署方式)用独立于安装目录的
%ProgramData%,升级/卸载重装安装目录本身时才不会把用户数据搞丢;
源码/开发环境下沿用代码目录本身,方便调试直接看文件,行为不变。
"""
import os
import platform
import sys
from pathlib import Path

IS_FROZEN = getattr(sys, "frozen", False)


def is_linux_runtime() -> bool:
    """当前进程是否跑在 Linux / 容器里(Docker 后端)。与 resolve_library_root 同一判据,
    给迁移防呆、路径风格校验共用,避免各处各写一份。"""
    return os.path.exists("/.dockerenv") or platform.system() == "Linux"


def classify_path_os(raw_path: str) -> str:
    """粗分一个路径属于哪种操作系统风格,用于「禁止跨系统迁移」防呆:
    - windows:盘符(如 D:\\...)或 UNC(\\\\host\\share)
    - linux:以 / 开头的绝对路径
    - unknown:空串/相对路径等拿不准的,交给调用方按"放行"处理
    """
    s = (raw_path or "").strip()
    if not s:
        return "unknown"
    if s.startswith("\\\\") or s.startswith("//"):  # UNC,先于单斜杠判断
        return "windows"
    if len(s) >= 2 and s[1] == ":":  # 盘符
        return "windows"
    if s.startswith("/"):
        return "linux"
    return "unknown"


def resolve_library_root(raw_path: str) -> Path:
    """把配置里存的 library_root 解析成**当前运行环境下的真实路径**。

    Windows(含 all-in-one Windows 服务)原样用;跑在 Docker / Linux 里时,配置值若是
    带盘符的 Windows 路径(如 D:\\AnimeLibrary)则去掉盘符映射到容器内挂载路径
    (/AnimeLibrary),盘符不限于 D。配置值本身若已是 Linux 路径(如 /anime)则原样返回。

    这是读库/建库/锁/健康探测共用的唯一解析口径,避免各处各写一份 Docker 重写逻辑而分叉。
    """
    normalized = raw_path.replace("\\", "/")
    in_container = os.path.exists("/.dockerenv") or platform.system() == "Linux"
    # 形如 "X:/..." 的带盘符绝对路径:第 2 个字符是冒号。
    if in_container and len(normalized) >= 2 and normalized[1] == ":":
        return Path(normalized[2:] or "/")
    return Path(raw_path)


def get_data_dir() -> Path:
    """数据库/配置文件的存放根目录。

    Docker 部署可用环境变量 HAMSTASH_DATA_DIR 指向一个持久化命名卷(如 /data),让实例身份
    (instance_id)、图片缓存等随卷持久化——否则重建镜像后 instance_id 变化,服务会把自己
    上一轮写的占用锁误判成"别人的",短暂降级只读。
    """
    override = os.getenv("HAMSTASH_DATA_DIR")
    if override:
        return Path(override)
    if IS_FROZEN:
        return Path(os.getenv("ProgramData", r"C:\ProgramData")) / "hamstash"
    return Path(__file__).resolve().parent


def get_settings_ini_default() -> Path:
    data_dir = get_data_dir()
    return data_dir / "settings.ini" if IS_FROZEN else data_dir / "data" / "settings.ini"


def get_image_cache_dir() -> Path:
    """封面图片本地缓存目录,跟设置/数据库同一套"升级/卸载重装不丢数据"的规则。"""
    data_dir = get_data_dir()
    return data_dir / "image_cache" if IS_FROZEN else data_dir / "data" / "image_cache"


def get_id_mapping_snapshot_file() -> Path:
    """BangumiExtLinker映射快照(bgm_id->anidb_id等)本地磁盘副本,跟image_cache同一套
    "升级/卸载重装不丢数据"规则。下载失败时用这份旧副本兜底,而不是直接失效。"""
    data_dir = get_data_dir()
    base = data_dir if IS_FROZEN else data_dir / "data"
    return base / "id_mapping_snapshot.json"


def get_db_location_pointer_file() -> Path:
    """记录"数据库文件当前实际在哪"的一个极小指针文件,供database.py引导逻辑用。
    丢了也无所谓:引导逻辑会当作数据库还在老的默认位置,顶多重新走一遍搬运判断。
    """
    data_dir = get_data_dir()
    return data_dir / "db_location.txt" if IS_FROZEN else data_dir / "data" / "db_location.txt"


def get_install_dir() -> Path:
    """软件安装根目录,给下载暂存/媒体库根目录的默认值当锚点用。

    打包运行时(PyInstaller frozen)exe的实际布局是
    `$INSTDIR\\backend\\hamstash-server\\hamstash-server.exe`(见
    client/src-tauri/windows/hooks.nsh 里NSSM注册服务时用的路径),
    往上三层就是NSIS安装时用户选的$INSTDIR。源码/开发环境下没有安装目录这个概念,
    退回到本仓库根目录(server目录的上一级)。
    """
    if IS_FROZEN:
        return Path(sys.executable).resolve().parent.parent.parent
    return Path(__file__).resolve().parent.parent


def get_default_download_root() -> Path:
    """下载暂存目录默认值:安装目录下的 AnimeDownloads 文件夹。"""
    return get_install_dir() / "AnimeDownloads"


def get_default_library_root() -> Path:
    """媒体库根目录默认值:安装目录下的 animelibrary 文件夹。"""
    return get_install_dir() / "animelibrary"


def library_root_locked() -> bool:
    """库根是否由部署环境固定(给了 LIBRARY_ROOT 环境变量)。
    Docker/compose 下库根就是容器挂载点(/anime),且 server 与 qB 两容器必须看到同一路径,
    客户端不允许随意改——改成别的路径会落到容器临时层、qB 也看不到,整条链路都会断。"""
    return bool(os.getenv("LIBRARY_ROOT"))


def download_root_locked() -> bool:
    """下载暂存目录是否由部署环境固定(给了 DOWNLOAD_ROOT 环境变量)。同 library_root_locked。"""
    return bool(os.getenv("DOWNLOAD_ROOT"))


def server_port_locked() -> bool:
    """后端监听端口是否由部署环境固定(给了 SERVER_PORT 环境变量)。Docker 下端口由容器 CMD
    与 compose 映射决定,客户端改它没意义(容器内始终监听 SERVER_PORT)——故锁定。
    Windows 一体版不设该 env(改从 settings.ini 读),仍可在设置页修改。"""
    return bool(os.getenv("SERVER_PORT"))


# 受部署环境(env)固定的设置键 -> 对应环境变量名。Docker/compose 给了这些 env 时,
# 这几个设置由容器挂载点/映射决定,客户端改不了。
_LOCKED_SETTING_ENV = {
    "library_root": "LIBRARY_ROOT",
    "download_root": "DOWNLOAD_ROOT",
    "server_port": "SERVER_PORT",
}


def locked_setting_value(key: str) -> str | None:
    """该设置键若由部署环境 env 固定,返回其 env 值(字符串),否则 None。

    让所有读取点(read_ini / get_setting)在锁定时**一律以 env 为准**,凌驾于
    DB/ini 里可能残留的旧值之上——确定性地消除「持久化旧值顶掉 env」这类问题,
    不依赖任何一次性写入或启动时序。"""
    env_name = _LOCKED_SETTING_ENV.get(key)
    if env_name:
        val = os.getenv(env_name)
        if val:
            return val
    return None
