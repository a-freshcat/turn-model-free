# 12 渠道「添加账号」对照：our-free-model 插件 vs plugin_antigravity 网关

时间：2026-11-05
结论先行：**两边行为不一致，而且这是网关侧的缺失，不是设计。** 上一轮把它解释成
「只有 antigravity 走 OAuth，其余 12 家一律导入」是错的。

## 一、插件侧到底做了什么

`dsh-our-free-model` 的 `vendor/channel-pack/pack.js` 里，`account.create`
（line 62494）对 **13 家全部实现了真实登录**，每家一个分支：

| provider | 登录机制 | 实现位置 |
|---|---|---|
| buddy | `POST copilot.tencent.com/v2/plugin/auth/state` → 厂商登录页 → 轮询 token | `fetchAuthState` 45533 / `runBuddyLoginFlow` 45785 |
| workbuddy | 同上，换 endpoint/UA | 同 `fetchAuthState`，product 切换 |
| codearts | 本地回调服务器 + PKCE + DPoP → `codearts.huaweicloud.com/portal/authorize` | `startOAuthFlow` 1869 / `buildOAuthLoginUrl` 1796 |
| lobsterai | `startLobsteraiLoginFlow` 本地服务器 | 46231 |
| qoder / qodercn | `startQoderLoginFlow` 本地服务器 | 46909 |
| trae | `startTraeLoginFlow` 本地服务器 | 47559 |
| cline | `startClineLoginFlow`（WorkOS OAuth） | 48388 |
| loomy | `startLoomyWechatLoginFlow` 微信扫码 | 49135 |
| raccoon | `startRaccoonLoginFlow` 本地登录页 + 二维码 | 50746 |
| minimax | 设备码 + PKCE | `startMinimaxDeviceAuthorization` 67137 |
| zcode | `POST zcode.z.ai/api/v1/oauth/cli/init` → `authorize_url` | `startZcodeLogin` 53546 |
| antigravity(gemini) | `startGeminiOAuthFlow` Google OAuth | 68642 |

关键点：**每家返回给前端的 `loginUrl` 都是真实厂商登录地址**，浏览器打开后
用户登录，插件在后台轮询拿到凭据。前端那份 `startLogin`（client.js 4466）
拿到 URL 就 `window.open`，然后 `login.poll` 等结果。

## 二、网关侧现在做了什么

`web_api.py` 的 `account.create`：

```python
if provider == "antigravity":
    return await self.ag.begin(base)
...
return {"accountId": id_, "loginUrl": base + "/connect?request=" + id_}
```

只有 antigravity 走真 OAuth；其余 12 家**统一返回本地 `/connect` 导入页**。

## 三、实测证据（不是读代码）

同一时刻分别请求两边的登录入口结果：

**插件侧（直连厂商接口，2026-11-05 实测）**

```
CodeBuddy   POST copilot.tencent.com/v2/plugin/auth/state?platform=ide
            → 200 {"state":"a7ac9887-...","authUrl":"https://copilot.tencent.com/login?platform=ide&state=..."}

WorkBuddy   POST www.workbuddy.ai/v2/plugin/auth/state?platform=workbuddy-ai
            → 200 {"state":"ea82b993-...","authUrl":"https://www.workbuddy.ai/login?platform=workbuddy-ai&state=..."}

ZCode       POST zcode.z.ai/api/v1/oauth/cli/init
            Bearer = 64 位 hex 随机串（**不是用户凭据**，pack.js 53540）
            → 200 {"flow_id":"ed9f2feb...","authorize_url":"https://bigmodel.cn/login?appId=zcode&..."}
            provider=zai 时 → "https://chat.z.ai/api/oauth/authorize?client_id=client_P8X5CMWmlaRO9gyO-..."

MiniMax     POST account.minimax.cn/oauth2/device/code
            → 200 {"user_code":"HXFQ-EXUG","verification_uri":"https://account.minimax.cn/oauth-authorize",...}

CodeArts    GET codearts.huaweicloud.com/portal/authorize?... → 200
Qoder       GET qoder.com                                     → 200
Raccoon     GET xiaohuanxiong.com                             → 200
LobsterAI   GET lobsterai.youdao.com                          → 200
Loomy       GET account.xfinfr.com                            → 401（需参数，端点存活）
```

**网关侧（同一时刻）**

```
codearts     http://127.0.0.1:8126/connect?request=pyNHyNY2...
buddy        http://127.0.0.1:8126/connect?request=v9yJBlyo...
workbuddy    http://127.0.0.1:8126/connect?request=z5qr5xYS...
lobsterai    http://127.0.0.1:8126/connect?request=d7XQqequ...
qoder        http://127.0.0.1:8126/connect?request=59eORcxo...
qodercn      http://127.0.0.1:8126/connect?request=zDUD16Kc...
trae         http://127.0.0.1:8126/connect?request=-pz1dbHJ...
cline        http://127.0.0.1:8126/connect?request=G9Zt8ukG...
loomy        http://127.0.0.1:8126/connect?request=kVOOUojJ...
raccoon      http://127.0.0.1:8126/connect?request=t_DQrCBz...
minimax      http://127.0.0.1:8126/connect?request=wJyk2A6h...
zcode        http://127.0.0.1:8126/connect?request=8VuYH1Jf...
antigravity  https://accounts.google.com/o/oauth2/v2/auth?...  ← 只有这个是真的
```

12 比 1。差异是确凿的。

## 四、顺带发现的两个真实缺陷

### 1. MiniMax 直连超时，必须走代理

```
proxy=None            → ConnectTimeout: handshake operation timed out
proxy=127.0.0.1:7890  → 200 {"user_code":"HXFQ-EXUG",...}
```

`account.minimax.cn` 从当前网络直连握手超时。因为网关的
`trust_env=False`，**它不会自动借用 FlClash 的系统代理**。所以即使补上
MiniMax 登录，也必须显式配 `proxy`，否则必然失败。

### 2. Cline 的 WorkOS 端点同样直连失败

```
api.cline.bot  →  ConnectError: SSL UNEXPECTED_EOF_WHILE_READING
```

同类问题。补实现时要一并走代理。

## 五、补齐的代价（按难度排序）

| 渠道 | 机制 | 网关侧工作量 | 障碍 |
|---|---|---|---|
| buddy / workbuddy | 纯 HTTP：auth/state → 轮询 token | **小**，约 80 行 | 无 |
| zcode | 纯 HTTP：cli/init → 轮询 → 换 token | **小**，约 100 行 | 无 |
| minimax | 纯 HTTP：device/code → 轮询 token | **小**，约 100 行 | **必须配代理** |
| antigravity | 已有 | 完成 | 无 |
| cline | WorkOS OAuth（需浏览器回调） | 中 | 直连失败 |
| codearts | PKCE + DPoP + 本地回调服务器 | 中 | 需 DPoP 密钥生成 |
| lobsterai / qoder / qodercn / trae / raccoon | 各自本地登录页 + 轮询 | 中～大 | 每家一套 HTML 页 + 路由 |
| loomy | 微信扫码 + 短信备用 | 大 | 需渲染二维码、绑定流程 |

前三家（buddy / workbuddy / zcode）是**纯 HTTP 轮询**，没有本地回调服务器、
没有二维码渲染，是性价比最高的起点。

## 六、当前状态

- 网关的 12 家仍是「导入已有兼容上游配置」，不是真实厂商登录。
- 上一轮说的「只有 antigravity 走 OAuth 是设计」**不成立**，属误判。
- 已写入 `web_api.py` 的 `channel_capabilities()` 仍然正确（它描述的是
  「当前实现了什么」，不是「应该实现什么」），但 `claim`/`checkin` 的
  `False` 与本文件讨论的登录问题无关，两者不冲突。
