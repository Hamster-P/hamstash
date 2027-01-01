// lib.rs
use std::collections::HashMap;
use std::path::PathBuf;
use std::process::Command;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// 后端服务默认端口(避开 qBittorrent WebUI 默认的 8080)。
/// 跟 server/config_store.py::DEFAULTS["server_port"] 保持一致。
const DEFAULT_API_PORT: u16 = 17420;

/// settings.ini 的位置,跟 server/paths.py 的判断一致:
/// - 打包安装(release):%ProgramData%\hamstash\settings.ini
/// - 源码/开发(debug):<仓库>/server/data/settings.ini
fn settings_ini_path() -> PathBuf {
    if cfg!(debug_assertions) {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../server/data/settings.ini")
    } else {
        let program_data =
            std::env::var("ProgramData").unwrap_or_else(|_| r"C:\ProgramData".to_string());
        PathBuf::from(program_data).join("hamstash").join("settings.ini")
    }
}

/// 后端实际监听的端口。读 settings.ini 里的 `server_port`(手工找那一行,不引 ini 解析库),
/// 读不到 / 解析失败一律回落默认值。进程内只算一次。
fn api_port_value() -> u16 {
    static CACHED: OnceLock<u16> = OnceLock::new();
    *CACHED.get_or_init(|| {
        let Ok(text) = std::fs::read_to_string(settings_ini_path()) else {
            return DEFAULT_API_PORT;
        };
        for line in text.lines() {
            let line = line.trim();
            if let Some(rest) = line.strip_prefix("server_port") {
                if let Some(v) = rest.trim_start().strip_prefix('=') {
                    if let Ok(port) = v.trim().parse::<u16>() {
                        if port >= 1024 {
                            return port;
                        }
                    }
                }
            }
        }
        DEFAULT_API_PORT
    })
}

/// 前端启动时 invoke 一次,拿到后端端口后拼出 API_BASE(见 client/src/api.ts)。
#[tauri::command]
fn api_port() -> u16 {
    api_port_value()
}

/// 当前连接的后端。设计:客户端可连不同后端(本地 Windows 服务 / 远程 NAS Docker),
/// base_url 与共享密钥由前端在连接/切换时通过 set_backend 热更下发。base_url 为空时
/// 回退本地默认(http://127.0.0.1:{settings.ini 端口}),保证前端尚未下发前 all-in-one 也能工作。
#[derive(Clone, Default)]
struct Backend {
    base_url: String,
    key: String,
    // 本机播放前缀(SMB 盘符/UNC 等):播放器拿到的是本机绝对路径,要用它(而不是后端
    // 容器视角的 library_root)把路径拆成 rel_path 再上报。留空=回退用后端 library_root
    // (all-in-one 同机时两者一致)。
    prefix: String,
}

impl Backend {
    fn base(&self) -> String {
        if self.base_url.is_empty() {
            format!("http://127.0.0.1:{}", api_port_value())
        } else {
            self.base_url.clone()
        }
    }
    fn url(&self, path: &str) -> String {
        format!("{}{}", self.base(), path)
    }
    fn get(&self, path: &str) -> reqwest::RequestBuilder {
        let r = reqwest::Client::new().get(self.url(path));
        if self.key.is_empty() { r } else { r.header("x-api-key", self.key.as_str()) }
    }
    fn post(&self, path: &str) -> reqwest::RequestBuilder {
        let r = reqwest::Client::new().post(self.url(path));
        if self.key.is_empty() { r } else { r.header("x-api-key", self.key.as_str()) }
    }
}

static ACTIVE_BACKEND: OnceLock<Mutex<Backend>> = OnceLock::new();

fn active_backend() -> &'static Mutex<Backend> {
    ACTIVE_BACKEND.get_or_init(|| Mutex::new(Backend::default()))
}

/// 取当前后端快照。播放会话在启动那一刻快照一次并随会话携带,这样"从 A 起播后切到 B"时,
/// 这次播放的进度仍上报回 A(见 ExternalTarget / run_mpv_ipc_listener)。
fn current_backend() -> Backend {
    active_backend().lock().unwrap().clone()
}

/// 前端连接/切换后端时下发地址、密钥与本机播放前缀。base_url 形如 http://192.168.1.10:17420,
/// 留空=回退本地默认;prefix 为本机播放前缀,留空=回退用后端 library_root。
#[tauri::command]
fn set_backend(base_url: String, key: String, prefix: String) {
    let mut b = active_backend().lock().unwrap();
    b.base_url = base_url.trim_end_matches('/').to_string();
    b.key = key;
    b.prefix = prefix;
}

/// 读 <prefix>/.hamstash_lock.json 里的 library_id,给前端做"本机播放前缀与后端是不是同一个
/// 库"的一致性校验用(见 connection.ts::verifyPrefix)。刻意走 Rust std::fs 读任意路径
/// (SMB 盘符 Z:\ 或 UNC \\nas\anime),绕开 fs 插件对任意盘符/UNC 极难配准的 scope 限制。
/// 读不到文件或解析不出 library_id 一律返回 None,由前端按"不一致"处理。
#[tauri::command]
fn read_lock_library_id(prefix: String) -> Option<String> {
    let trimmed = prefix.trim();
    if trimmed.is_empty() {
        return None;
    }
    let base = trimmed.trim_end_matches(['\\', '/']);
    // 前缀是正斜杠风格就用 /,否则用 \(Windows 本机/盘符/UNC 常见),与前端口径一致。
    let sep = if base.contains('/') && !base.contains('\\') { '/' } else { '\\' };
    let path = format!("{base}{sep}.hamstash_lock.json");
    let text = std::fs::read_to_string(&path).ok()?;
    let v: serde_json::Value = serde_json::from_str(&text).ok()?;
    v.get("library_id")?.as_str().map(|s| s.to_string())
}

use tauri::webview::PageLoadEvent;
use std::sync::atomic::{AtomicBool, Ordering};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, LogicalPosition, LogicalSize, Manager, Webview, WebviewBuilder, WebviewUrl};
use tauri_plugin_window_state::{AppHandleExt, StateFlags};
use tauri_plugin_shell::ShellExt;
use tokio::io::{self, AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::windows::named_pipe::ClientOptions;

const BGM_EMBED_LABEL: &str = "bgm-embed";
const MAIN_WINDOW_LABEL: &str = "main";

/// 当前展示中的"内嵌Bangumi详情页"子webview,连同创建它时用的代理地址一起记着——
/// 子webview的代理是创建时固化进WebView2 environment的,没法热改,
/// 只能靠比对这个值来决定要不要销毁重建。
struct BgmEmbed {
    webview: Webview,
    proxy: Option<String>,
}

/// 同一时间只需要一个内嵌webview,不用HashMap管理多个。
/// 用tokio的异步Mutex(而不是std::sync::Mutex)是因为下面要跨await持有它:
/// "查状态-读代理设置-创建"必须是一个不可被打断的整体,详见embed_bgm_webview。
struct BgmEmbedState(tokio::sync::Mutex<Option<BgmEmbed>>);

/// 在详情页里"内嵌"打开Bangumi详情页,用的是Tauri的"子webview"机制
/// (window.add_child,而不是新开一个独立窗口)——子webview可以单独设代理(.proxy_url),
/// 只影响这一个子webview,不会连累主窗口(承载React应用、访问本地后端 127.0.0.1:<后端端口>)。
/// 子webview在父窗口里的位置/大小由前端传入(对应详情页里那块占位div在屏幕上的实际位置),
/// 视觉上就是"内嵌"在页面布局里的效果。
///
/// 如果子webview已经存在(比如从一部番切到另一部),直接复用、导航到新地址+更新位置大小,
/// 不重新创建(创建时才会读一次代理设置,复用能避免每次切换番剧都重新读设置/重建的开销);
/// 只有代理地址变了才销毁重建,因为代理没法在已有webview上热改。
#[tauri::command]
async fn embed_bgm_webview(
    app: AppHandle,
    state: tauri::State<'_, BgmEmbedState>,
    bgm_id: i64,
    x: f64,
    y: f64,
    width: f64,
    height: f64,
) -> Result<(), String> {
    let target = format!("https://bgm.tv/subject/{}", bgm_id);
    let target_url = target.parse().map_err(|e| format!("URL解析失败: {}", e))?;
    let position = LogicalPosition::new(x, y);
    let size = LogicalSize::new(width, height);

    // 整个"查状态-读代理设置-创建"流程都在同一把异步锁里,中途不放手。
    // 前端是React.StrictMode,dev下effect会mount->cleanup->mount,进详情页时
    // 这个命令会被连着触发两次;之前的写法在await读代理设置前就把锁松开了,
    // 第二次进来时第一次的add_child还没落地、状态里还是None,于是两次都去创建
    // 同一个label,后一次必然报"a webview with label bgm-embed already exists"。
    let mut guard = state.0.lock().await;

    // 拿不到/请求失败就当作没配代理,不阻断功能,降级成直连行为。
    let proxy_url = fetch_proxy_url(&current_backend()).await;

    match guard.as_ref().map(|embed| embed.proxy == proxy_url) {
        Some(true) => {
            let embed = guard.as_ref().ok_or_else(|| "内嵌webview状态异常".to_string())?;
            embed
                .webview
                .navigate(target_url)
                .map_err(|e| format!("导航失败: {}", e))?;
            embed
                .webview
                .set_position(position)
                .map_err(|e| format!("设置位置失败: {}", e))?;
            embed
                .webview
                .set_size(size)
                .map_err(|e| format!("设置大小失败: {}", e))?;
            return Ok(());
        }
        // 代理设置变了:销毁重建,否则改完设置还在用老代理(表现为"改了还是白的")。
        Some(false) => {
            if let Some(old) = guard.take() {
                let _ = old.webview.close();
            }
        }
        None => {}
    }

    let window = app
        .get_window(MAIN_WINDOW_LABEL)
        .ok_or_else(|| "找不到主窗口".to_string())?;

    // 页面加载完成时通知前端,让它把"加载中"的占位状态收掉。加载不出来时
    // (国内网络连不上bgm.tv)这个事件永远不来,前端靠超时给出可操作的提示,
    // 而不是把用户晾在一块没有任何反馈的白框前面。
    let mut builder = WebviewBuilder::new(BGM_EMBED_LABEL, WebviewUrl::External(target_url))
        .on_page_load(|webview, payload| {
            if payload.event() == PageLoadEvent::Finished {
                let _ = webview.app_handle().emit("bgm-embed-loaded", ());
            }
        });

    if let Some(proxy) = &proxy_url {
        match proxy.parse::<tauri::Url>() {
            Ok(parsed) => {
                let scheme = parsed.scheme().to_ascii_lowercase();
                if scheme == "http" || scheme == "socks5" {
                    // http / socks5 走 Tauri 原生 proxy_url。
                    builder = builder.proxy_url(parsed);
                } else if scheme == "socks4" || scheme == "socks4a" {
                    // tauri-runtime-wry 的 parse_proxy_url 只认 http/socks5,socks4 会
                    // 直接 Err(InvalidProxyUrl) 让 add_child 整个失败。绕过它:
                    // WebView2 底层是 Chromium,--proxy-server 原生支持 socks4://,
                    // 用 additional_browser_args 直喂(会覆盖 wry 默认参数,所以把
                    // 默认那串 --disable-features 也一并带上)。socks4a 的远程 DNS
                    // 语义 Chromium 的 socks4:// 已默认按 4a 处理,不用区分。
                    let (host, port) = (
                        parsed.host_str().unwrap_or("127.0.0.1"),
                        parsed.port().unwrap_or(1080),
                    );
                    builder = builder.additional_browser_args(&format!(
                        "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection \
                         --proxy-server=socks4://{host}:{port}"
                    ));
                } else {
                    eprintln!("[embed_bgm_webview] 不支持的代理协议,内嵌页直连: {}", proxy);
                }

                // wry 把代理(不管走哪条路)塞进 WebView2 environment 的
                // AdditionalBrowserArguments,而 environment 按 data_directory 复用。
                // 不单独指定目录的话这个子 webview 会跟主窗口共用用户数据目录,而
                // WebView2 要求同一目录下 browser arguments 必须一致 —— 结果就是代理
                // 要么让创建直接失败,要么被静默忽略、沿用主窗口那份(没代理)。
                // 给它自己的目录才能拿到独立 environment,代理才真正生效。
                match app.path().app_local_data_dir() {
                    Ok(dir) => builder = builder.data_directory(dir.join("bgm-embed")),
                    Err(e) => eprintln!(
                        "[embed_bgm_webview] 取应用数据目录失败,代理可能不生效: {}",
                        e
                    ),
                }
            }
            Err(_) => eprintln!("[embed_bgm_webview] 代理地址解析失败,忽略: {}", proxy),
        }
    }

    let webview = window
        .add_child(builder, position, size)
        .map_err(|e| format!("创建内嵌webview失败: {}", e))?;

    *guard = Some(BgmEmbed {
        webview,
        proxy: proxy_url,
    });
    Ok(())
}

/// 详情页所在区域尺寸/位置变化时(比如窗口resize)调用,同步更新已存在的子webview。
/// 还没创建子webview时(比如用户还没打开过详情页)直接忽略,不算错误。
#[tauri::command]
async fn resize_bgm_webview(
    state: tauri::State<'_, BgmEmbedState>,
    x: f64,
    y: f64,
    width: f64,
    height: f64,
) -> Result<(), String> {
    let guard = state.0.lock().await;
    if let Some(embed) = guard.as_ref() {
        embed
            .webview
            .set_position(LogicalPosition::new(x, y))
            .map_err(|e| format!("设置位置失败: {}", e))?;
        embed
            .webview
            .set_size(LogicalSize::new(width, height))
            .map_err(|e| format!("设置大小失败: {}", e))?;
    }
    Ok(())
}

/// 离开详情页时调用,销毁子webview——不清理的话它会作为独立于React渲染树之外的
/// 原生图层,继续悬停在原来的屏幕位置上,盖住切换过去的其他页面内容。
#[tauri::command]
async fn close_bgm_webview(state: tauri::State<'_, BgmEmbedState>) -> Result<(), String> {
    let mut guard = state.0.lock().await;
    if let Some(embed) = guard.take() {
        embed.webview.close().map_err(|e| format!("关闭失败: {}", e))?;
    }
    Ok(())
}

/// 读后端的effective_proxy_url:设置页手填的地址优先,留空时是后端探测到的系统代理
/// (见server/services/common.py的_detect_system_proxy)。读proxy_url的话,
/// 用户明明开着系统代理却没在设置页填过,这里就会拿到空值、白白降级成直连。
async fn fetch_proxy_url(backend: &Backend) -> Option<String> {
    let resp = backend.get("/settings").send().await.ok()?;
    let data: serde_json::Value = resp.json().await.ok()?;
    let proxy = data.get("effective_proxy_url")?.as_str()?.trim().to_string();
    if proxy.is_empty() {
        None
    } else {
        Some(proxy)
    }
}

/// 读后端配置的媒体库根目录,给下面 split_library_path 拆路径用。
async fn fetch_library_root(backend: &Backend) -> Option<String> {
    let resp = backend.get("/settings").send().await.ok()?;
    let data: serde_json::Value = resp.json().await.ok()?;
    let root = data.get("library_root")?.as_str()?.trim().to_string();
    if root.is_empty() {
        None
    } else {
        Some(root)
    }
}

/// 把播放器上报的绝对路径拆成 {folder_name, filename, rel_path},跟前端
/// LibraryPage.tsx::parseLibraryPath 同一套口径:分隔符统一成'\\'、前缀比较
/// 大小写不敏感,但按字符数(不是字节数,CJK路径下按字节切片会崩)从原始大小写
/// 字符串上切,保留磁盘上文件夹/文件名的真实大小写。不落在 library_root 下、
/// 或落在 library_root 本身(不含子路径)时返回 None。
fn split_library_path(full_path: &str, library_root: &str) -> Option<(String, String, String)> {
    let normalized_root: String = library_root
        .trim_end_matches(['/', '\\'])
        .replace('/', "\\")
        .to_lowercase();
    let normalized_full: String = full_path.replace('/', "\\");
    if !normalized_full.to_lowercase().starts_with(&normalized_root) {
        return None;
    }

    let root_char_len = normalized_root.chars().count();
    let rel: String = normalized_full
        .chars()
        .skip(root_char_len)
        .collect::<String>()
        .trim_start_matches('\\')
        .to_string();

    let parts: Vec<&str> = rel.split('\\').filter(|p| !p.is_empty()).collect();
    if parts.len() < 2 {
        return None;
    }
    let folder_name = parts[0].to_string();
    let filename = parts[parts.len() - 1].to_string();
    let rel_path = parts.join("/");
    Some((folder_name, filename, rel_path))
}

/// 切集这一刻立即调用:后台自己把这次观看直接写进库(不经过前端),同时把消息广播给
/// 前端——前端如果活着(监听器还在)就借这条消息乐观刷新画面,前端死没死都不影响
/// 这次写库有没有成功(见 lib.rs 顶部关于 Session 0 / 记录职责的说明)。
async fn report_episode_started(app: &AppHandle, backend: &Backend, event_name: &str, full_path: &str) {
    // 拆 rel_path 用「本机播放前缀」(播放器拿到的是本机路径);前缀留空时回退用后端 library_root
    // (all-in-one 同机两者一致)。远程后端下后端 library_root 是容器路径,拿它拆本机路径会拆不出来。
    let root = if !backend.prefix.is_empty() {
        Some(backend.prefix.clone())
    } else {
        fetch_library_root(backend).await
    };
    if let Some(root) = root {
        if let Some((folder_name, filename, rel_path)) = split_library_path(full_path, &root) {
            let body = serde_json::json!({
                "folder_name": folder_name,
                "filename": filename,
                "rel_path": rel_path,
            });
            if let Err(e) = backend
                .post("/library/watch")
                .json(&body)
                .send()
                .await
            {
                eprintln!("[watch-report] 上报已看失败(不影响播放): {}", e);
            }
        } else {
            eprintln!("[watch-report] 路径不在媒体库目录下,跳过上报: {}", full_path);
        }
    } else {
        eprintln!("[watch-report] 读取 library_root 失败,跳过上报: {}", full_path);
    }
    let _ = app.emit(event_name, serde_json::json!({ "path": full_path }));
}

#[tauri::command]
fn greet(name: &str) -> String {
    format!("Hello, {}! You've been greeted from Rust!", name)
}

const POTPLAYER_TITLE_SUFFIX: &str = " - PotPlayer";

/// 每秒轮询一次:EnumWindows是纯本地调用(亚毫秒级),这个频率完全无感,
/// 换来的是切集后1秒内就能标记上。
const EXTERNAL_POLL: Duration = Duration::from_secs(1);
/// 连续这么多轮一个PotPlayer窗口都没有,才认定播放器已经关了(切文件时标题可能短暂读不到)。
const EXTERNAL_MISS_LIMIT: u32 = 8;

/// 外置播放器当前的监视目标。
///
/// 刻意不跟踪pid:PotPlayer默认是单实例的,播放中再从HamStash点另一部番,新进程会把文件
/// 交接给已有进程后自己立刻退出——真正在播的是那个老进程,认死spawn出来的pid会直接跟丢。
/// 改成只认"标题里的文件名是否落在我们启动的那个目录下",单实例/多实例都天然支持,
/// 也顺带满足了"只标记HamStash拉起的播放"这个约束(用户自己另开的视频不在这个目录里)。
/// 同一时间只监视一个目标(最后一次点播放的那个),再点一次就整体切过去。
struct ExternalTarget {
    launch_dir: std::path::PathBuf,
    last_filename: String,
    // 这次播放所属的后端快照:切集上报用它,而不是"当前选中的后端"——
    // 从 A 起播后即便客户端切到 B,这次播放的进度仍回 A。
    backend: Backend,
}

static EXTERNAL_TARGET: OnceLock<Mutex<Option<ExternalTarget>>> = OnceLock::new();
static EXTERNAL_WATCHER_RUNNING: OnceLock<Mutex<bool>> = OnceLock::new();

fn external_target() -> &'static Mutex<Option<ExternalTarget>> {
    EXTERNAL_TARGET.get_or_init(|| Mutex::new(None))
}

fn external_watcher_running() -> &'static Mutex<bool> {
    EXTERNAL_WATCHER_RUNNING.get_or_init(|| Mutex::new(false))
}

// 新增：从 main.rs 剪切过来
#[tauri::command]
fn open_external_player(app: AppHandle, video_path: String, player_path: String) {
    println!("准备播放视频: {} \n使用播放器: {}", video_path, player_path);

    match Command::new(&player_path).arg(&video_path).spawn() {
        Ok(_) => {
            println!("播放器启动成功");
            // PotPlayer自动连播切到下一集时,我们这边没有任何回调可用(它不像mpv有IPC),
            // 只能靠轮询窗口标题来发现"当前播放的文件变了"。启动目录用点击那一集的父目录——
            // 自动连播是在同一个目录(同一季)里往下走的。
            let path = std::path::Path::new(&video_path);
            let dir = path.parent().map(|d| d.to_path_buf());
            let filename = path.file_name().map(|n| n.to_string_lossy().to_string());
            if let (Some(launch_dir), Some(filename)) = (dir, filename) {
                // 立即切换监视目标,不等播放器窗口起来——窗口没起来之前轮询自然匹配不上,
                // 起来了自然就匹配上了,不需要一个"先等窗口出现"的前置阶段。
                // 点击的那一集前端在这之前已经乐观标记过了,拿它做种子避免重复上报。
                *external_target().lock().unwrap() = Some(ExternalTarget {
                    launch_dir,
                    last_filename: filename,
                    backend: current_backend(),
                });

                // 监视循环全局只跑一个;已经在跑的话,它下一轮自然读到上面新设的目标。
                let should_spawn = {
                    let mut running = external_watcher_running().lock().unwrap();
                    if *running {
                        false
                    } else {
                        *running = true;
                        true
                    }
                };
                if should_spawn {
                    tauri::async_runtime::spawn(async move {
                        loop {
                            run_potplayer_title_watcher(app.clone()).await;
                            // 熄火前在持有running锁的情况下再确认一次有没有新目标:
                            // 上面是"先设target再看running",这里是"先锁running再看target",
                            // 两边顺序相反才能保证"监视循环正在退出时用户刚好点了播放"
                            // 不会漏掉——要么这里看得到新target继续盯,要么那边看到
                            // running已经false、自己拉起一个新的。
                            let mut running = external_watcher_running().lock().unwrap();
                            if external_target().lock().unwrap().is_none() {
                                *running = false;
                                break;
                            }
                        }
                    });
                }
            }
        }
        Err(e) => eprintln!("拉起播放器失败: {}", e),
    }
}

/// 枚举当前所有PotPlayer播放窗口的标题(形如"<文件名> - PotPlayer")。
/// 后端是以Windows服务(Session 0)跑的,读不到用户会话里的窗口,所以这件事
/// 只能放在跑在用户会话里的Tauri客户端进程做。
#[cfg(windows)]
fn enum_potplayer_titles() -> Vec<String> {
    use windows_sys::core::BOOL;
    use windows_sys::Win32::Foundation::{HWND, LPARAM, TRUE};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        EnumWindows, GetWindowTextLengthW, GetWindowTextW,
    };

    unsafe extern "system" fn cb(hwnd: HWND, lparam: LPARAM) -> BOOL {
        let out = unsafe { &mut *(lparam as *mut Vec<String>) };

        let len = unsafe { GetWindowTextLengthW(hwnd) };
        if len <= 0 {
            return TRUE; // 无标题窗口(PotPlayer有若干隐藏辅助窗口),跳过
        }

        let mut buf = vec![0u16; (len + 1) as usize];
        let copied = unsafe { GetWindowTextW(hwnd, buf.as_mut_ptr(), buf.len() as i32) };
        if copied > 0 {
            let title = String::from_utf16_lossy(&buf[..copied as usize]);
            if title.ends_with(POTPLAYER_TITLE_SUFFIX) {
                out.push(title);
            }
        }
        TRUE
    }

    let mut out: Vec<String> = Vec::new();
    unsafe { EnumWindows(Some(cb), &mut out as *mut Vec<String> as isize) };
    out
}

#[cfg(not(windows))]
fn enum_potplayer_titles() -> Vec<String> {
    Vec::new()
}

/// 轮询PotPlayer的窗口标题,发现当前播放文件变化就通知前端补标记已看。
/// 标题形如"<文件名> - PotPlayer",去掉后缀就是文件名;再跟当前目标的启动目录拼成完整路径,
/// 校验文件真实存在才上报——这一步同时承担了三件事:确认标题里确实是文件名(用户改过
/// 标题格式的话会挡掉)、确认播的是这部番(切到别的番会挡掉)、确认播放器窗口已经真的
/// 加载好了(加载中的临时标题会挡掉)。所以不需要任何"先等窗口出现"的前置阶段。
/// 播放器关闭(窗口全部消失)后清空目标、结束循环。
async fn run_potplayer_title_watcher(app: AppHandle) {
    let mut misses: u32 = 0;

    loop {
        tokio::time::sleep(EXTERNAL_POLL).await;

        let (launch_dir, last_filename, backend) = {
            let guard = external_target().lock().unwrap();
            match guard.as_ref() {
                Some(t) => (t.launch_dir.clone(), t.last_filename.clone(), t.backend.clone()),
                None => break,
            }
        };

        let titles = enum_potplayer_titles();
        if titles.is_empty() {
            misses += 1;
            if misses >= EXTERNAL_MISS_LIMIT {
                *external_target().lock().unwrap() = None;
                break;
            }
            continue;
        }
        misses = 0;

        for title in titles {
            let filename = title
                .strip_suffix(POTPLAYER_TITLE_SUFFIX)
                .unwrap_or(&title)
                .trim()
                .to_string();
            if filename.is_empty() || filename == last_filename {
                continue;
            }

            let path = launch_dir.join(&filename);
            if !path.is_file() {
                continue;
            }

            {
                let mut guard = external_target().lock().unwrap();
                match guard.as_mut() {
                    // 期间用户又点了别的番的话,目标已经被换掉了,这条上报就作废
                    Some(t) if t.launch_dir == launch_dir => t.last_filename = filename,
                    _ => break,
                }
            }

            // 负载形状跟mpv那条事件保持一致,前端可以共用同一套处理逻辑;写库这一步
            // 已经在 report_episode_started 内部直接做了,不依赖前端是否还在监听。
            report_episode_started(&app, &backend, "external-episode-started", &path.to_string_lossy()).await;
            break;
        }
    }
}

/// 用内置mpv播放:把从当前集开始的剩余集数整季喂给mpv做播放列表,
/// 它自己负责连播;我们这边单独开一个具名管道监听mpv的start-file事件,
/// 每切到一集(不管是不是自动连播切过去的)就通知前端乐观标记已看,
/// 跟外置播放器"点击即标记"是同一套逻辑,只是把它延伸到自动连播的后续集数上。
/// --save-position-on-quit让mpv自己记住播放进度,退出/重新打开同一个文件时自动续播,
/// 跟PotPlayer的记忆播放位置体验一致。
#[tauri::command]
fn open_builtin_player(app: AppHandle, video_paths: Vec<String>) -> Result<String, String> {
    if video_paths.is_empty() {
        return Err("没有可播放的文件".into());
    }

    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis();
    let pipe_name = format!(r"\\.\pipe\hamstash-mpv-{}", ts);

    let mut args = vec![
        format!("--input-ipc-server={}", pipe_name),
        "--save-position-on-quit=yes".to_string(),
    ];
    args.extend(video_paths.clone());

    let sidecar = app
        .shell()
        .sidecar("mpv")
        .map_err(|e| format!("找不到mpv sidecar: {}", e))?
        .args(args);

    let (mut rx, _child) = sidecar.spawn().map_err(|e| format!("拉起mpv失败: {}", e))?;

    // 消费掉mpv自身stdout/stderr事件流,避免channel堆积;进度不靠这个,靠IPC管道。
    tauri::async_runtime::spawn(async move { while let Some(_event) = rx.recv().await {} });

    let app_for_ipc = app.clone();
    let pipe_for_ipc = pipe_name.clone();
    // 这次播放所属的后端快照随会话携带:之后客户端即便切到别的后端,这次的进度仍回原后端。
    let backend = current_backend();
    tauri::async_runtime::spawn(async move {
        run_mpv_ipc_listener(app_for_ipc, backend, pipe_for_ipc, video_paths).await;
    });

    Ok(pipe_name)
}

async fn run_mpv_ipc_listener(app: AppHandle, backend: Backend, pipe_name: String, video_paths: Vec<String>) {
    // mpv创建具名管道需要一点时间,重试连接(最多约10秒)。
    let mut client = None;
    for _ in 0..50 {
        match ClientOptions::new().open(&pipe_name) {
            Ok(c) => {
                client = Some(c);
                break;
            }
            Err(_) => tokio::time::sleep(Duration::from_millis(200)).await,
        }
    }
    let client = match client {
        Some(c) => c,
        None => {
            eprintln!("[mpv-ipc] 连接命名管道超时: {}", pipe_name);
            return;
        }
    };

    let (read_half, mut write_half) = io::split(client);
    let mut lines = BufReader::new(read_half).lines();

    // 先拿playlist的权威 id -> filename 对照,不假设mpv分配的playlist_entry_id顺序。
    let query = serde_json::json!({ "command": ["get_property", "playlist"] });
    if let Ok(mut payload) = serde_json::to_vec(&query) {
        payload.push(b'\n');
        let _ = write_half.write_all(&payload).await;
    }

    let mut id_to_path: HashMap<i64, String> = HashMap::new();

    loop {
        let line = match lines.next_line().await {
            Ok(Some(l)) => l,
            _ => break, // 管道关闭/mpv退出,监听任务结束
        };

        let parsed: serde_json::Value = match serde_json::from_str(&line) {
            Ok(v) => v,
            Err(_) => continue,
        };

        if let Some(playlist) = parsed.get("data").and_then(|d| d.as_array()) {
            for (idx, entry) in playlist.iter().enumerate() {
                let id = entry.get("id").and_then(|v| v.as_i64());
                let filename = entry.get("filename").and_then(|v| v.as_str());
                match (id, filename) {
                    (Some(id), Some(filename)) => {
                        id_to_path.insert(id, filename.to_string());
                    }
                    _ => {
                        // 兜底:响应里缺字段时,按顺序对应我们自己传入的路径列表
                        if let Some(p) = video_paths.get(idx) {
                            id_to_path.insert((idx + 1) as i64, p.clone());
                        }
                    }
                }
            }
            continue;
        }

        // 用start-file而不是end-file:目的是"切到这一集就乐观标记",不等播完,
        // 跟外置播放器点击即标记的语义保持一致。第一集的start-file大概率在我们
        // 连上管道之前就已经发生、会错过——没关系,那一集在前端点击的瞬间就已经标记过了,
        // 这里只负责补上自动连播切到的后续集数。
        if parsed.get("event").and_then(|v| v.as_str()) == Some("start-file") {
            let path = parsed
                .get("playlist_entry_id")
                .and_then(|v| v.as_i64())
                .and_then(|id| id_to_path.get(&id).cloned())
                .unwrap_or_default();

            if !path.is_empty() {
                report_episode_started(&app, &backend, "mpv-episode-started", &path).await;
            }
        }
    }
}

/// 关闭主窗口时是缩到托盘(true)还是真正退出(false)。
/// 初值true:前端还没加载完、没来得及把设置同步过来之前,也按默认行为缩到托盘。
/// 前端启动时和设置页保存后会调set_close_to_tray更新它。
struct CloseToTray(AtomicBool);

#[tauri::command]
fn set_close_to_tray(state: tauri::State<CloseToTray>, enabled: bool) {
    state.0.store(enabled, Ordering::Relaxed);
}

/// 把主窗口从最小化/隐藏(托盘)状态还原并置顶。
/// 单实例回调、托盘左键、托盘菜单「显示主界面」三处共用。
fn show_main_window(app: &AppHandle) {
    let Some(window) = app.get_webview_window("main") else {
        return;
    };
    let _ = window.unminimize();
    let _ = window.show();
    // Windows限制后台进程抢焦点,单独set_focus有时只会让任务栏图标闪烁;
    // 短暂置顶一下再取消,保证窗口真的浮到最前。
    let _ = window.set_always_on_top(true);
    let _ = window.set_focus();
    let _ = window.set_always_on_top(false);
}

/// 保存窗口位置/大小后退出。托盘菜单「退出」用。
fn quit_app(app: &AppHandle) {
    let _ = app.save_window_state(StateFlags::all());
    app.exit(0);
}

/// 右下角系统托盘:左键还原主窗口,右键菜单「显示主界面 / 退出」。
fn setup_tray(app: &tauri::App) -> tauri::Result<()> {
    let show = MenuItem::with_id(app, "show", "显示主界面", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show, &quit])?;

    let mut builder = TrayIconBuilder::with_id("main-tray")
        .tooltip("HamStash · 囤番鼠")
        .menu(&menu)
        // 左键直接还原窗口,菜单只在右键时弹出
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show" => show_main_window(app),
            "quit" => quit_app(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        // 单实例必须第一个注册:第二个进程一启动就交接给已有实例并立刻退出,
        // 不会先把后面的插件初始化一遍。已有实例这边负责把窗口还原到最前。
        .plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
            show_main_window(app);
        }))
        .plugin(tauri_plugin_http::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_fs::init())
        // 记住主窗口的位置/大小,关闭时自动保存、下次启动自动还原(只有一个"main"
        // 窗口,embed_bgm_webview嵌的是子Webview不是独立窗口,不需要额外过滤)。
        .plugin(tauri_plugin_window_state::Builder::default().build())
        // 应用内更新:updater负责查/下载/安装新版安装包,process提供安装后relaunch。
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_process::init())
        .manage(BgmEmbedState(tokio::sync::Mutex::new(None)))
        .manage(CloseToTray(AtomicBool::new(true)))
        .setup(|app| {
            setup_tray(app)?;
            #[cfg(windows)]
            setup_power_notifications(app.handle());
            Ok(())
        })
        .on_window_event(|window, event| {
            // 只拦主窗口的关闭;嵌进来的Bangumi页面是主窗口上的子Webview,跟着一起隐藏。
            if window.label() != "main" {
                return;
            }
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                let to_tray = window.state::<CloseToTray>().0.load(Ordering::Relaxed);
                if to_tray {
                    api.prevent_close();
                    // 隐藏前先存窗口状态:托盘常驻时用户可能直接关机,进程被系统结束时
                    // window-state插件来不及自己保存。
                    let _ = window.app_handle().save_window_state(StateFlags::all());
                    let _ = window.hide();
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            set_close_to_tray,
            open_external_player,
            open_builtin_player,
            embed_bgm_webview,
            resize_bgm_webview,
            close_bgm_webview,
            api_port,
            set_backend,
            read_lock_library_id,
            greet
        ])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}

#[cfg(windows)]
struct PowerNotifications {
    handle: usize,
    parameters: usize,
    context: usize,
}

#[cfg(windows)]
impl Drop for PowerNotifications {
    fn drop(&mut self) {
        unsafe {
            windows_sys::Win32::System::Power::PowerUnregisterSuspendResumeNotification(self.handle as isize);
            drop(Box::from_raw(self.parameters as *mut windows_sys::Win32::System::Power::DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS));
            drop(Box::from_raw(self.context as *mut AppHandle));
        }
    }
}

#[cfg(windows)]
fn setup_power_notifications(app: &AppHandle) {
    use windows_sys::Win32::System::Power::{PowerRegisterSuspendResumeNotification, DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS};
    use windows_sys::Win32::UI::WindowsAndMessaging::{DEVICE_NOTIFY_CALLBACK, PBT_APMRESUMEAUTOMATIC};

    unsafe extern "system" fn resumed(context: *const core::ffi::c_void, event: u32, _setting: *const core::ffi::c_void) -> u32 {
        if event == PBT_APMRESUMEAUTOMATIC && !context.is_null() {
            let app = unsafe { &*(context as *const AppHandle) };
            let _ = app.emit("system-resumed", ());
        }
        0
    }
    let context = Box::into_raw(Box::new(app.clone()));
    let parameters = Box::into_raw(Box::new(DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS {
        Callback: Some(resumed), Context: context.cast(),
    }));
    let mut handle = std::ptr::null_mut();
    let status = unsafe { PowerRegisterSuspendResumeNotification(DEVICE_NOTIFY_CALLBACK, parameters.cast(), &mut handle) };
    if status == 0 {
        app.manage(PowerNotifications { handle: handle as usize, parameters: parameters as usize, context: context as usize });
    } else {
        unsafe { drop(Box::from_raw(parameters)); drop(Box::from_raw(context)); }
        eprintln!("Power notification registration failed: {status}");
    }
}
