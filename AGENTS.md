# AGENTS.md — trae-checkin AI 交接文档

> 给后续 AI / 新会话快速接手用。这里只写 README 查不到的坑、实测结论和约束。
> 核心原则：**修改代价最小化**，只浏览相关模块，不整仓扫读。
> **脱敏硬规则**：代码、文档、提交信息中不得出现成员真名，一律用「账号1~4」「成员」等指代（飞书表格里的数据除外）。

## 项目一句话

TraeCode/TraeWork 每日自动签到：GitHub Actions 定时（北京时间 00:23 / 20:42，分钟数刻意避开整点高峰，实际执行常有延迟属正常）运行 `trae_checkin.py`，按飞书多维表格里的多账号凭证签到领积分，写日志表 + 发飞书卡片。

## 文件与职责

| 文件 | 职责 | 注意 |
|---|---|---|
| `trae_checkin.py` | 主签到脚本（Actions 跑） | 签到/卡片/日志逻辑都在这 |
| `collect_account_info.py` | 采集本机客户端登录态并自动推送表格 | **改动后必须 `cp` 同步到 `trae-collect-win/` 和 `trae-collect-mac/`** |
| `feishu_bitable.py` | 飞书表客户端 | 无 requests 时自动退化为 urllib 垫片；单条更新必须 PUT；同样需同步两个包 |
| `setup_bitable.py` | 表字段初始化 | 同样需同步两个包 |
| `trae-collect-win/` | Windows 免安装采集包 | 便携 Python 为 embeddable 发行版；bat/txt 为 GBK 编码 |
| `trae-collect-mac/` | Mac 免配置采集包 | 全部 UTF-8；零依赖（系统 python3 + openssl 兜底 + urllib 垫片）；分发给其他 Mac 需 `xattr -d com.apple.quarantine` 去 Gatekeeper 拦截 |
| `一键采集.command` | Mac 双击入口（根目录与 mac 包内各一份，内容相同） | 同上 xattr/chmod 注意事项 |
| `.github/workflows/daily-checkin.yml` | 定时任务 | 凭证全部走 Actions secrets（FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_BITABLE_APP_TOKEN / FEISHU_BITABLE_ACCOUNT_TABLE / FEISHU_BITABLE_LOG_TABLE / 飞书 webhook 及两个跳转 URL） |
| `doubao_checkin.py` | 豆包自动签到（**已上线 main**，仅签到无任务中心） | 只新增文件，不碰 Trae 任何文件；接口细节见第 9 条 |
| `doubao-collect-mac/` | 豆包 Mac 采集包 | 解密链路见第 9 条（Keychain→PBKDF2→AES-128-CBC）；配置在本目录 feishu_config.json（gitignore 已覆盖）；匹配键=uid_tt |
| `doubao-collect-win/` | 豆包 Windows 采集包 | 复用 trae-collect-win 的便携 Python（带 pycryptodome）+ DPAPI/AES-256-GCM 解密；bat/txt 为 GBK；**Win 端待用户真机实测**（v20 app-bound 加密风险见遗留） |
| `.github/workflows/doubao-checkin.yml` | 豆包定时任务 | 北京时间 00:37（cron UTC 16:37，与 Trae 的 00:23 错开）+ 手动触发；secrets 比 Trae 多两个 DOUBAO 表 ID |

## 关键实测结论（逆向验证过，勿凭猜测推翻）

1. **Token 生命周期**：JWT 约 14 天，RefreshToken 约 180 天。客户端每 ~12-14 天自动续期一次（或重登/升级），每次都会把表格里存的旧 RT 顶掉 → **活跃账号约 1-2 周失效一次属预期行为**，不是故障。恢复 = 该账号在其客户端机器上重跑一次采集脚本（按用户ID自动回填），无需排查。
2. **简单版 ExchangeToken**（脚本现用的）只返回服务端缓存的 JWT，不续期、不消耗续期链。签名版续期已逆向验证可行（本地 `diag_signed_exchange.py`，含设备密钥已 gitignore 勿入库），但会与客户端抢续期链，故未启用——只适合"不再天天用客户端"的账号。
3. **签到状态接口**完整返回仅 5 个字段：`checked_in / did_checked_in / credits / extra_credits / enable`。**`credits` = 该账号当日签到所得数字（领取前后不变，每账号不同）**，本次获得积分直接取它即可（v2.3.4–v2.5.1 用"领取前后差值"恒得 0，日志表里一周的成功记录全 0 即此教训）。`extra_credits`（实测 100）暂不参与；若发现某账号实际到账 = credits + extra_credits，一行改公式。领取响应本身不含积分字段。
4. **飞书 API 两个坑**：① 单条记录更新官方方法是 **PUT**，PATCH 会被网关直接 404（纯文本 `404 page not found`），json 解析会报出误导性的 "Extra data"；② 非 JSON 响应现已统一报「HTTP 状态码 + 响应内容」。
5. **推送匹配规则**：按「用户ID」字符串严格相等匹配行；`--name` 仅用于新账号建行或改名；匹配不到就新建一行。表格里账号名称与 --name 大小写不同会各自成行（历史遗留，勿用名称做匹配键）。
6. **Windows 便携包**：embeddable Python 的 `._pth` 文件**不把脚本目录加进 sys.path**，同目录 import 会报 No module named → `push_to_bitable` 已手动补。**Mac 上测不出此问题**，复现方法见下。
7. **GBK 编码**：`trae-collect-win/` 的 bat 和 txt 是 GBK+CRLF（中文 Windows 原生格式）。**绝不能用编辑器或默认 UTF-8 的工具打开后保存**；要改就用 Python 以 `gbk` 编码字节重写（`open(p,"wb").write(s.encode("gbk"))`）。
8. **飞书凭证**：真实配置只存一份 `trae-collect-win/feishu_config.json`（含 App Secret，已 gitignore 不入库）；主目录脚本会自动回退到该子目录查找；环境变量优先于配置文件；模板 `feishu_config.example.json` 入库。
9. **豆包接口（doubao 分支，2026-11-29 实测）**：鉴权 = sessionid cookie（**30 天有效**，sid_guard 含过期时间）；豆包客户端是 Chromium 壳，Cookies 在 `~/Library/Application Support/Doubao/Default/Cookies`，解密链路已验证：Keychain "Doubao Safe Storage" → PBKDF2-SHA1(saltysalt, 1003, 16字节) → AES-128-CBC（v10 前缀，IV=16空格，解密后剥前 32 字节 SHA256 校验）。三大核心接口已端到端验证（**无需 a_bogus 签名**）：`v3/detail/`（任务列表，**必须带 COMMON_QUERY 公共参数 + Agw-Js-Conv: str 头**，缺失报 invalid param）、`landing/checkin`（签到，幂等返回 idempotent:true；**scene 值会随活动改版变化**：11-30 前 `agent_explore`+biz_params，11-30 起只认 `pc_incentive_task_mvp_v3`（活动码），旧值报 710010702 system error——服务端不提示升级，靠客户端抓包定位。**710010702 同码多因**：12-01~12-05 scene 正确也报它（豆包服务端故障期，12-05 恢复；期间 Actions 海外 IP 首次实测通过 → checkin 无地区门禁，勿再怀疑海外 IP）、`item/reward/claim/`（领奖，重复领取返回 biz_error"已成功领取"视为成功）。活动码 `pc_incentive_task_mvp_v3`；「每日完成一项工作任务」= `pc_task_complete_work_task_daily`（+50/天，task_id 从 v3/detail 动态取）；每日签到 +200/天（reward_mode 2，签到即到账）。task_status=3 为"已完成已领取"（其余枚举待观察）。

## 固定坐标

- 仓库：`github.com:niupengfeia/trae-checkin.git`（main，直接 push 即交付，不走 AIMD）
- 多维表格「TraeCode 签到管理」：base `SY5ubBKnGavDghssJZNcRy1wnwb`
  - 账号列表：`tblde0WP7zCS1BzI`（4 个成员账号，回填按「用户ID」列匹配，不用看账号名称）
  - 签到日志：`tblaEEwA79KSq3cw`（关键字段：状态=成功/已签到/失败，本次获得积分：成功=实际领取值，已签到/失败=0）
  - 豆包账号列表：`tbllufe1XziXROhl`（账号名称 / SessionId / 用户ID（uid_tt，匹配键）/ 启用）
  - 豆包签到日志：`tblDSZn5l9hfpVPC`（状态=成功/已签到/失败，本次获得额度，备注=异常附注）
- 豆包卡片：红（有失败）/黄（有 session 临期<7天）/绿（正常）；临期判定=doubao_checkin.py 解析 cookie 里 sid_guard 的 签发时间戳+有效期
- 卡片：标题带「· X/N 成功」；头部红（有失败）/绿（有领取）/蓝（全已签）动态；时间**固定北京时间**（Actions 服务器是 UTC，用 `gmtime(ts + 8*3600)`，不能用 localtime）

## 验证手法（Mac 上模拟目标环境）

- **卡片/推送逻辑**：monkeypatch `trae_checkin.requests.post` 捕获 payload，不真发消息
- **Windows ._pth 环境**：清空 sys.path 中相关目录 + `importlib.util.spec_from_file_location` 按路径加载模块，再调 `push_to_bitable`（记得先设 4 个 dummy FEISHU_* 环境变量，防止读到真实配置碰真实表格）
- **Actions UTC 时区**：`os.environ['TZ']='UTC'; time.tzset()`
- **读 GBK 文件**：`iconv -f GBK -t UTF-8` 或 Python decode
- **Keychain（豆包采集）**：沙箱 Shell 里 `security find-generic-password` 会挂起超时（Keychain 访问被拦）；沙箱里测推送链路可用现成 cookie 串直接调 `push_to_bitable`（/tmp/doubao_full_cookie.txt），Keychain→解密端到端留给用户双击采集入口实测
- **写 GBK 文件**：Python `open(p,"wb").write(s.encode("gbk"))`（bat/txt 均此法生成，绝不用 UTF-8 工具保存）

## 运维模式（刻意手动，不做自动任务）

- 失效恢复：飞书卡片标红某账号 → 该账号主人双击对应平台的采集入口（Windows：`trae-collect-win/一键采集.bat`；Mac：`trae-collect-mac/一键采集.command`）→ 自动回填 → 下轮签到恢复
- 豆包失效恢复（sessionid 约 30 天过期）：双击 `doubao-collect-mac/一键采集.command` 或 `doubao-collect-win/一键采集.bat` → 按 uid_tt 自动覆盖/新建行 → 下轮签到恢复；卡片变黄即临期提醒
- 分发：Windows 压缩整个 `trae-collect-win/`（豆包对应 `doubao-collect-win/`），Mac 压缩整个 `trae-collect-mac/`（豆包对应 `doubao-collect-mac/`；各包内都放好了真实配置，不入 git；Mac 包分发需 `xattr -d com.apple.quarantine`）
- 每次改动：README「更新日志」补一条（变更的权威记录）；提交信息用中文一句话说清 why + what

## 遗留事项

- **豆包（已上线，仅自动签到）**：① 任务中心功能（每日工作任务 +50 自动领取/发消息完成）**已按用户要求移除**，只做每日签到 +200——领取逻辑曾实现并验证过（task_id 动态、claim 幂等），git 历史在（commit 70b9a8a 之前），要恢复可回溯；② Actions 海外 IP 实测：`v3/detail` 报 campaign not found（活动按地区下发，完整 cookie 串也绕不过），但 `landing/checkin` 签到接口不受限——脚本已改为直接调签到接口（幂等，无需预查状态），幂等响应(idempotent)不误记额度（reward_amount 是档位值非本次新得）；③ 用户的任务对话 ID 在飞书账号表（网页版发不了消息，仅客户端可发；任务中心移除后暂未使用，字段保留备恢复）；④ schedule 双档已上线（北京 00:37 高峰档 + 12:37 正午兜底档——GitHub 高峰档会延迟/丢弃，12-01 实测延迟 14.5h；脚本静默：重复运行全部"已签到"时不写日志不发卡片，12-05 Actions 首次实战验证通过）；⑤ 日志表字段：「备注」= 异常附注（连签天数备注已删，原「任务明细」已改名），签到时间格式 yyyy/MM/dd HH:mm 且视图按时间倒序；⑥ sessionid 30 天有效**无法自动续期**（实测 conversation/list、landing/checkin、passport/web/check_token 都不下发新 sessionid）——临期(<7天)卡片黄色提醒已实现（doubao_checkin.py 解析 sid_guard），续期靠 doubao-collect-mac/win 采集包重跑；账号表匹配键=uid_tt（「用户ID」列），「任务对话ID」列已按用户要求删除；⑦ 豆包采集包推送匹配规则：用户ID精确→表中恰一行用户ID为空自动认领回填（存量行）→--name 按名称匹配（换豆包号场景）→新建
- 卡片汇总「今日领取」是**本轮口径**：晚上那轮全撞"已签到"时显示 +0。跨轮聚合（今日总领取 = 对各成功账号的 credits 求和）已论证，用户尚未拍板
- 各账号实际到账数额仅其中 1 个账号确认过（+200）；其余 3 个待日志验证
- 成员手里的采集包需替换 v2.5.4 修复后的 `collect_account_info.py`（._pth sys.path 坑），仅此一个文件需覆盖
- **豆包采集包待实测**：Mac 端 Keychain→解密→推送端到端已实测通过（2026-11-29 用户双击验证）；Windows 端整个解密链路（DPAPI+AES-256-GCM 按标准 Chromium 实现，豆包 Win 客户端目录名/Cookies 布局/v20 app-bound 风险）待真机实测
- **豆包自动完成任务（+50/天）的终局结论：不可行，勿再尝试**（2026-11-30 实测）：链路 = 发消息到任务对话 → event/report 查状态 → claim 领取；claim/event-report 接口本身可调，但**发消息 `/chat/completion` 必须带 x-helios/x-medusa/x-neptune 风控签名头（shark_admin 体系），脚本裸调实测报 `710022004 rate limited + type:verify`（触发人机验证决策）**。逆向这三个签名是大工程且豆包升级即失效、反复撞风控有账号风险——这就是「该对话仅客户端可发消息」的根因。任务 +50 保持手动（客户端发个"1"+点领取），签到 +200 自动
