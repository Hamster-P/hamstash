import { useEffect, useState } from "react";
import { invoke, isTauri } from "@tauri-apps/api/core";
import {
  type ConnectionProfile,
  getActive,
  getActiveId,
  listConnections,
  removeConnection,
  setActiveId,
  upsertConnection,
} from "../../connection";
import { runHandshake, type HandshakeResult } from "../../api";

// 连接管理:维护「连接档」(后端地址 + 共享密钥 + 本机播放前缀),切换服务端 = 换档并整页
// 重载(重载后 main.tsx 会按新激活档重新初始化,进行中的播放仍上报回原后端)。
// 库/行为配置仍归后端,连上后由设置页从 /settings 拉取。

function blankProfile(): ConnectionProfile {
  let id = "conn";
  try { id = crypto.randomUUID(); } catch { id = `conn-${Date.now()}`; }
  return { id, name: "", baseUrl: "", key: "", localPrefix: "" };
}

/** 测试目标后端地址:连接档地址留空=本机,解析成 Tauri 暴露的真实端口(不能用相对
 *  路径,那会打到前端自己返回 index.html)。 */
async function resolveBase(p: ConnectionProfile): Promise<string> {
  const b = p.baseUrl.trim().replace(/\/+$/, "");
  if (b) return b;
  if (isTauri()) {
    try {
      const port = await invoke<number>("api_port");
      if (typeof port === "number" && port > 0) return `http://127.0.0.1:${port}`;
    } catch {
      // 拿不到端口就用兜底
    }
  }
  return "http://127.0.0.1:17420";
}

async function testProfile(p: ConnectionProfile): Promise<{ ok: boolean; message: string }> {
  const base = await resolveBase(p);
  try {
    const res = await fetch(`${base}/identity`, { headers: p.key ? { "X-Api-Key": p.key } : undefined });
    if (!res.ok) return { ok: false, message: `连接失败：HTTP ${res.status}` };
    const id = (await res.json()) as {
      library_id: string | null; mode: string; monitored_path?: string | null; occupant?: { host?: string } | null;
    };
    const prefix = p.localPrefix.trim();
    const backendIsLinux = !!id.monitored_path && id.monitored_path.startsWith("/");
    const modeNote = id.mode === "readonly"
      ? `（只读：被 ${id.occupant?.host ?? "其他实例"} 占用）`
      : "（正常）";
    // 后端是 Linux 路径但没填本机前缀:本机播不了,直接判失败提示。
    if (backendIsLinux && !prefix) {
      return { ok: false, message: `连接成功 ${modeNote}，但该后端是 Linux 路径，必须填写本机播放前缀（否则无法播放）` };
    }
    let prefixNote = "";
    if (prefix && isTauri()) {
      try {
        // 走 Rust 原生读锁文件(任意盘符/UNC 都能读,不受 fs 插件授权范围限制)。
        const libId = await invoke<string | null>("read_lock_library_id", { prefix });
        prefixNote = libId
          ? (libId === id.library_id ? "，本机前缀校验通过" : "，但本机前缀指向的是另一个库（播放会被阻止）")
          : "，但读不到本机前缀下的库标识（检查盘符/共享是否已映射）";
      } catch {
        prefixNote = "，但读不到本机前缀下的库标识（检查盘符/共享是否已映射）";
      }
    }
    return { ok: id.mode !== "readonly", message: `连接成功 ${modeNote}${prefixNote}` };
  } catch (e) {
    return { ok: false, message: `连接失败：${e instanceof Error ? e.message : String(e)}` };
  }
}

export default function ConnectionManager() {
  const [list, setList] = useState<ConnectionProfile[]>(() => listConnections());
  const [activeId] = useState<string>(() => getActiveId());
  const [editing, setEditing] = useState<ConnectionProfile | null>(null);
  const [status, setStatus] = useState<HandshakeResult | null>(null);
  const [test, setTest] = useState<Record<string, { ok: boolean; message: string }>>({});
  // 正在编辑的这个后端是否启用了鉴权(探测 /auth/status 得到)。null=未知/够不到后端。
  // 据此决定「共享密钥」框显不显示、要不要强制填写——后端没设 API_KEY 就直接隐藏,不给用户增加理解负担。
  const [authRequired, setAuthRequired] = useState<boolean | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    // 当前激活档的握手状态(只读/前缀),给用户一个即时反馈。
    void runHandshake().then(setStatus);
  }, []);

  // 编辑时探测目标后端是否需要密钥(防抖):/auth/status 是公开端点,不带密钥也能访问。
  useEffect(() => {
    if (!editing) {
      setAuthRequired(null);
      return;
    }
    let cancelled = false;
    const handle = setTimeout(async () => {
      try {
        const base = await resolveBase(editing);
        const res = await fetch(`${base}/auth/status`);
        const data = (await res.json()) as { auth_required?: boolean };
        if (!cancelled) setAuthRequired(data.auth_required === true);
      } catch {
        if (!cancelled) setAuthRequired(null); // 够不到后端=未知,先隐藏
      }
    }, 400);
    return () => {
      cancelled = true;
      clearTimeout(handle);
    };
  }, [editing?.baseUrl, editing?.id]);

  const refresh = () => setList(listConnections());

  const onSwitch = (id: string) => {
    if (id === activeId) return;
    if (!confirm("切换到该服务端？将重新加载界面。进行中的播放会继续记在原服务端。")) return;
    setActiveId(id);
    location.reload();
  };

  const onSave = () => {
    if (!editing) return;
    // 后端启用了鉴权却没填密钥:拦下,强制必填(留空连不上)。
    if (authRequired === true && !editing.key.trim()) {
      setSaveError("该后端启用了鉴权，必须填写共享密钥");
      return;
    }
    setSaveError(null);
    const isLocal = !editing.baseUrl.trim();
    const name = editing.name.trim() || (isLocal ? "本机" : editing.baseUrl.trim());
    // 本地后端:前缀对它无意义且已隐藏,清掉可能残留的旧值,免得 handshake 拿它做无谓的前缀校验。
    upsertConnection({ ...editing, name, localPrefix: isLocal ? "" : editing.localPrefix });
    setEditing(null);
    setAuthRequired(null);
    refresh();
  };

  const onDelete = (id: string) => {
    if (!confirm("删除该连接档？")) return;
    removeConnection(id);
    refresh();
  };

  const active = getActive();

  return (
    <div className="mb-6 rounded-md border border-border bg-surface p-4">
      <div className="mb-1 text-sm">连接的服务端</div>
      <div className="mb-3 text-xs text-muted-foreground">
        当前：{active.name}
        {active.baseUrl ? `（${active.baseUrl}）` : "（本机）"}
        {status?.identity ? (
          status.identity.mode === "readonly" ? (
            <span className="text-red-500">
              {" "}· 只读：被 {status.identity.occupant?.host ?? "其他实例"} 占用
            </span>
          ) : status.prefixOk ? (
            <span className="text-green-600"> · 正常</span>
          ) : status.prefixReason === "linux-needs-prefix" ? (
            <span className="text-red-500"> · 该后端是 Linux 路径，必须填写本机播放前缀（已阻止播放）</span>
          ) : status.prefixReason === "unreadable" ? (
            <span className="text-red-500"> · 读不到本机前缀下的库标识：检查共享/盘符是否已映射、该目录下是否有 .hamstash_lock.json（已阻止播放）</span>
          ) : status.prefixReason === "no-library-id" ? (
            <span className="text-red-500"> · 后端未返回库标识，可能处于只读/未占用（检查 NAS 库目录写入权限）（已阻止播放）</span>
          ) : (
            <span className="text-red-500"> · 本机前缀指向的是另一个库（已阻止播放）</span>
          )
        ) : status?.error ? (
          <span className="text-amber-500"> · 未连上（{status.error}）</span>
        ) : null}
      </div>

      <div className="space-y-2">
        {list.map((c) => (
          <div key={c.id} className="flex items-center gap-2 rounded border border-border px-3 py-2 text-sm">
            <div className="min-w-0 flex-1">
              <div className="truncate">
                {c.name || "未命名"}
                {c.id === activeId && <span className="ml-2 text-xs text-green-600">● 使用中</span>}
              </div>
              <div className="truncate text-xs text-muted-foreground">
                {c.baseUrl || "本机（127.0.0.1）"}
                {c.localPrefix ? ` · 播放前缀 ${c.localPrefix}` : ""}
              </div>
              {test[c.id] && (
                <div className={`text-xs ${test[c.id].ok ? "text-green-600" : "text-red-500"}`}>{test[c.id].message}</div>
              )}
            </div>
            <button className="rounded border border-border px-2 py-1 text-xs"
              onClick={() => { void testProfile(c).then((r) => setTest((t) => ({ ...t, [c.id]: r }))); }}>
              测试
            </button>
            {c.id !== activeId && (
              <button className="rounded border border-border px-2 py-1 text-xs" onClick={() => onSwitch(c.id)}>
                切换
              </button>
            )}
            <button
              className="rounded border border-border px-2 py-1 text-xs disabled:opacity-40 disabled:cursor-not-allowed"
              disabled={editing?.id === c.id}
              onClick={() => setEditing({ ...c })}
            >
              编辑
            </button>
            {c.id !== activeId && (
              <button className="rounded border border-border px-2 py-1 text-xs text-red-500" onClick={() => onDelete(c.id)}>
                删除
              </button>
            )}
          </div>
        ))}
      </div>

      <button
        className="mt-3 rounded border border-border px-3 py-1 text-sm"
        onClick={() => setEditing(blankProfile())}
      >
        + 新增连接
      </button>

      {editing && (
        <div className="mt-3 space-y-2 rounded border border-border p-3">
          <label className="block text-xs">名称
            <input className="mt-1 w-full rounded border border-border bg-background px-2 py-1 text-sm"
              value={editing.name} onChange={(e) => setEditing({ ...editing, name: e.target.value })}
              placeholder="例如 NAS 新番" />
          </label>
          <label className="block text-xs">后端地址（留空=本机）
            <input className="mt-1 w-full rounded border border-border bg-background px-2 py-1 text-sm font-mono"
              value={editing.baseUrl} onChange={(e) => setEditing({ ...editing, baseUrl: e.target.value })}
              placeholder="http://192.168.1.10:17420" />
          </label>
          {/* 密钥框只在后端确实启用了鉴权时才出现(探测 /auth/status);没启用就隐藏,
              不给用户增加「这是什么、要不要填」的理解负担。 */}
          {authRequired === true && (
            <label className="block text-xs">共享密钥（必填）
              <input className="mt-1 w-full rounded border border-border bg-background px-2 py-1 text-sm font-mono"
                value={editing.key} onChange={(e) => setEditing({ ...editing, key: e.target.value })}
                placeholder="填后端 API_KEY 的值" />
              <span className="mt-1 block text-[11px] leading-snug text-muted-foreground">
                该后端启用了鉴权，必须填写与后端 <span className="font-mono">API_KEY</span> 相同的值，否则连不上。
              </span>
            </label>
          )}
          {/* 「本机播放前缀」只对远程后端有意义——本地后端(地址留空)库就在本机能直接打开,
              前缀永远留空即可,故对本地直接隐藏,不给用户增加理解负担。 */}
          {editing.baseUrl.trim() !== "" && (
            <label className="block text-xs">本机播放前缀
              <input className="mt-1 w-full rounded border border-border bg-background px-2 py-1 text-sm font-mono"
                value={editing.localPrefix} onChange={(e) => setEditing({ ...editing, localPrefix: e.target.value })}
                placeholder="例如 \\\\nas\\anime" />
              <span className="mt-1 block text-[11px] leading-snug text-muted-foreground">
                填本机能打开、且与后端媒体库根目录指向同一个文件夹的路径，
                推荐用 UNC（如 <span className="font-mono">\\nas\anime</span>）而不是映射盘符——盘符按会话走，有时不在。
              </span>
            </label>
          )}
          {saveError && <div className="text-xs text-red-500">{saveError}</div>}
          <div className="flex gap-2">
            <button className="rounded border border-border px-3 py-1 text-sm" onClick={onSave}>保存</button>
            <button className="rounded border border-border px-3 py-1 text-sm" onClick={() => { setEditing(null); setSaveError(null); }}>取消</button>
          </div>
        </div>
      )}
    </div>
  );
}
