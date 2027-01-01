import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { initApiBase, installApiFetchInterceptor, runHandshake } from "./api";

// 先装全局 fetch 拦截器(给打向后端的请求注入共享密钥),必须在任何 fetch 之前。
installApiFetchInterceptor();

// 渲染前先按当前连接档解析后端地址/密钥/本机前缀(见 api.ts + connection.ts):所有页面的
// API_BASE 都从那个模块读,这一步做完之后它们拿到的才是当前连接档的真实值。
initApiBase().finally(() => {
  // 后台做一次握手(拉 /identity + 校验本机前缀),不阻塞首屏;结果用于决定是否允许播放。
  void runHandshake();
  ReactDOM.createRoot(document.getElementById("root") as HTMLElement).render(
    <React.StrictMode>
      <App />
    </React.StrictMode>,
  );
});
