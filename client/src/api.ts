import { invoke, isTauri } from "@tauri-apps/api/core";
import {
  getActive,
  setActiveLocalPrefix,
  setPlaybackAllowed,
  verifyPrefix,
  type Identity,
} from "./connection";

// 后端服务地址。端口默认 17420(避开 qBittorrent WebUI 默认的 8080)。
//
// 这是个 let 导出:applyConnection()/initApiBase() 在 React 渲染前把它改成当前连接档的
// 真实值,ESM live binding 保证所有 import 方之后读到的都是更新后的值。切换连接档通过
// 整页 reload 重新初始化(见 ConnectionManager),所以这里不做运行中途的热替换协调。
export let API_BASE = "http://127.0.0.1:17420";

// 当前连接档的共享密钥,由 fetch 拦截器注入到打向 API_BASE 的请求头。
let activeKey = "";
export function getActiveKey(): string {
  return activeKey;
}

function stripTrailingSlash(u: string): string {
  return u.replace(/\/+$/, "");
}

/** 应用一个连接档:设置 API_BASE / 密钥 / 本机前缀,并把地址+密钥+前缀下发给 Rust 侧
 *  (播放上报要用它们)。baseUrl 留空=本机,解析成 Tauri 暴露的实际端口。 */
export async function applyConnection(baseUrl: string, key: string, localPrefix: string): Promise<void> {
  const trimmed = stripTrailingSlash((baseUrl || "").trim());
  if (trimmed) {
    API_BASE = trimmed;
  } else if (isTauri()) {
    try {
      const port = await invoke<number>("api_port");
      if (typeof port === "number" && port > 0) API_BASE = `http://127.0.0.1:${port}`;
    } catch {
      // 拿不到就用兜底端口,不阻断启动
    }
  }
  activeKey = key || "";
  const prefix = (localPrefix || "").trim();
  setActiveLocalPrefix(prefix);
  if (isTauri()) {
    try {
      await invoke("set_backend", { baseUrl: trimmed, key: activeKey, prefix });
    } catch {
      // Rust 侧下发失败不阻断:播放上报会降级,但页面功能不受影响
    }
  }
}

/** 启动时按当前激活的连接档初始化。 */
export async function initApiBase(): Promise<void> {
  const active = getActive();
  await applyConnection(active.baseUrl, active.key, active.localPrefix);
}

let interceptorInstalled = false;
/** 安装一次全局 fetch 拦截:对打到 API_BASE 的请求自动带上 X-Api-Key。这样 80 处散落的
 *  fetch 不用逐个改。封面图走 <img>(后端已放行 /media/*),不经过 fetch,不受影响。 */
export function installApiFetchInterceptor(): void {
  if (interceptorInstalled || typeof window === "undefined" || !window.fetch) return;
  interceptorInstalled = true;
  const orig = window.fetch.bind(window);
  window.fetch = (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    try {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.toString()
            : input instanceof Request
              ? input.url
              : String(input);
      if (activeKey && API_BASE && url.startsWith(API_BASE)) {
        const headers = new Headers(
          init?.headers ?? (input instanceof Request ? input.headers : undefined),
        );
        if (!headers.has("X-Api-Key")) headers.set("X-Api-Key", activeKey);
        return orig(input as RequestInfo | URL, { ...(init ?? {}), headers });
      }
    } catch {
      // 任何异常都退回原始 fetch,绝不因为注入逻辑把请求搞挂
    }
    return orig(input as RequestInfo | URL, init);
  };
}

/** 连上后端后拉取它的身份与占用模式(握手第一步)。 */
export async function fetchIdentity(): Promise<Identity> {
  const res = await fetch(`${API_BASE}/identity`);
  if (!res.ok) throw new Error(`identity HTTP ${res.status}`);
  return (await res.json()) as Identity;
}

export interface HandshakeResult {
  identity: Identity | null;
  prefixOk: boolean;
  prefixReason: string;
  error?: string;
}

/** 连接握手:拉 /identity + 校验本机前缀一致性,据此决定是否允许播放。
 *  连不上/未授权时保守允许(同机/本地常见),真正的前缀不一致只在拿到 identity 后判定。 */
export async function runHandshake(): Promise<HandshakeResult> {
  const active = getActive();
  try {
    const identity = await fetchIdentity();
    // 后端库是 Linux 路径(如 /anime,典型是 NAS Docker)时,本机(Windows)打不开该路径,
    // 必须填「本机播放前缀」把它映射成本机能访问的 UNC/盘符;没填直接阻止播放并提示。
    const backendIsLinux = !!identity.monitored_path && identity.monitored_path.startsWith("/");
    if (backendIsLinux && !active.localPrefix.trim()) {
      setPlaybackAllowed(false);
      return { identity, prefixOk: false, prefixReason: "linux-needs-prefix" };
    }
    const { ok, reason } = await verifyPrefix(active.localPrefix, identity.library_id);
    setPlaybackAllowed(ok);
    return { identity, prefixOk: ok, prefixReason: reason };
  } catch (e) {
    setPlaybackAllowed(true);
    return {
      identity: null,
      prefixOk: true,
      prefixReason: "handshake-failed",
      error: e instanceof Error ? e.message : String(e),
    };
  }
}
