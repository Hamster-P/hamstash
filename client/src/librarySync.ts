import { API_BASE } from "./api";

export const LIBRARY_UPDATED = "library-updated";
export const LIBRARY_SCAN_STATE = "library-scan-state";
let active: Promise<void> | null = null;
let restartRequested = false;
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
    if (restart) restartRequested = true;
    return active;
  }
  setState(true);
  active = (async () => {
    let folders: string[] = [], delay = 2000;
    for (;;) {
      if (restartRequested) {
        restartRequested = false;
        folders = [];
        delay = 2000;
        setState(true);
      }
      try {
        const query = new URLSearchParams();
        folders.forEach((folder) => query.append("folder", folder));
        const res = await fetch(`${API_BASE}/library/scan${query.size ? `?${query}` : ""}`);
        const data = await res.json().catch(() => null);
        if (!res.ok) throw new Error(typeof data?.detail === "string" ? data.detail : `HTTP ${res.status}`);
        if (typeof data?.pending !== "boolean") throw new Error("对账接口版本不匹配，请更新服务端");
        notifyLibraryUpdated();
        if (restartRequested) {
          restartRequested = false;
          folders = [];
          delay = 2000;
          setState(true);
          continue;
        }
        if (!data?.pending) return;
        folders = data.retry_folders ?? [];
        setState(true, folders.length ? `还有 ${folders.length} 个目录待核对，稍后自动重试` : "正在整理文件，结束后自动继续对账");
      } catch (err) {
        setState(true, `${err instanceof Error ? err.message : "媒体库暂不可用"}；稍后自动重试`);
      }
      await new Promise((resolve) => setTimeout(resolve, delay));
      delay = Math.min(delay * 2, 30000);
    }
  })().finally(() => { active = null; setState(false); });
  return active;
}
