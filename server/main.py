from services.runtime_logging import configure_stdio

configure_stdio()

import asyncio
import hmac
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

import config_store
import paths
from db_migrate import consume_family_cache_rewarm_flag, upgrade_db
from routers import backup, detail, download_submit, download_tasks, library, media, rss_engine, search, settings, setup, tracking, subtitles
from services import library_lock
from services.proxy import init_proxy_url_cache
from services.organize import organize_loop
from services.rss_poller import rss_poll_loop
from services.library_health import library_root_health_loop
from services.anime_meta_poller import anime_meta_poll_loop

# 本地一体版(Windows)没给 env 时,默认库根用 D:\AnimeLibrary(比安装目录下的
# animelibrary 更合用户预期)。但 Docker/compose 会用环境变量 LIBRARY_ROOT 指定库根,
# 此时必须以 env 为准——之前这里无条件覆盖,把 Docker 的 /anime 顶成了 D:\AnimeLibrary
# (再被 resolve_library_root 剥成容器临时层里的 /AnimeLibrary),导致库根没落在挂载目录上。
if not os.getenv("LIBRARY_ROOT"):
    config_store.DEFAULTS["library_root"] = r"D:\AnimeLibrary"

try:
    # library_root此刻可能不可达(网络共享/移动硬盘开机时经常比这个服务本身
    # 启动得慢)——建表这一步失败不能让整个后端进程直接崩掉退出,不然前端
    # 连"当前媒体库路径无法访问"这条提醒都没法显示(提醒本身要靠后端接口)。
    # 跳过建表不影响后续:library_root_health_loop检测到library_root变得
    # 可达时会自动补跑一次upgrade_db()。
    upgrade_db()
except Exception as e:
    print(f"[DB] 启动时建表失败,library_root可能暂时不可达,等它恢复后会自动重试: {e}")

async def rewarm_family_cache_task():
    """季度算法升级导致家族缓存被清空之后,把媒体库里已绑定bgm_id的番重新预热一遍。

    不预热的话,缓存空着的这段时间里媒体库详情页拿不到"作品名目录"的合法桶名,
    那些目录会暂时折叠进Specials/Others,要等用户下次点"修复媒体库"才恢复。
    这纯粹是升级带来的临时退化,不该让用户自己去点。

    只在真的清过缓存的那一次启动跑(consume_family_cache_rewarm_flag),
    平常启动完全不做这件事。逐个串行、复用现成的prefetch_rename_cache_task
    (它自己开session、自己吞异常、自带同bgm_id去重),失败不影响别的番——
    没预热上的家族在真正被用到时会自然按未命中重算。
    """
    import re

    from database import SessionLocal
    from models import LocalMedia
    from services.bgm_series_cache import prefetch_rename_cache_task

    db = SessionLocal()
    try:
        targets = []
        for m in db.query(LocalMedia).filter(LocalMedia.bgm_id.isnot(None)).all():
            # 传进去的是"番名",不是文件夹名——它会被当成resolve_series_identity的
            # fallback_title,带着" [bgm-N]"后缀的话可能拼出重复后缀的标题。
            title = re.sub(rf"\s*\[bgm-{m.bgm_id}\]$", "", m.folder_name).strip()
            targets.append((m.bgm_id, title or m.folder_name))
    finally:
        db.close()

    print(f"[REWARM] 家族缓存已重置,开始重新预热 {len(targets)} 部番")
    for bgm_id, folder_name in targets:
        await prefetch_rename_cache_task(bgm_id, folder_name)
    print("[REWARM] 预热完成")


def _resolved_library_root() -> str:
    """当前运行环境下 library_root 的真实路径(供占用锁/释放用),和 get_library_root 同口径。"""
    return str(paths.resolve_library_root(config_store.read_ini().get("library_root") or ""))


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 锁定的库/下载目录/端口(Docker 的 env)一律以 env 为准——已在 config_store.read_ini 与
    # services.common.get_setting 底层统一覆盖,这里读到的就是 env 值,无需再额外校正。
    # 占用锁:判定本实例对库目录是正常(独占写者)还是只读(被别的实例占用/目录不可达/锁写不进)。
    # 必须在启动写者循环之前。目录不可达时判为 pending(只读),library_root_health_loop 里的
    # 心跳会在它恢复可达且空闲时自动升级为正常。
    lib_root = _resolved_library_root()
    # 尽力建立库目录与下载暂存目录:Docker 默认 /anime、/downloads,用户若在设置里改成别的
    # 路径也一并建好,省得首次下载/整理因目录不存在而失败。建不了(权限/不可达)不阻断启动,
    # 占用锁和健康探测会据实判定只读。
    ini = config_store.read_ini()
    import pathlib
    # 库目录按 resolve 后口径建(和占用锁一致);下载暂存按原值建(和下发给 qB 的口径一致)。
    _to_make = []
    if ini.get("library_root"):
        _to_make.append(paths.resolve_library_root(ini["library_root"]))
    if ini.get("download_root"):
        _to_make.append(pathlib.Path(ini["download_root"]))
    for d in _to_make:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(f"[INIT] 建立目录失败(忽略): {d} -> {e}")
    st = library_lock.acquire(lib_root)
    print(f"[LOCK] 库占用判定: mode={st.mode} reason={st.reason} root={st.library_root} library_id={st.library_id}")

    init_proxy_url_cache()  # 填充内存缓存,之后get_proxy_url()不再查DB(见services/common.py)
    task = asyncio.create_task(organize_loop())
    rss_task = asyncio.create_task(rss_poll_loop())
    health_task = asyncio.create_task(library_root_health_loop())
    anime_meta_task = asyncio.create_task(anime_meta_poll_loop())
    rewarm_task = asyncio.create_task(rewarm_family_cache_task()) \
        if consume_family_cache_rewarm_flag() else None
    yield
    task.cancel()
    rss_task.cancel()
    health_task.cancel()
    anime_meta_task.cancel()
    if rewarm_task:
        rewarm_task.cancel()
    # 优雅退出:尽力清掉自己持有的占用(保留 library_id),让下一个实例能立刻接管;
    # 崩溃没跑到这里就交给心跳 TTL 兜底。
    try:
        library_lock.release(lib_root)
    except Exception as e:
        print(f"[LOCK] 释放占用锁时出错(忽略): {e}")


app = FastAPI(title="Anime Hub API", lifespan=lifespan)


# 共享密钥鉴权。设计:客户端与服务端共用一串静态密钥(不做账号登录)。
# - 密钥从环境变量 API_KEY 读;**留空=不启用鉴权**,保持本地 all-in-one(Windows 服务)
#   原有行为不变,只有 Docker/远程部署需要设置它(并由客户端在每个请求带上)。
# - 放行 /media/* 这些只读图片端点:封面走 <img> 直连,带不了自定义请求头;它们不改状态、
#   不碰库文件,敏感操作(下载/删除/设置/观看)仍在鉴权之内。
# - OPTIONS 预检放行,交给外层 CORS 处理。
API_KEY = os.getenv("API_KEY", "").strip()
_AUTH_EXEMPT_PREFIXES = ("/media/",)
# /auth/status 放行:客户端连接前要先探测"这个后端要不要密钥",这一步本身不能要求密钥。
_AUTH_EXEMPT_EXACT = {"/", "/auth/status"}


def _provided_key(request) -> str:
    key = request.headers.get("x-api-key")
    if key:
        return key
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


class ApiKeyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if not API_KEY or request.method == "OPTIONS":
            return await call_next(request)
        path = request.url.path
        if path in _AUTH_EXEMPT_EXACT or path.startswith(_AUTH_EXEMPT_PREFIXES):
            return await call_next(request)
        provided = _provided_key(request)
        if not provided or not hmac.compare_digest(provided, API_KEY):
            return JSONResponse({"detail": "未授权：缺少或错误的 API 密钥"}, status_code=401)
        return await call_next(request)


# 中间件顺序:先加鉴权(内层)、再加 CORS(外层)。CORS 在外层才能处理预检、
# 并给包括 401 在内的所有响应补上跨域头,否则前端读不到状态码会误判为断网。
app.add_middleware(ApiKeyMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def read_root():
    return {"message": "Hello, Anime Hub!"}


@app.get("/auth/status")
def auth_status():
    """公开端点(不需密钥):告诉客户端这个后端是否启用了共享密钥鉴权。
    客户端连接编辑器据此决定要不要显示并强制填写「共享密钥」。"""
    return {"auth_required": bool(API_KEY)}


# 每个路由文件对应前端的一个画面,方便按页面定位/维护对应的接口
app.include_router(library.router)   # LibraryPage  影视库
app.include_router(search.router)    # SearchPage   搜索
app.include_router(detail.router)    # DetailPage   详情
app.include_router(tracking.router)  # TrackingPage 追更
app.include_router(download_submit.router)  # DownloadPage 下载
app.include_router(download_tasks.router)   # DownloadManagerPage 下载详情
app.include_router(rss_engine.router)  # RssPage    RSS订阅一览(RSS引擎,见services/rss_poller.py)
app.include_router(settings.router)  # SettingsPage 设置
app.include_router(setup.router)     # QbittorrentSetupPage 首次引导
app.include_router(backup.router)    # SettingsPage 备份与迁移
app.include_router(media.router)     # 通用图片代理,跨页面复用
app.include_router(subtitles.router)  # 媒体库手动字幕搜索和下载

