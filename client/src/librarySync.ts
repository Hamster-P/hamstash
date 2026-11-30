import { API_BASE } from "./api";

export const LIBRARY_UPDATED = "library-updated";
export const LIBRARY_SCAN_STATE = "library-scan-state";
// 目录连续这么多次毫无进展、或服务端连续出错这么多次，就停止自动重试(按退避间隔约两分半)。
const MAX_RETRIES = 8;
// uvicorn(h11) 对过长的请求头会返回 400，超过这个长度就改为全量对账。
const MAX_QUERY_LENGTH = 8000;
let active: Promise<void> | null = null;
let restartRequested = false;
let wake: (() => void) | null = null;
let state = { running: false, message: "" };

export function libraryScanState() { return state; }
function setState(running: boolean, message = "") {
  state = { running, message };
  window.dispatchEvent(new Event(LIBRARY_SCAN_STATE));
}
export function notifyLibraryUpdated() { window.dispatchEvent(new Event(LIBRARY_UPDATED)); }

export function requestLibraryScan(restart = false): Promise<void> {
  if (active) {
    // 唤醒时旧扫描可能跨过休眠，完成后再补一次新的全量对账；重复恢复合并。
    if (restart) {
      restartRequested = true;
      wake?.(); // 正在等下一次重试时立即开始，不让手动刷新干等。
    }
    return active;
  }
  setState(true);
  let finalMessage = "";
  active = (async () => {
    let folders: string[] = [], delay = 2000;
    let stalled = 0, remaining = Infinity, serverErrors = 0;
    const reset = () => {
      restartRequested = false;
      folders = [];
      delay = 2000;
      stalled = 0;
      remaining = Infinity;
      serverErrors = 0;
      setState(true);
    };
    for (;;) {
      if (restartRequested) reset();
      // offline: 断网或媒体库暂不可用，一直等恢复；server: 重试有限次数；fatal: 重试也不会好。
      let failure: "offline" | "server" | "fatal" = "offline";
      try {
        const query = new URLSearchParams();
        folders.forEach((folder) => query.append("folder", folder));
        const search = query.toString();
        const suffix = search && search.length <= MAX_QUERY_LENGTH ? `?${search}` : "";
        const res = await fetch(`${API_BASE}/library/scan${suffix}`);
        // 成功响应读到一半断开按断网处理；内容不是 JSON 则说明接口对不上。
        const data = await res.json().catch((err) => {
          if (res.ok && err?.name !== "SyntaxError") throw err;
          return null;
        });
        if (!res.ok) {
          if (res.status !== 503) failure = res.status >= 500 ? "server" : "fatal";
          throw new Error(typeof data?.detail === "string" ? data.detail : `HTTP ${res.status}`);
        }
        if (typeof data?.pending !== "boolean") {
          failure = "fatal";
          throw new Error("对账接口版本不匹配，请更新服务端");
        }
        serverErrors = 0;
        notifyLibraryUpdated();
        if (restartRequested) {
          reset();
          continue;
        }
        if (!data.pending) return;
        folders = data.retry_folders ?? [];
        // 整理文件造成的等待一直重试；只有目录本身读不了才累计次数。
        if (!data.busy) {
          stalled = folders.length < remaining ? 0 : stalled + 1;
          remaining = folders.length;
          if (stalled >= MAX_RETRIES) {
            finalMessage = `有 ${folders.length} 个目录一直无法核对，已停止自动重试；请检查权限或网络后点击「刷新 & 扫盘」`;
            return;
          }
        }
        setState(true, !data.busy && folders.length ? `还有 ${folders.length} 个目录待核对，稍后自动重试` : "正在整理文件，结束后自动继续对账");
      } catch (err) {
        const reason = err instanceof Error ? err.message : "媒体库暂不可用";
        if (failure === "server") serverErrors++;
        // 请求途中用户点了刷新时不停止，下一轮重新开始。
        if (!restartRequested && (failure === "fatal" || serverErrors > MAX_RETRIES)) {
          finalMessage = `对账失败：${reason}；已停止自动重试，处理后请点击「刷新 & 扫盘」`;
          return;
        }
        setState(true, `${reason}；稍后自动重试`);
      }
      if (!restartRequested) {
        await new Promise<void>((resolve) => {
          const timer = setTimeout(resolve, delay);
          wake = () => { clearTimeout(timer); resolve(); };
        });
        wake = null;
      }
      delay = Math.min(delay * 2, 30000);
    }
  })().finally(() => { active = null; setState(false, finalMessage); });
  return active;
}
