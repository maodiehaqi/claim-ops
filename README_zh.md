# ClaimOps — AI 订阅扣费维权助手

[English](README.md) | **简体中文**

> 面向个人用户的本地优先（Local-First）订阅争议与自动续费维权工具。支持 **Gmail（OAuth 2.0）**、**Google Play** 与 **Stripe 多商家网页订阅（含 Claude / Cursor / Notion / OpenAI / Duolingo 等）**，采用「**无 Key 可运行的规则引擎 + 可选 BYOK AI 增强**」混合架构。

[![CI](https://github.com/maodiehaqi/claim-ops/actions/workflows/ci.yml/badge.svg)](https://github.com/maodiehaqi/claim-ops/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

---

## 一、项目简介与核心特性

在海外 SaaS 与移动端订阅场景中，用户经常遇到「已取消仍扣费」「重复扣款」「跨平台找不到退款入口」「客服多轮拉锯要求补交证据」等问题。ClaimOps 通过本地解析邮箱证据、匹配官方退款规则并控制外发边界，帮助你低摩擦完成维权：

- **双渠道 + 多商家覆盖**
  - **Google Play**：自动提取 `GPA.xxxx-xxxx-xxxx-xxxxx` 订单号，按扣款时间（48 小时内/超期）路由至 Google Play 官方退款入口或应用开发者支持渠道（例如 Notion Plus、Duolingo 等）。
  - **Stripe 多商家识别**：区分 Stripe 支付通道与实际收款商家，自动识别 **Claude (Anthropic)**、**Cursor (Anysphere)**、**Notion**、**OpenAI (ChatGPT Plus)** 等多商家账单、提取 `INV-...` 发票号/收据号，并推荐对应官方退款政策与订阅管理页。
- **混合架构（Hybrid Rule + AI Engine）**
  - **零 API Key 可用**：不配置任何大模型 Key 时，规则引擎即可完成收据/取消邮件解析、歧义订单拦截、证据时间线构建、官方入口推荐、模板草稿生成、事实一致性校验（FactChecker）与跟进提醒调度。
  - **BYOK AI 增强**：配置任意兼容 OpenAI 接口的模型 Key 后，解锁多轮客服回复语义分类、上下文感知回复起草，并在模型故障/超时/Key 失效时无缝降级到规则模式。
- **可追溯证据链与事实防幻觉校验**
  - 每条证据均附带原始 Gmail 永久链接（`https://mail.google.com/mail/u/0/#all/<message_id>`）。
  - 外发草稿必须通过 `FactChecker` 核对金额、扣款日期、订单号/发票号与取消参考号，杜绝 AI 编造数据。
- **自动化减负 + 关键节点强确认 + 严格幂等**
  - 客服要求补充材料时，系统**自动回查邮箱**补齐取消确认函/发票并生成下一轮草稿，无需手工翻找。
  - 首次外发、收件人变更、部分退款让步、银行拒付（Chargeback）升级等高风险节点必须人工确认；一次性预授权跟进与重复同步的客服邮件均具备幂等防重发保护。
- **三阶段独立里程碑追踪**
  - 将「取消续费（`renewal_canceled`）」「退款获批（`refund_approved`）」「实际到账（`refund_settled`）」拆分为独立状态，防止“取消了续费却忘了追回已扣款项”或“口头承诺退款却未到账”。

---

## 二、快速开始与安装说明

### 环境要求

- **Python 3.10+**
- Windows / macOS / Linux 均可运行

### 1. 创建虚拟环境并安装

```bash
# 克隆仓库后进入项目目录
python -m venv .venv

# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1

# macOS / Linux
source .venv/bin/activate

# 以可编辑模式安装（含开发测试依赖）
pip install -e ".[dev]"
```

> 若仅运行主程序不需要测试工具，也可执行 `pip install -e .` 或 `pip install -r requirements.txt`。

### 2. 一键运行离线演示（无需真实 Gmail 与 API Key）

项目内置了模拟邮箱数据（`demo_data/mock_mailbox.json`，已明确标注为模拟数据，不含任何真实个人邮件），可直接体验 Google Play（Notion Plus）与 Stripe（Claude Pro）完整维权链路：

```bash
python -m claim_ops demo
```

### 3. 启动本地 Web 控制台（测试演示模式 vs 正式 Gmail 模式）

- **测试演示模式（默认，使用模拟邮箱 `demo_data/mock_mailbox.json` 与独立演示库 `data/claim_ops_demo.db`，不外发真实邮件）**：

```bash
python -m claim_ops serve
```

- **正式真实 Gmail 模式（连接已授权的个人 Gmail 邮箱，默认使用独立正式库 `data/claim_ops.db`，保留已有真实案件，后端禁用 `/api/demo/seed` 与 `/api/cases/*/simulate-reply` 假邮件接口）**：

```bash
python -m claim_ops serve --real-gmail
```

> 可选参数：
> - `--sync-interval 60`：设置后台有节制的线程新回信轮询间隔（秒，默认 `60` 秒；同时检查到期且已明确授权的一次性催办，若已收到客服回信或未授权则绝不自动发信）。
> - `--no-background-sync`：关闭后台轮询，仅在点击界面「立即同步」或「同步线程新回信」时手动同步。
> - `--host 127.0.0.1 --port 8000`：自定义监听地址与端口。

启动后在浏览器访问 `http://127.0.0.1:8000` 即可使用。界面顶部状态栏会明确区分 **「🧪 测试演示模式 (Mock 邮箱)」** 与 **「📧 正式 Gmail 模式」**（正式模式下自动隐藏测试模拟工具栏，避免误操作），并实时显示后台同步状态、最近同步时间与异常提示。

---

## 三、真实 Gmail OAuth 2.0 授权步骤

如需连接你的真实个人 Gmail 邮箱检索收据与跟进维权邮件，请按以下步骤配置本地桌面 OAuth 2.0 凭据：

### 1. 在 Google Cloud Console 创建 OAuth 桌面客户端

1. 打开 [Google Cloud Console](https://console.cloud.google.com/) 并创建或选择一个项目。
2. 在左侧菜单进入 **APIs & Services → Library**，搜索 **Gmail API** 并点击 **Enable**。
3. 进入 **APIs & Services → OAuth consent screen**：
   - User Type 选择 **External**（个人账号）。
   - 填写应用名称（如 `ClaimOps Local`）与支持邮箱。
   - 在 **Test users** 中添加你自己的 Gmail 地址（测试模式下仅本人可授权）。
   - Scopes 按需添加 `gmail.readonly`（检索收据/取消记录）及 `gmail.send`（经人工确认后发送维权邮件）。
4. 进入 **APIs & Services → Credentials → Create Credentials → OAuth client ID**：
   - Application type 选择 **Desktop app**。
   - 创建完成后点击下载 JSON，重命名为 `client_secret.json` 并放置于本地安全路径（例如 `~/.claim-ops/client_secret.json` 或项目根目录外，**切勿提交到 Git 仓库**）。

### 2. 运行本地授权命令并启动正式模式

```bash
# 1) 完成本地浏览器 OAuth 2.0 授权（参数为 --credentials）
python -m claim_ops auth-gmail --credentials /path/to/client_secret.json

# 2) 使用真实 Gmail 启动本地控制台（默认每 60 秒后台自动同步新回信）
python -m claim_ops serve --real-gmail
```

命令将拉起本地浏览器完成 OAuth 授权，并将刷新令牌安全保存在本地用户目录（`~/.claim-ops/gmail_token.json`）。可通过 `--token /custom/path/gmail_token.json` 自定义令牌路径。

### 3. 隐私与本地数据存储说明

- **本地 SQLite 实际存储范围**：为支持案件持久化追踪、时间线溯源、幂等发信防重与人工介入审计，本机 SQLite 数据库（正式模式默认 `data/claim_ops.db`，演示模式独立为 `data/claim_ops_demo.db`）会保存：案件状态与提取出的结构化账单/取消字段、关联邮件的元数据（`email_id`、`thread_id`、发件人、主题、日期、Gmail 链接）与**简短正文摘要（`snippet`）**、生成/已发送草稿、跟进提醒及事件审计记录。系统不会整箱镜像你的 Gmail 邮箱。
- **不进入 Git 仓库、不默认上传云端**：`.gitignore` 已屏蔽所有 `data/`、`*.db`、`client_secret.json` 与 OAuth 令牌文件；在「纯规则模式」下，**不会向任何第三方模型或外部服务器发送任何邮件摘要或案件记录**。

---

## 四、混合模式说明与 BYOK API Key 配置

ClaimOps 支持**纯规则模式**与 **BYOK（Bring Your Own Key）AI 增强模式**无缝切换：

| 能力维度 | 无 API Key（纯规则模式） | 配置 API Key（AI 增强模式） |
| --- | --- | --- |
| 订单/收据/取消邮件提取 | ✅ 正则与规则完整提取 | ✅ 同左（事实提取始终以规则与原文为准） |
| 歧义订单拦截与消歧 | ✅ 完整支持 | ✅ 完整支持 |
| 官方入口与政策路由 | ✅ 基于本地知识库 | ✅ 基于本地知识库 |
| 首次外发与多轮草稿 | ✅ 内置中/英文结构化模板 | ✅ 结合客服回复上下文智能润色 |
| 客服意图识别与自动回查邮箱 | ✅ 关键词规则分类 + 自动回查 | ✅ 语义意图识别 + 自动回查 |
| FactChecker 事实核验 | ✅ 强校验金额/日期/订单号 | ✅ 强校验（防止模型幻觉） |
| 模型故障/超时处理 | — | ✅ 自动降级规则模式并输出 `ai_fallback_notice` |

### 配置 BYOK API Key

你可以通过 Web 控制台「⚙️ AI 配置 (BYOK)」面板配置，或使用命令行工具（输入 Key 时自动隐藏，不回显至终端与日志）：

```bash
# 交互式配置（先展示数据传输最小化说明，确认后隐藏输入 Key）
python -m claim_ops config-key --base-url https://api.openai.com/v1 --model gpt-4o-mini

# 删除本地保存的 API Key 并撤回云端传输授权
python -m claim_ops config-key --delete
```

- **本地凭据存储**：优先写入操作系统安全凭据库（Windows Credential Manager / macOS Keychain / Linux Secret Service，基于 `keyring`）；若无系统 keyring 环境，则回退到本地受限权限配置文件（`~/.claim-ops/credentials.json`，仅本机可读，不进入 Git）。
- **云端传输最小化原则**：开启 AI 模式后，系统仅在分析客服回复或起草下一轮邮件时，将**当前案件的最小必要脱敏摘要与相关邮件片段**发送至你指定的模型接口，不会全量扫描或上传你的整个邮箱。
- **故障自动降级**：若遇到 API Key 无效、额度耗尽、网络断开或请求超时，系统不会中断案件流程；所有证据、状态、官方入口与规则草稿均正常产出，并在案件记录中清晰标注 `ai_fallback_notice`。

---

## 五、人工介入节点清单

为平衡「自动化省心」与「资金/沟通安全」，ClaimOps 严格划分自动动作与人工确认边界：

### 系统自动完成（无需打扰用户）

1. **邮箱证据检索与提取**：根据用户描述自动检索收据、扣款记录与取消确认邮件，生成可点击的 Gmail 原文链接时间线。
2. **官方政策与入口匹配**：依据渠道（Google Play / Stripe）与商家自动匹配官方退款政策、订阅管理页与有效核验日期。
3. **客服索要材料时自动回查邮箱**：收到 `request_evidence` 类客服回复（例如要求提供取消确认码、GPA 订单号或 Stripe Invoice ID）时，自动回查邮箱补齐证据并生成已通过 FactChecker 的下一轮回复草稿。
4. **重复回复幂等去重**：同一封客服邮件（相同 `message_id`）重复同步时自动跳过，绝不重复起草或重发。
5. **跟进提醒调度与退款获批记录**：外发后自动排程跟进提醒；客服明确承诺退款（`promise_refund`）时自动记录 `refund_approved` 并设置到账核查提醒。
6. **一次性预授权跟进执行**：用户主动开启一次性预授权后，到期自动发送**且仅发送一次**标准礼貌催办邮件。

### 必须人工确认的关键节点（`InterventionReason`）

| 节点标识 | 触发场景 | 系统行为 |
| --- | --- | --- |
| `order_disambiguation` | 检索到多笔金额/时间相近的候选订单（如 Cursor 连续两笔 `$20` 扣款） | 状态置为 `NEEDS_DISAMBIGUATION`，展示所有候选订单与冲突原因，**阻止起草外发邮件**直至用户选定目标订单 |
| `first_outbound_contact` | 首次对外发送维权邮件 | 完整展示收件人、主题、正文、附件及 FactCheck 结果，经用户点击确认后才实际发送 |
| `recipient_change` | 客服转介（`redirect`）导致收件人或申诉渠道变更 | 暂停发送，展示新目标方与官方规则依据，由用户确认 |
| `sensitive_material` | 需要对外提供敏感材料（如银行卡后四位、完整账单截图、身份证明等） | 标记 `is_sensitive=True`，禁止自动附带，必须人工审核确认 |
| `partial_refund_decision` | 客服提出部分退款或账户代金券方案（`partial_refund_offer`） | 置为 `AWAITING_USER_DECISION`，对比全额与折中方案，由用户决定接受或反驳 |
| `preauth_followup` | 开启「到期自动礼貌催办一次」 | 需用户显式授权，且执行一次后自动失效（幂等键锁死） |
| `chargeback_escalation` | 商家拒绝或长期无响应，准备升级发卡行拒付（Chargeback） | 先生成结构化拒付证据包供核对，**必须经用户显式确认**后状态才会变更为 `ESCALATED_CHARGEBACK` |

---

## 六、验收清单与自动化测试

运行完整验收测试套件：

```bash
pytest -v
```

`tests/test_acceptance.py` 覆盖以下核心验收场景（全部支持离线确定性运行）：

1. **真实 Gmail Provider 结构与 Permalink**：验证 `GmailProvider` 永久链接格式（`https://mail.google.com/mail/u/0/#all/<id>`）、邮件解析结构及与 `MockGmailProvider` 的接口一致性。
2. **无 API Key 纯规则模式（Google Play + Stripe 双渠道）**：同时验证 Google Play（Notion Plus）与 Stripe（Claude Pro）案例的订单提取、原文链接时间线、带来源 URL 与 `verified_at` 的官方入口推荐、通过 FactCheck 的模板草稿与跟进提醒。
3. **AI 增强多轮沟通 + 自动回查邮箱补证**：使用可 mock 的离线 AI 传输层，模拟客服索要取消确认码 / GPA / 发票号，验证识别 `request_evidence` 后自动回查邮箱补齐取消确认函，且新草稿的金额、日期、订单号全部通过 FactChecker。
4. **歧义订单拦截与消歧**：针对 Cursor 两笔相近 `$20` 扣款（10 月 14 日与 10 月 16 日），验证进入 `NEEDS_DISAMBIGUATION`、展示候选列表与理由、未确认前阻止准备外发草稿，确认后流程继续推进。
5. **首次外发确认与幂等防重发**：验证首次外发必须确认并完整暴露收件人/主题/正文/附件；一次性预授权跟进多次触发仍严格**只发送一次**；相同 `message_id` 的客服回复重复同步自动去重。
6. **模型故障自动降级**：分别触发无效 API Key 与网络超时故障，验证案件证据、状态、官方入口与规则草稿无缝继续运行，并输出清晰的 `ai_fallback_notice`。
7. **独立三里程碑 + 银行拒付证据包人工确认**：验证 `renewal_canceled` / `refund_approved` / `refund_settled` 独立记录，以及拒付证据包在未经用户显式确认前不会将案件状态改为 `ESCALATED_CHARGEBACK`。
8. **FastAPI Web 接口冒烟测试**：验证 `/api/status`、`/api/knowledge` 与创建案件接口可用。
9. **并发发信原子占位防重**：多线程并发竞争同一草稿与同一预授权催办，验证发信前持久化原子占位确保严格仅外发 1 次。
10. **发信后本地崩溃与超时不确定结果防盲目重试**：验证发信成功但本地写入崩溃、或发信超时结果不明时保留占位并拒绝盲目重发。
11. **Web 显式确认 Fail-Closed 门禁**：验证 `/send` 与 `/chargeback/confirm` 缺少确认字段或 `user_confirmed=false` 时不发信、不升级。
12. **真实 `GmailProvider` 线程同步入工作流**：使用真实 Gmail API v1 协议结构 Mock，验证 `sync-thread` 拉取新回信、跳过 `SENT` 邮件、自动补查并幂等去重。
13. **后台有节制轮询、到期一次性催办、未授权/已回信不发、错误恢复与 Chargeback 材料导出**：验证本地 Web 运行时自动拉取新回信、去重、同线程到期催办、已收回信自动取消催办、异常后自动恢复与干净停止，以及 Chargeback `.md` / `.json` 导出不绕过确认门禁。

---

## 七、经验库维护说明（`knowledge_base/*.json`）

项目的官方政策、客服应对策略与参考案例均以结构化 JSON 存放在 `knowledge_base/` 目录下，便于社区协作维护与定期核验：

| 文件路径 | 用途 | 关键字段与规范 |
| --- | --- | --- |
| `knowledge_base/official_rules.json` | 渠道政策（Google Play / Stripe）与商家官方入口（Claude、Cursor、Notion、OpenAI、Duolingo 等） | 顶层含 `schema_version`、`last_updated`；每条渠道规则与商家条目必须包含 `portal_url` / `policy_url`（官方来源 URL）与 `verified_at`（`YYYY-MM-DD` 核验日期）。 |
| `knowledge_base/reply_playbooks.json` | 客服回复意图（`request_evidence`、`refusal`、`redirect`、`promise_refund`、`partial_refund_offer`）应对剧本 | 每条剧本须标明 `auto_action`、`requires_user_confirmation`、`confirmation_trigger`、`recommended_next_step` 与 `verified_at`。 |
| `knowledge_base/cases_library.json` | 成功、部分退款与失败维权案例参考库 | 每条案例必须明确标注 `source_type`（`simulated` / `official_policy_reference` / `community_verified`）、`source_note`（明确区分模拟案例与真实规则）、`source_url` 与 `verified_at`，严禁将模拟案例伪装为真实用户经历或包含个人隐私信息。 |

### 贡献新商家或更新政策

1. 编辑对应的 `knowledge_base/*.json` 文件，确保 JSON 格式合法且所有 URL 指向商家或平台官方文档。
2. 更新 `verified_at` 与顶层 `last_updated` 为核验当日日期。
3. 运行 `pytest -v` 确认知识库加载与所有验收测试通过后再提交 PR。

---

## License

本项目基于 [MIT License](LICENSE) 开源。
