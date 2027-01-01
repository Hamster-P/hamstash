// 连接档:客户端可连不同后端(本机 Windows 服务 / 远程 NAS Docker)。
// 一个连接档 = { 后端地址, 共享密钥, 本机播放前缀 }。库/行为配置仍归后端,连上后由
// useLibrarySettings 从 /settings 拉取;这里只存"怎么够到这个后端与它的文件"。
import { invoke, isTauri } from "@tauri-apps/api/core";

export interface ConnectionProfile {
  id: string;
  name: string;
  baseUrl: string;      // "" = 本机(走 Tauri api_port 默认端口)
  key: string;          // 共享密钥;"" = 不带(本地不启用鉴权时)
  localPrefix: string;  // 本机播放前缀(SMB 盘符/UNC);"" = 回退后端 library_root(同机)
}

const LIST_KEY = "hamstash.connections";
const ACTIVE_KEY = "hamstash.activeConnectionId";
const LOCAL_ID = "local";

function defaultLocal(): ConnectionProfile {
  return { id: LOCAL_ID, name: "本机", baseUrl: "", key: "", localPrefix: "" };
}

function normalize(p: Partial<ConnectionProfile> | null | undefined): ConnectionProfile {
  const gen = (): string => {
    try { return crypto.randomUUID(); } catch { return `conn-${Date.now()}-${Math.random().toString(16).slice(2)}`; }
  };
  return {
    id: String(p?.id ?? gen()),
    name: String(p?.name ?? "未命名"),
    baseUrl: String(p?.baseUrl ?? "").trim(),
    key: String(p?.key ?? ""),
    localPrefix: String(p?.localPrefix ?? "").trim(),
  };
}

export function listConnections(): ConnectionProfile[] {
  try {
    const raw = localStorage.getItem(LIST_KEY);
    if (raw) {
      const arr = JSON.parse(raw);
      if (Array.isArray(arr) && arr.length) return arr.map(normalize);
    }
  } catch {
    // 落坏了就回退默认,不让它卡住启动
  }
  return [defaultLocal()];
}

export function saveConnections(list: ConnectionProfile[]): void {
  localStorage.setItem(LIST_KEY, JSON.stringify(list.length ? list : [defaultLocal()]));
}

export function getActiveId(): string {
  return localStorage.getItem(ACTIVE_KEY) || (listConnections()[0]?.id ?? LOCAL_ID);
}

export function setActiveId(id: string): void {
  localStorage.setItem(ACTIVE_KEY, id);
}

export function getActive(): ConnectionProfile {
  const list = listConnections();
  const id = getActiveId();
  return list.find((c) => c.id === id) ?? list[0] ?? defaultLocal();
}

export function upsertConnection(p: ConnectionProfile): void {
  const list = listConnections();
  const i = list.findIndex((c) => c.id === p.id);
  if (i >= 0) list[i] = p;
  else list.push(p);
  saveConnections(list);
}

export function removeConnection(id: string): void {
  const list = listConnections().filter((c) => c.id !== id);
  saveConnections(list);
  if (getActiveId() === id) setActiveId((list[0] ?? defaultLocal()).id);
}

// ---- 运行时状态(供播放前缀/播放阻止读取) ----
let _activePrefix = "";
export function activeLocalPrefix(): string {
  return _activePrefix;
}
export function setActiveLocalPrefix(p: string): void {
  _activePrefix = (p || "").trim();
}

let _playbackAllowed = true;
export function isPlaybackAllowed(): boolean {
  return _playbackAllowed;
}
export function setPlaybackAllowed(v: boolean): void {
  _playbackAllowed = v;
}

// ---- 握手:连上后端后识别身份/占用,并校验本机前缀一致性 ----
export interface Identity {
  library_id: string | null;
  monitored_path: string | null;
  mode: string;        // normal / readonly
  reason: string;
  occupant: { instance_id?: string; host?: string; version?: string; heartbeat_ts?: number } | null;
  version: string;
}

/** 读 <localPrefix>/.hamstash_lock.json 的 library_id,与后端 /identity 的比对——
 *  判据是"看到的是不是同一个库",不是比路径字符串。前缀留空(同机)直接通过。 */
export async function verifyPrefix(
  localPrefix: string,
  expectedLibraryId: string | null,
): Promise<{ ok: boolean; reason: string }> {
  const prefix = (localPrefix || "").trim();
  if (!prefix) return { ok: true, reason: "no-prefix" }; // 同机/未配前缀,不校验
  if (!isTauri()) return { ok: true, reason: "not-tauri" };
  if (!expectedLibraryId) return { ok: false, reason: "no-library-id" };
  // 路径拼接与读文件都交给 Rust 命令 read_lock_library_id(走 std::fs,任意盘符/UNC 都能读,
  // 不受 fs 插件 scope 限制);读不到/解析不出返回 null,按"不一致"处理。
  try {
    const libId = await invoke<string | null>("read_lock_library_id", { prefix });
    if (!libId) return { ok: false, reason: "unreadable" };
    const ok = libId === expectedLibraryId;
    return { ok, reason: ok ? "match" : "mismatch" };
  } catch {
    return { ok: false, reason: "unreadable" };
  }
}
