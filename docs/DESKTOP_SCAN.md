# 扫描本机已登录的 Trae 账号原理

看板「账号」页的**扫描本机凭证**（以及「添加账号」里的**扫描本机已登录凭证**）只读读取本机 Trae 桌面 App / CLI 已经保存的登录态，逐条脱敏展示后由你确认导入。整个过程不联网、不写盘、不调用上游接口，也不会修改桌面客户端的登录状态。

## 1. 凭证位置

桌面 App 的登录态保存在 `User/globalStorage/storage.json`，按平台和版本区分：

| 平台 | 国际版 Trae | 国内版 Trae CN |
|---|---|---|
| Windows | `%APPDATA%\Trae\User\globalStorage\storage.json` | `%APPDATA%\Trae CN\User\globalStorage\storage.json` |
| macOS | `~/Library/Application Support/Trae/User/globalStorage/storage.json` | `~/Library/Application Support/Trae CN/User/globalStorage/storage.json` |
| Linux | `$XDG_CONFIG_HOME/Trae/User/globalStorage/storage.json` | `$XDG_CONFIG_HOME/Trae CN/User/globalStorage/storage.json` |

CLI 兜底：`~/.trae/trae-jwt-token`（国际版）与 `~/.trae-cn/trae-jwt-token`（国内版），这是 7 天有效期的临时 token，仅 IDE 数据面可用。

环境变量可覆盖扫描位置：`TRAE_APPDATA`、`TRAE_DESKTOP_DIRS`、`TRAE_USER_HOME`。候选位置即使文件不存在也会显示一行「未登录或未安装该版本客户端」。

## 2. 读取流程

看板点击后实际调用链是：

```
scanDesktop()  →  POST /accounts/import/desktop {}
                →  trae_accounts.scan_desktop_credentials()
                →  trae_client.desktop_storage_candidates() + temp_token_candidates()
                →  trae_client.import_desktop_accounts(path=...)
```

`trae_client.py` 里的 `desktop_storage_candidates()` 负责定位上述双区 `storage.json`，`import_desktop_accounts()` 负责解析文件内容；`trae_accounts.py` 的 `scan_desktop_credentials()` 负责把结果规整成看板展示用的脱敏行。

## 3. 登录态是怎么解密的

`storage.json` 的账号字段键是 `iCubeAuthInfo://icube.cloudide`，值是一段 base64 封装的密文：

```
0..1  magic "tc"
2     版本号（当前实现只接受 5）
3..5  头信息
6..37 32 字节 key material
38..  AES-128-CBC 密文
```

解密步骤：

1. 对 32 字节 key material 做 `SHA512`，得到外层摘要。
2. 取 `trae_client.py` 内置的 64 字节常量 `_ULE` 与 `_DLE`，逐字节异或，得到混淆串。
3. 外层摘要拼接混淆串后，再对整段做一次 `SHA512`，前 16 字节作为 AES 密钥，16~32 字节作为 IV。
4. AES-128-CBC 解出明文：前 64 字节是正文的 SHA512 摘要，剩余部分是 JSON 正文；摘要不匹配即判定解密失败。
5. JSON 正文里就是 accessToken / refreshToken / 账号资料等字段，`trae_client` 据此组装账号结构。

密钥完全由**本机文件自带的 key material 派生**，不依赖操作系统密钥库；`trae_client.py` 用纯标准库实现了 FIPS-197 AES 与 SHA512，所以无桌面依赖的 Docker / Linux 也能解。代码里 `decrypt_icube_blob()` 是解密入口，`build_icube_blob()` 仅用于测试构造合成封装，运行时不会加密或改写任何文件。

## 4. 账号与区域判定

- 每个 `storage.json` 先按路径猜区域：路径含 `Trae CN` / `.trae-cn` 判为国内版，其余按国际版处理。
- 解密后还会用正文里的 `userRegion.region`、`host`、`account.storeCountryCode` 二次校正区域。
- 文件内可能出现多个 `iCubeAuthInfo://` 条目；只有 `icube.cloudide` 结尾的账号条目标记为可导入，其它如 `icube-dc`（设备证明）只用于设备身份，不会当作账号导入。
- 去重键是 `(realm, userId)`，同一账号重复出现只保留一个；单条损坏只跳过该条，不影响同文件其它账号。
- CLI 临时 token 没有 userId，单独以 `(realm, temp-token)` 去重。

## 5. 脱敏与两步确认

扫描接口只返回：

- 掩码后的 `uid`（`mask_uid`）、`uidTail`、`uidHash`
- 掩码后的昵称与邮箱
- 区域、域名、有效期、`hasRefreshToken`、来源文件与错误原因

不返回任何 token 明文。看板先展示「检测到哪些账号」，你逐条确认后前端再带 `{"path": ...}` 调一次 `/accounts/import/desktop` 完成导入；重复 UID 默认跳过，勾选覆盖才会更新。服务端导入仍只接受来自本机回环地址的请求（loopback-only），远程面板不可直接触发写盘导入。

## 6. 边界与安全

- 扫描是**只读**的：不写盘、不联网、不触发刷新，也不会踢掉桌面端登录。
- 导入后网关只把 token 落在自己的 `accounts/<uid>.json`；日志与错误文本全部脱敏。
- `trae-jwt-token` 兜底仅 IDE 数据面可用，部分模型接口会拒绝它；优先使用桌面 App 的正式登录态。
- 本项目为个人学习与自托管实践，请只导入你有合法访问权的账号，并遵守官方服务条款。
